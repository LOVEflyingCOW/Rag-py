"""embedding 的选择 / 指纹 / 检索指令, 以及按 embedding 标定的相关性下限 —— 都是不加载模型的纯逻辑

真实模型的检索质量在 tests/evaluation/test_retrieval_quality.py 里用评估集测。
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.processors.embedding.embedding_service import (
    BGE_EN_QUERY_INSTRUCTION,
    BGE_ZH_QUERY_INSTRUCTION,
    EmbeddingService,
    HashEmbeddingProvider,
    RemoteAPIEmbeddingProvider,
    SentenceTransformerEmbeddingProvider,
    default_query_instruction,
    is_legacy_embedding_label,
)


def configured(**overrides):
    values = {
        "EMBEDDING_PROVIDER": "auto",
        "EMBEDDING_API_URL": "",
        "EMBEDDING_API_KEY": "",
        "EMBEDDING_MODEL": "bge-m3",
        "EMBEDDING_LOCAL_MODEL": "BAAI/bge-small-zh-v1.5",
        "EMBEDDING_DEVICE": "",
        "EMBEDDING_QUERY_INSTRUCTION": "",
        "EMBEDDING_CACHE_DIR": "",
        "EMBEDDING_BATCH_SIZE": 16,
        "EMBEDDING_TIMEOUT": 60,
        "EMBEDDING_MAX_RETRIES": 3,
        "EMBEDDING_CACHE_SIZE": 0,
        "EMBEDDING_DEFAULT_DIM": 384,
    }
    values.update(overrides)
    return type("Config", (), values)()


# ============================================================
#  选哪一个 provider
# ============================================================
class TestProviderSelection:
    def test_auto_falls_back_to_hash_without_an_api_url(self):
        service = EmbeddingService.from_settings(configured())

        assert isinstance(service.underlying, HashEmbeddingProvider)
        assert (service.provider_name, service.dim, service.is_semantic) == ("hash", 384, False)

    def test_auto_uses_the_remote_api_when_configured(self):
        service = EmbeddingService.from_settings(configured(EMBEDDING_API_URL="https://api.example/v1/"))

        assert isinstance(service.underlying, RemoteAPIEmbeddingProvider)
        assert service.provider_name == "remote_api" and service.is_semantic
        assert service.dim == 384, "维度取自 EMBEDDING_DEFAULT_DIM"
        # 配成 0 表示不知道: 第一次调用后按返回结果探测
        assert (
            EmbeddingService.from_settings(configured(EMBEDDING_DEFAULT_DIM=0, EMBEDDING_API_URL="https://x/v1")).dim
            == 0
        )

    def test_each_provider_can_be_chosen_explicitly(self):
        local = EmbeddingService.from_settings(configured(EMBEDDING_PROVIDER="local_model", EMBEDDING_LOCAL_MODEL=" "))
        remote = EmbeddingService.from_settings(
            configured(EMBEDDING_PROVIDER="remote_api", EMBEDDING_API_URL="https://x/v1")
        )

        assert isinstance(local.underlying, SentenceTransformerEmbeddingProvider)
        assert local.underlying.model == "BAAI/bge-small-zh-v1.5", "模型名留空时用默认模型"
        assert isinstance(remote.underlying, RemoteAPIEmbeddingProvider)

    @pytest.mark.parametrize("values", [{"EMBEDDING_PROVIDER": "banana"}, {"EMBEDDING_PROVIDER": "remote_api"}])
    def test_impossible_configurations_are_rejected(self, values):
        with pytest.raises(ValueError):
            EmbeddingService.from_settings(configured(**values))

    def test_hash_dimension_follows_the_setting(self):
        assert EmbeddingService.from_settings(configured(EMBEDDING_DEFAULT_DIM=256)).dim == 256
        assert EmbeddingService.from_settings(configured(EMBEDDING_DEFAULT_DIM=0)).dim == 384


# ============================================================
#  指纹: 知识库靠它发现「换了模型, 向量过期了」
# ============================================================
class TestSignature:
    def test_each_provider_signs_with_what_defines_its_vectors(self):
        assert HashEmbeddingProvider(dim=256).signature == "hash/-/256"
        remote = RemoteAPIEmbeddingProvider(api_url="https://x/v1", model="text-embedding-3-small")
        assert remote.signature == "remote_api/text-embedding-3-small"
        local = SentenceTransformerEmbeddingProvider(model="BAAI/bge-small-zh-v1.5")
        assert local.signature == "local_model/BAAI/bge-small-zh-v1.5"
        assert local.is_loaded() is False, "读指纹不应该加载模型"

    def test_service_exposes_the_signature_of_its_inner_provider(self):
        service = EmbeddingService.from_settings(configured(EMBEDDING_CACHE_SIZE=10))

        assert service.signature == "hash/-/384"

    def test_legacy_labels(self):
        assert all(is_legacy_embedding_label(value) for value in ("", None, "default", "None", " unknown "))
        assert not is_legacy_embedding_label("hash/-/384")


# ============================================================
#  BGE 的检索指令
# ============================================================
class TestQueryInstruction:
    @pytest.mark.parametrize(
        "model, expected",
        [
            ("BAAI/bge-small-zh-v1.5", BGE_ZH_QUERY_INSTRUCTION),
            ("BAAI/bge-large-zh", BGE_ZH_QUERY_INSTRUCTION),
            ("bge-base-en-v1.5", BGE_EN_QUERY_INSTRUCTION),
            ("BAAI/bge-m3", ""),
            ("moka-ai/m3e-base", ""),
            ("", ""),
        ],
    )
    def test_default_instruction_follows_the_model_name(self, model, expected):
        assert default_query_instruction(model) == expected

    def test_resolution_order(self):
        class _Loaded:
            prompts = {"query": "模型自带的指令"}

        def provider(setting):
            return SentenceTransformerEmbeddingProvider(model="BAAI/bge-small-zh-v1.5", query_instruction=setting)

        assert provider("固定用这句")._resolve_query_instruction(_Loaded()) == "固定用这句"
        assert provider("-")._resolve_query_instruction(_Loaded()) == ""
        assert provider(None)._resolve_query_instruction(_Loaded()) == "", "模型配置里有指令: encode_query 会自动加"
        assert provider(None)._resolve_query_instruction(type("M", (), {"prompts": {}})()) == BGE_ZH_QUERY_INSTRUCTION


class _FakeModel:
    """代替真的 sentence-transformers 模型: 记录 encode 收到了什么"""

    def __init__(self, dim: int = 4):
        self.dim = dim
        self.prompts = {}
        self.document_texts = None
        self.query_texts = None

    def encode(self, texts, **kwargs):
        self.encoded = (list(texts), kwargs)
        return [[1.0] + [0.0] * (self.dim - 1) for _ in texts]

    def encode_document(self, texts, **kwargs):
        self.document_texts = list(texts)
        return self.encode(texts, **kwargs)

    def encode_query(self, texts, **kwargs):
        self.query_texts = list(texts)
        return self.encode(texts, **kwargs)

    def get_sentence_embedding_dimension(self):
        return self.dim


class TestLocalModelEncoding:
    def _provider(self, fake, instruction=""):
        provider = SentenceTransformerEmbeddingProvider(model="BAAI/bge-small-zh-v1.5")
        provider._model = fake
        provider._dim = fake.dim
        provider.query_instruction = instruction
        return provider

    def test_instruction_is_prepended_to_queries_only(self):
        fake = _FakeModel()
        provider = self._provider(fake, "为检索：")

        assert provider.encode_queries(["退款政策"]) == [[1.0, 0.0, 0.0, 0.0]]
        assert fake.encoded[0] == ["为检索：退款政策"]
        assert fake.encoded[1]["normalize_embeddings"] is True and fake.encoded[1]["convert_to_numpy"] is True
        assert provider.encode(["退款政策"]) == [[1.0, 0.0, 0.0, 0.0]]
        assert fake.encoded[0] == ["退款政策"], "文档那一路不加指令"

    def test_without_a_manual_instruction_the_model_specific_encoders_are_used(self):
        fake = _FakeModel()
        provider = self._provider(fake, "")

        provider.encode_queries(["问题"])
        provider.encode(["文档"])

        assert (fake.query_texts, fake.document_texts) == (["问题"], ["文档"])

    async def test_async_query_encoding_goes_through_the_same_path(self):
        provider = self._provider(_FakeModel(), "Q ")

        assert await provider.encode_queries_async(["x"]) == [[1.0, 0.0, 0.0, 0.0]]
        assert await provider.encode_queries_async([]) == []

    def test_queries_and_documents_do_not_share_a_cache_entry(self):
        inner = self._provider(_FakeModel(), "Q ")
        service = EmbeddingService(provider=inner, use_cache=True, cache_size=10)

        fake = inner._model
        service.encode(["x"])
        service.encode_queries(["x"])

        # 文档那一条进了缓存 (misses=1); 问题不共用它, 也不会把它挤掉
        assert (service._provider.stats()["misses"], service._provider.stats()["hits"]) == (1, 0)
        assert fake.encoded[0] == ["Q x"]


# ============================================================
#  相关性下限: 按 embedding 分别标定
# ============================================================
class TestMinScoreFor:
    def test_builtin_thresholds_per_provider(self, monkeypatch):
        monkeypatch.setattr(settings, "RAG_MIN_SCORE_OVERRIDES", "")

        assert settings.min_score_for("hash") == 0.35
        assert settings.min_score_for("local_model") == 0.45
        assert settings.min_score_for("remote_api") == settings.RAG_MIN_SCORE, "远程模型没有内置值, 用全局的"

    def test_overrides_win_and_the_more_specific_key_wins(self, monkeypatch):
        monkeypatch.setattr(settings, "RAG_MIN_SCORE_OVERRIDES", "local_model=0.5, remote_api/bge-m3=0.4, banana=x, ,")

        assert settings.min_score_for("local_model", "local_model/BAAI/bge-small-zh-v1.5") == 0.5
        assert settings.min_score_for("remote_api", "remote_api/bge-m3") == 0.4
        assert settings.min_score_for("remote_api", "remote_api/text-embedding-3-small") == settings.RAG_MIN_SCORE
        assert settings.min_score_for("hash", "hash/-/384") == 0.35, "hash 的签名里没有模型名, 指纹键不会误命中"
        assert settings.min_score_for("hash") == 0.35

    def test_retrieval_service_uses_the_threshold_of_its_own_embedding(self):
        from app.services.retrieval_service import RetrievalService

        embedding = EmbeddingService(provider=HashEmbeddingProvider(dim=64), use_cache=False)
        service = RetrievalService(db=None, embedding=embedding)

        assert service._threshold(None) == 0.35
        assert service._threshold(0.2) == 0.2

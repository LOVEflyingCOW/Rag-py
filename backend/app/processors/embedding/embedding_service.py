"""Embedding Provider - 文本向量化服务

用哪一个由 EMBEDDING_PROVIDER 决定:
    hash         HashEmbeddingProvider                  字符 3-gram 哈希向量。不需要模型也不联网, 但它衡量的只是
                                                         「字面上像不像」, 没有任何语义 (同义词、换种说法都认不出来)。
                                                         只适合开发和测试; 生产环境拒绝以它启动。
    local_model  SentenceTransformerEmbeddingProvider   进程内加载一个真实的 embedding 模型 (sentence-transformers),
                                                         默认 BAAI/bge-small-zh-v1.5 (中文, 512 维, CPU 上也很快)。
    remote_api  RemoteAPIEmbeddingProvider             调远程 HTTP Embedding API (OpenAI / SiliconFlow 等兼容接口)
    auto         配了 EMBEDDING_API_URL 就用 remote_api, 否则 hash

另外两个内部实现: MockEmbeddingProvider (测试用的确定性随机向量)、CachingEmbeddingProvider (装饰器: LRU 缓存)。

核心接口统一:
    provider.encode(texts) -> List[List[float]]          同步, 文档 / 片段 (Celery / 线程里用)
    provider.encode_queries(texts)                       同步, 用户的问题 (需要检索指令的模型在这里加)
    await provider.encode_async(texts)                   异步 (接口处理里用; 远程调用不阻塞事件循环)
    provider.dim -> int                                   向量维度 (远程模型在首次调用前可能是 0)
    provider.signature -> str                             "provider/模型/维度", 知识库用它发现「换了模型, 向量过期了」

质量保证:
    - 向量维度必须一致
    - 向量必须为有限浮点数 (无 NaN / Inf)
    - L2 归一化到单位长度
    - 远程调用: 自动批量切分 + 失败重试
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import threading
import time

from collections import OrderedDict
from typing import Any, Dict, List, Optional, Sequence


try:
    import numpy as np  # type: ignore

    _HAS_NUMPY = True
except ImportError:
    _HAS_NUMPY = False

from app.core.config import settings
from app.core.exceptions import InternalError
from app.core.logging import logger


# ============================================================
#  公共工具函数
# ============================================================


def normalize_vec(v: Sequence[float]) -> List[float]:
    """L2 归一化（纯 Python 实现，不依赖 numpy）"""
    if not v:
        return []
    sq_sum = sum(x * x for x in v)
    if sq_sum <= 0.0:
        # 零向量：返回一个简单的单位向量（第 0 维 = 1）
        result = [0.0] * len(v)
        result[0] = 1.0
        return result
    norm = math.sqrt(sq_sum)
    return [x / norm for x in v]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """计算两个向量的余弦相似度（纯 Python）"""
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def validate_vectors(vectors: List[List[float]], expected_dim: int) -> None:
    """验证向量质量，不通过则抛异常。expected_dim <= 0 表示维度未知，只校验有限值。"""
    if len(vectors) == 0:
        return
    for idx, v in enumerate(vectors):
        if expected_dim > 0 and len(v) != expected_dim:
            raise InternalError("向量维度不一致: 期望 %d，第 %d 个向量实际 %d 维" % (expected_dim, idx, len(v)))
        for j, x in enumerate(v):
            if not math.isfinite(x):
                raise InternalError("向量包含非法值: 第 %d 个向量第 %d 维 = %s" % (idx, j, repr(x)))


# ============================================================
#  Base
# ============================================================


class BaseEmbeddingProvider:
    """Embedding Provider 基类"""

    name: str = "base"
    dim: int = 384

    def encode(self, texts: List[str]) -> List[List[float]]:
        raise NotImplementedError

    async def encode_async(self, texts: List[str]) -> List[List[float]]:
        """默认实现: 把同步 encode 放到线程里跑, 不阻塞事件循环。远程调用的实现类自己重写。"""
        if not texts:
            return []
        return await asyncio.to_thread(self.encode, texts)

    def encode_single(self, text: str) -> List[float]:
        result = self.encode([text])
        return result[0] if result else []

    async def encode_single_async(self, text: str) -> List[float]:
        result = await self.encode_async([text])
        return result[0] if result else []

    def encode_queries(self, texts: List[str]) -> List[List[float]]:
        """把「用户的问题」向量化。多数模型问题和文档用同一个编码器; 区分问题和文档的模型 (BGE 系列) 会重写这里。"""
        return self.encode(texts)

    async def encode_queries_async(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return await asyncio.to_thread(self.encode_queries, texts)

    @property
    def signature(self) -> str:
        """ "provider/模型/维度" —— 记在知识库上, 用来发现「换了模型, 但向量还是旧模型算的」"""
        return "%s/%s/%d" % (self.name, getattr(self, "model", "") or "-", self.dim)

    # ---- 质量检查辅助方法 ----
    def _post_process(self, vectors: List[List[float]]) -> List[List[float]]:
        """统一做维度校验和归一化"""
        validate_vectors(vectors, self.dim)
        return [normalize_vec(v) for v in vectors]


# ============================================================
#  1. Mock Provider（测试用）
# ============================================================


class MockEmbeddingProvider(BaseEmbeddingProvider):
    """基于 Hash + ngram 累加 的确定性伪随机向量生成器

    算法:
        - 提取 char-2gram（中文） + char-3gram（英文）
        - 每个 ngram -> hash -> 一个固定维度 -> +weight
        - 小部分用纯 hash 噪声来保证向量非退化
        - L2 归一化
    """

    name = "mock"

    def __init__(self, dim: int = 384, seed: int = 42):
        if dim <= 0:
            raise ValueError("dim 必须为正整数")
        self.dim = dim
        self.seed = seed

    def encode(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        vectors = [self._text_to_vector(t) for t in texts]
        return self._post_process(vectors)

    def encode_single(self, text: str) -> List[float]:
        return self._post_process([self._text_to_vector(text)])[0]

    # ---------- 内部 ----------
    def _extract_ngrams(self, text: str) -> List[str]:
        if not text:
            return []
        cleaned = text.lower()
        n = len(cleaned)
        # 2-gram
        ngrams = [cleaned[i : i + 2] for i in range(n - 1)]
        # 3-gram (如果足够长)
        if n >= 3:
            ngrams.extend(cleaned[i : i + 3] for i in range(n - 2))
        # 简单"关键词"：以空白切分的 token
        ngrams.extend(tok for tok in re.split(r"[\s,.;:!?()\[\]\"'\-\n]+", cleaned) if len(tok) >= 2)
        return ngrams

    def _text_to_vector(self, text: str) -> List[float]:
        vec = [0.0] * self.dim

        # 1) 主要信号：ngram 累加（相似的文本会在同维度累加）
        ngrams = self._extract_ngrams(text or "")
        for ng in ngrams:
            h = hashlib.md5(("%d:%s" % (self.seed, ng)).encode("utf-8")).digest()
            dim_idx = int.from_bytes(h[:4], "big", signed=False) % self.dim
            weight = 1.0 + 0.5 * len(ng)
            vec[dim_idx] += weight
            dim2 = int.from_bytes(h[4:8], "big", signed=False) % self.dim
            vec[dim2] += weight * 0.7

        # 2) 少量噪声：纯 hash 提供差异化（防止所有文本向量过于相似）
        if text:
            text_bytes = text.encode("utf-8")
            noise_count = max(3, self.dim // 20)
            for j in range(noise_count):
                h = hashlib.sha256(b"%d:noise:%d:%s" % (self.seed, j, text_bytes)).digest()
                idx = int.from_bytes(h[:4], "big", signed=False) % self.dim
                val = (int.from_bytes(h[4:8], "big", signed=False) / 0xFFFFFFFF) * 2.0 - 1.0
                vec[idx] += val * 0.5

        return vec


# ============================================================
#  2. Hash Provider — 字符 n-gram 哈希向量 (provider 名 "hash")
# ============================================================


class HashEmbeddingProvider(BaseEmbeddingProvider):
    """字符 3-gram 哈希向量 (离线, 不需要任何模型) —— 只是「开箱能跑」的占位实现, 没有语义

    算法: 文本转小写、去标点, 每个字符 3-gram 做 SHA-256 后映射到固定的一个维度上 +1 或 -1, 最后 L2 归一化。

    它能做到的: 两条文本字面上重合越多 (相同的词、相同的片段), 向量越相似。
    它做不到的: 不认识同义词和换种说法 —— 「怎么付款」和「支持哪些支付方式」在它看来毫不相关。
    所以它只适合开发和测试。认真的检索质量要用真实的 embedding 模型:
    EMBEDDING_PROVIDER=local_model (本地 sentence-transformers) 或 remote_api (远程 API)。
    生产环境 (APP_ENV 不是 development / test) 以它启动会被拒绝。

    注意: 已入库的向量都依赖这个算法, 改动它等于让已有向量全部失效。
    """

    name = "hash"

    _PUNCT_RE = re.compile(r"[\s,./?!;:\"'()\[\]\{\}_\-=+<>@#$%^&*`~]+")

    def __init__(self, dim: int = 384, ngram_size: int = 3, seed: int = 42):
        if dim <= 0:
            raise ValueError("dim 必须为正整数")
        self.dim = dim
        self.ngram_size = max(1, ngram_size)
        self.seed = seed

    @property
    def signature(self) -> str:
        # 字面哈希的「模型」就是它的维度, 所以指纹里必须带维度
        return "%s/-/%d" % (self.name, self.dim)

    # ---------- 公开 API ----------
    def encode(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        if _HAS_NUMPY:
            return self._encode_fast(texts)
        return self._encode_slow(texts)

    # ---------- numpy 路径 ----------
    def _encode_fast(self, texts: List[str]) -> List[List[float]]:
        dim = self.dim
        ngram_size = self.ngram_size
        seed_bytes = ("%d" % self.seed).encode("utf-8")

        matrix = np.zeros((len(texts), dim), dtype="float32")

        for row_idx, text in enumerate(texts):
            clean = self._clean_text(text)
            n = len(clean)
            if n == 0:
                continue
            # 滑动窗口取 n-gram
            for i in range(max(1, n - ngram_size + 1)):
                gram = clean[i : i + ngram_size]
                h = hashlib.sha256(seed_bytes + gram.encode("utf-8")).digest()
                dim_idx = int.from_bytes(h[:4], "big", signed=False) % dim
                sign = 1.0 if (h[4] & 1) == 0 else -1.0
                matrix[row_idx, dim_idx] += sign

        # 归一化：按行 L2
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        matrix = matrix / norms

        vectors: List[List[float]] = matrix.tolist()
        validate_vectors(vectors, dim)
        return vectors

    # ---------- 纯 Python 路径 ----------
    def _encode_slow(self, texts: List[str]) -> List[List[float]]:
        dim = self.dim
        ngram_size = self.ngram_size
        seed_bytes = ("%d" % self.seed).encode("utf-8")

        vectors: List[List[float]] = []
        for text in texts:
            clean = self._clean_text(text)
            n = len(clean)
            v = [0.0] * dim
            if n > 0:
                for i in range(max(1, n - ngram_size + 1)):
                    gram = clean[i : i + ngram_size]
                    h = hashlib.sha256(seed_bytes + gram.encode("utf-8")).digest()
                    dim_idx = int.from_bytes(h[:4], "big", signed=False) % dim
                    sign = 1.0 if (h[4] & 1) == 0 else -1.0
                    v[dim_idx] += sign
            vectors.append(v)
        return self._post_process(vectors)

    # ---------- 文本清洗 ----------
    @classmethod
    def _clean_text(cls, text: str) -> str:
        if not text:
            return ""
        text = text.lower()
        text = cls._PUNCT_RE.sub(" ", text)
        return text.strip()


# ============================================================
#  3. 本地模型 — sentence-transformers 在进程内加载一个真实的 embedding 模型
# ============================================================


class EmbeddingUnavailable(InternalError):
    """配置的 embedding 不可用 (依赖没装 / 模型加载不了)。调用方可以据此决定是报错还是降级。"""


def sentence_transformers_installed() -> bool:
    """sentence-transformers 装了没有 (只查模块, 不导入 torch)"""
    import importlib.util

    return importlib.util.find_spec("sentence_transformers") is not None


# 各家模型规定的「问题检索指令」(文档不加, 只加在问题前面)。模型自带的配置里有指令时以模型配置为准。
BGE_ZH_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："
BGE_EN_QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "


def default_query_instruction(model_name: str) -> str:
    """按模型名猜它的问题检索指令; 不认识的模型返回空串 (不加指令)"""
    name = (model_name or "").strip().lower().rstrip("/")
    if "bge" not in name:
        return ""
    if "bge-m3" in name or "bge_m3" in name:
        return ""  # bge-m3 的稠密检索不需要指令
    if "-zh" in name or "zh-" in name or name.endswith("zh"):
        return BGE_ZH_QUERY_INSTRUCTION
    if "-en" in name or "en-" in name or name.endswith("en") or "english" in name:
        return BGE_EN_QUERY_INSTRUCTION
    return ""


class SentenceTransformerEmbeddingProvider(BaseEmbeddingProvider):
    """本地 embedding 模型 (sentence-transformers)

    模型在第一次 encode 时才加载 (进程启动不会被它拖慢), 加载和推理都在线程里做, 不阻塞事件循环。
    问题 (query) 和文档 (passage) 分开编码: BGE 这类模型规定问题前面要加一句检索指令 ——
    模型自带配置里有就用它的, 没有就按模型名补上默认指令。实测 (bge-small-zh-v1.5, 11 条查询):
    加了指令之后命中项和第二名之间的差距从 0.1 左右拉大到 0.2 左右, 无关问题的最高分从 0.53 降到 0.44。
    """

    name = "local_model"

    def __init__(
        self,
        model: str = "BAAI/bge-small-zh-v1.5",
        device: str = "",
        batch_size: int = 32,
        max_seq_length: Optional[int] = None,
        query_instruction: Optional[str] = None,
        cache_folder: Optional[str] = None,
    ):
        self.model = (model or "BAAI/bge-small-zh-v1.5").strip()
        self.device = (device or "").strip() or None  # None = sentence-transformers 自己选 (有 CUDA 就用 CUDA)
        self.batch_size = max(1, int(batch_size))
        self.max_seq_length = max_seq_length
        # None = 按模型名自动决定; "" / "-" = 不加指令; 其它 = 固定用这句
        self._query_instruction_setting = query_instruction
        self.cache_folder = (cache_folder or "").strip() or None
        self.query_instruction = ""
        self._model: Optional[Any] = None
        self._dim = 0
        self._lock = threading.Lock()

    def _resolve_query_instruction(self, loaded) -> str:
        setting = (self._query_instruction_setting or "").strip()
        if setting and setting != "-":
            return setting  # 配置里显式指定了指令
        # 模型自己的配置里有指令: encode_query 会自动加, 这里不能再手动加一遍
        if ((getattr(loaded, "prompts", None) or {}).get("query") or "").strip():
            return ""
        if setting == "-":
            return ""  # 配置里显式关闭
        return default_query_instruction(self.model)

    # ---------- 模型加载 ----------
    def _load(self):
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model
            if not sentence_transformers_installed():
                raise EmbeddingUnavailable(
                    "EMBEDDING_PROVIDER=local_model 需要 sentence-transformers: pip install -r backend/requirements-ml.txt"
                )
            started = time.time()
            logger.info("loading embedding model %s ...", self.model)
            try:
                from sentence_transformers import SentenceTransformer  # type: ignore

                loaded = SentenceTransformer(self.model, device=self.device, cache_folder=self.cache_folder)
                if self.max_seq_length:
                    loaded.max_seq_length = int(self.max_seq_length)
            except Exception as e:  # 模型名写错 / 权重下载失败 / torch 出问题
                raise EmbeddingUnavailable(
                    "加载 embedding 模型 %s 失败: %s: %s (第一次使用需要能访问 huggingface.co, "
                    "或者把 HF_ENDPOINT 指向镜像站; 模型已经下载好却还报错时设 HF_HUB_OFFLINE=1)"
                    % (self.model, type(e).__name__, e)
                ) from e
            self._dim = int(loaded.get_sentence_embedding_dimension())
            self.query_instruction = self._resolve_query_instruction(loaded)
            self._model = loaded
            logger.info(
                "loaded embedding model %s (dim %d, query instruction %s) in %.1fs",
                self.model,
                self._dim,
                "yes" if self.query_instruction else "no",
                time.time() - started,
            )
            return self._model

    @property
    def dim(self) -> int:
        if not self._dim:
            self._load()
        return self._dim

    @dim.setter
    def dim(self, value: int) -> None:
        self._dim = int(value)

    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def signature(self) -> str:
        # 维度由模型决定, 不写进指纹 (指纹在模型加载之前就会被读到, 那时维度还不知道)
        return "%s/%s" % (self.name, self.model)

    # ---------- 编码 ----------
    def _encode(self, texts: List[str], queries: bool) -> List[List[float]]:
        model = self._load()
        texts = list(texts)
        if queries and self.query_instruction:
            # 模型自己的配置里没有指令: 把默认指令加在问题前面, 然后走普通的 encode (文档那一路永远不加)
            texts = [self.query_instruction + text for text in texts]
            encoder = model.encode
        else:
            # sentence-transformers 3.x 起有 encode_query / encode_document (模型配置里带指令时 encode_query 会自动加);
            # 老版本没有这两个方法, 退回 encode
            encoder = getattr(model, "encode_query" if queries else "encode_document", None) or model.encode
        with self._lock:  # 推理不并发: 几个线程争着用同一个模型只会更慢
            raw = encoder(
                texts,
                batch_size=self.batch_size,
                normalize_embeddings=True,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        vectors: List[List[float]] = np.asarray(raw, dtype="float32").tolist()
        return self._post_process(vectors)

    def encode(self, texts: List[str]) -> List[List[float]]:
        """文档 / 段落"""
        return self._encode(texts, queries=False) if texts else []

    def encode_queries(self, texts: List[str]) -> List[List[float]]:
        """用户的问题 (需要检索指令的模型在这里加)"""
        return self._encode(texts, queries=True) if texts else []

    async def encode_queries_async(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return await asyncio.to_thread(self._encode, texts, True)


# ============================================================
#  4. Remote API Provider — 调用 OpenAI 兼容 Embedding API
# ============================================================


class RemoteAPIEmbeddingProvider(BaseEmbeddingProvider):
    """远程 HTTP Embedding API 调用者 (同步和异步两套入口, 共用同样的请求构造与重试策略)

    兼容 OpenAI / SiliconFlow / Dify 等 `/embeddings` 接口:
        POST {api_url}/embeddings   {"model": "...", "input": ["text1", "text2"]}
        -> {"data": [{"embedding": [...]}, ...]}

    维度: 构造时给了 dim 就按它校验; 没给 (0) 就在第一次调用后按返回结果自动探测。
    """

    name = "remote_api"

    def __init__(
        self,
        api_url: str,
        api_key: str = "",
        model: str = "bge-m3",
        dim: Optional[int] = None,
        timeout: int = 60,
        batch_size: int = 16,
        max_retries: int = 3,
        retry_backoff: float = 1.0,
    ):
        if not api_url:
            raise ValueError("api_url 不能为空")
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self._dim = int(dim or 0)
        self.timeout = timeout
        self.batch_size = max(1, batch_size)
        self.max_retries = max(1, max_retries)
        self.retry_backoff = max(0.0, retry_backoff)
        self._dim_lock = threading.Lock()

    # ---------- 属性 ----------
    @property
    def dim(self) -> int:
        """向量维度; 远程模型还没调用过且没有配置时为 0 (未知)"""
        return self._dim

    @dim.setter
    def dim(self, value: int) -> None:
        self._dim = int(value)

    @property
    def signature(self) -> str:
        # 维度可能是第一次调用之后才探测出来的, 指纹里只放 provider 和模型名
        return "%s/%s" % (self.name, self.model)

    # ---------- 公共部分 ----------
    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer %s" % self.api_key
        return headers

    def _batches(self, texts: List[str]) -> List[List[str]]:
        return [texts[i : i + self.batch_size] for i in range(0, len(texts), self.batch_size)]

    @staticmethod
    def _parse_embeddings(data: Any) -> List[List[float]]:
        vectors: List[List[float]] = []
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            for item in data["data"]:
                emb = item.get("embedding") if isinstance(item, dict) else None
                if emb is not None:
                    vectors.append([float(x) for x in emb])
        return vectors

    def _accept(self, vectors: List[List[float]]) -> List[List[float]]:
        """记录探测到的维度并校验"""
        with self._dim_lock:
            if self._dim <= 0 and vectors:
                self._dim = len(vectors[0])
            expected = self._dim
        validate_vectors(vectors, expected)
        return [normalize_vec(v) for v in vectors]

    def _finish(self, all_vectors: List[List[float]], texts: List[str]) -> List[List[float]]:
        if len(all_vectors) != len(texts):
            raise InternalError("Embedding 数量不匹配: 请求 %d 个，得到 %d 个" % (len(texts), len(all_vectors)))
        return self._accept(all_vectors)

    # ---------- 同步 ----------
    def encode(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        try:
            import httpx  # type: ignore
        except ImportError as e:
            raise InternalError("httpx 未安装，无法使用远程 Embedding API") from e

        all_vectors: List[List[float]] = []
        last_exc: Optional[Exception] = None
        with httpx.Client(timeout=self.timeout) as client:
            for batch_start in range(0, len(texts), self.batch_size):
                batch = texts[batch_start : batch_start + self.batch_size]
                payload = {"model": self.model, "input": batch}
                for attempt in range(1, self.max_retries + 1):
                    try:
                        resp = client.post("%s/embeddings" % self.api_url, headers=self._headers(), json=payload)
                        resp.raise_for_status()
                        vectors = self._parse_embeddings(resp.json())
                        if not vectors:
                            raise InternalError("API 响应中未找到 embedding 数据")
                        all_vectors.extend(vectors)
                        break
                    except Exception as e:
                        last_exc = e
                        if attempt < self.max_retries:
                            time.sleep(self.retry_backoff * (2 ** (attempt - 1)))
                            continue
                        raise InternalError(
                            "远程 Embedding API 调用失败 (已重试 %d 次): %s" % (self.max_retries, str(last_exc))
                        ) from e
        return self._finish(all_vectors, texts)

    # ---------- 异步 ----------
    async def encode_async(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        try:
            import httpx  # type: ignore
        except ImportError as e:
            raise InternalError("httpx 未安装，无法使用远程 Embedding API") from e

        all_vectors: List[List[float]] = []
        last_exc: Optional[Exception] = None
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for batch in self._batches(texts):
                payload = {"model": self.model, "input": batch}
                for attempt in range(1, self.max_retries + 1):
                    try:
                        resp = await client.post("%s/embeddings" % self.api_url, headers=self._headers(), json=payload)
                        resp.raise_for_status()
                        vectors = self._parse_embeddings(resp.json())
                        if not vectors:
                            raise InternalError("API 响应中未找到 embedding 数据")
                        all_vectors.extend(vectors)
                        break
                    except Exception as e:
                        last_exc = e
                        if attempt < self.max_retries:
                            await asyncio.sleep(self.retry_backoff * (2 ** (attempt - 1)))
                            continue
                        raise InternalError(
                            "远程 Embedding API 调用失败 (已重试 %d 次): %s" % (self.max_retries, str(last_exc))
                        ) from e
        return self._finish(all_vectors, texts)


# ============================================================
#  5. Caching Provider — LRU 缓存装饰器
# ============================================================


class CachingEmbeddingProvider(BaseEmbeddingProvider):
    """为任意 Provider 增加 LRU 缓存层

    相同文本不会重复向量化，可以显著降低 API 调用次数和耗时。
    线程安全: EmbeddingService 是进程级单例, 多个请求线程会同时访问这里。
    """

    name = "caching"

    def __init__(self, inner: BaseEmbeddingProvider, max_size: int = 1000):
        if inner is None:
            raise ValueError("inner provider 不能为空")
        self._inner = inner
        self.max_size = max(0, max_size)
        self._cache: OrderedDict[str, List[float]] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._lock = threading.Lock()

    # ---------- 属性 ----------
    @property
    def dim(self) -> int:
        return self._inner.dim

    @property
    def underlying(self) -> BaseEmbeddingProvider:
        return self._inner

    @property
    def signature(self) -> str:
        return self._inner.signature

    # ---------- 统计 ----------
    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "size": len(self._cache),
                "max_size": self.max_size,
                "hits": self._hits,
                "misses": self._misses,
            }

    def reset_stats(self) -> None:
        with self._lock:
            self._hits = 0
            self._misses = 0

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
        self.reset_stats()

    # ---------- 公开 API ----------
    def _lookup(self, texts: List[str]) -> tuple:
        """返回 (结果槽位, 未命中的下标, 未命中的文本)"""
        with self._lock:
            result: List[Optional[List[float]]] = [None] * len(texts)
            miss_indices: List[int] = []
            miss_texts: List[str] = []
            for i, text in enumerate(texts):
                key = self._make_key(text)
                cached = self._cache.get(key)
                if cached is not None:
                    result[i] = cached
                    self._cache.move_to_end(key)
                    self._hits += 1
                else:
                    miss_indices.append(i)
                    miss_texts.append(text)
            self._misses += len(miss_texts)
        return result, miss_indices, miss_texts

    def _store(self, texts: List[str], miss_indices: List[int], new_vectors: List[List[float]], result: list) -> None:
        with self._lock:
            for j, vec in zip(miss_indices, new_vectors):
                result[j] = vec
                key = self._make_key(texts[j])
                self._cache[key] = list(vec)
                self._cache.move_to_end(key)
            while len(self._cache) > self.max_size:
                self._cache.popitem(last=False)

    def encode(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        if self.max_size == 0:
            return self._inner.encode(texts)
        result, miss_indices, miss_texts = self._lookup(texts)
        if miss_texts:
            new_vectors = self._inner.encode(miss_texts)
            self._store(texts, miss_indices, new_vectors, result)
        return [list(v) for v in result]  # type: ignore[arg-type]

    async def encode_async(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        if self.max_size == 0:
            return await self._inner.encode_async(texts)
        result, miss_indices, miss_texts = self._lookup(texts)
        if miss_texts:
            new_vectors = await self._inner.encode_async(miss_texts)
            self._store(texts, miss_indices, new_vectors, result)
        return [list(v) for v in result]  # type: ignore[arg-type]

    def encode_queries(self, texts: List[str]) -> List[List[float]]:
        # 问题和文档在需要检索指令的模型里编码结果不同, 所以不共用文档那一份缓存
        return self._inner.encode_queries(texts)

    async def encode_queries_async(self, texts: List[str]) -> List[List[float]]:
        return await self._inner.encode_queries_async(texts)

    # ---------- 工具 ----------
    @staticmethod
    def _make_key(text: str) -> str:
        # 用 hash 避免 cache key 过大
        raw = (text or "").encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


# ============================================================
#  6. EmbeddingService — 统一门面
# ============================================================


class EmbeddingService:
    """统一的 Embedding 服务门面

    负责:
        - 根据配置选择具体 Provider
        - 统一的 encode / encode_async 接口
        - 叠加进程级缓存 (通过 get_embedding_service() 拿单例时, 缓存才是全进程共享的)
    """

    def __init__(
        self,
        provider: Optional[BaseEmbeddingProvider] = None,
        use_cache: bool = True,
        cache_size: int = 1000,
    ):
        self._base_provider = provider or MockEmbeddingProvider()
        if use_cache and cache_size > 0:
            self._provider: BaseEmbeddingProvider = CachingEmbeddingProvider(self._base_provider, max_size=cache_size)
        else:
            self._provider = self._base_provider

    @classmethod
    def from_settings(cls, settings: Any) -> EmbeddingService:
        """根据全局配置构造 EmbeddingService"""
        api_url = getattr(settings, "EMBEDDING_API_URL", "") or ""
        api_key = getattr(settings, "EMBEDDING_API_KEY", "") or ""
        model = getattr(settings, "EMBEDDING_MODEL", "bge-m3") or "bge-m3"
        batch_size = int(getattr(settings, "EMBEDDING_BATCH_SIZE", 16) or 16)
        timeout = int(getattr(settings, "EMBEDDING_TIMEOUT", 60) or 60)
        max_retries = int(getattr(settings, "EMBEDDING_MAX_RETRIES", 3) or 3)
        cache_size = int(getattr(settings, "EMBEDDING_CACHE_SIZE", 1000) or 1000)
        configured_dim = int(getattr(settings, "EMBEDDING_DEFAULT_DIM", 384) or 0)
        provider = (getattr(settings, "EMBEDDING_PROVIDER", "") or "auto").strip().lower()
        if provider == "auto":
            provider = "remote_api" if api_url else "hash"

        base: BaseEmbeddingProvider
        if provider == "remote_api":
            if not api_url:
                raise ValueError("EMBEDDING_PROVIDER=remote_api 需要配置 EMBEDDING_API_URL")
            base = RemoteAPIEmbeddingProvider(
                api_url=api_url,
                api_key=api_key,
                model=model,
                batch_size=batch_size,
                timeout=timeout,
                max_retries=max_retries,
                # 配成 0 表示按远程模型的返回结果自动探测
                dim=configured_dim if configured_dim > 0 else None,
            )
        elif provider == "local_model":
            base = SentenceTransformerEmbeddingProvider(
                model=(getattr(settings, "EMBEDDING_LOCAL_MODEL", "") or "").strip() or "BAAI/bge-small-zh-v1.5",
                device=getattr(settings, "EMBEDDING_DEVICE", "") or "",
                batch_size=batch_size,
                query_instruction=getattr(settings, "EMBEDDING_QUERY_INSTRUCTION", None),
                cache_folder=getattr(settings, "EMBEDDING_CACHE_DIR", "") or "",
            )
        elif provider == "hash":
            base = HashEmbeddingProvider(dim=configured_dim if configured_dim > 0 else 384)
        else:
            raise ValueError("EMBEDDING_PROVIDER 只能是 hash / local_model / remote_api / auto, 实际是 %r" % provider)

        return cls(provider=base, use_cache=(cache_size > 0), cache_size=cache_size)

    # ---------- 属性 ----------
    @property
    def dim(self) -> int:
        return self._provider.dim

    @property
    def provider_name(self) -> str:
        return self._base_provider.name

    @property
    def underlying(self) -> BaseEmbeddingProvider:
        return self._base_provider

    @property
    def signature(self) -> str:
        """当前 embedding 的「指纹」: provider/模型/维度。知识库里记着它, 换了模型就能发现向量过期"""
        return self._base_provider.signature

    @property
    def is_semantic(self) -> bool:
        """这个 embedding 认不认识语义 (哈希实现不认识: 只看字面重合)"""
        return self.provider_name != HashEmbeddingProvider.name

    # ---------- 公开 API ----------
    def encode(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return self._provider.encode(texts)

    def encode_queries(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return self._provider.encode_queries(texts)

    async def encode_queries_async(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return await self._provider.encode_queries_async(texts)

    async def encode_query_async(self, text: str) -> List[float]:
        vectors = await self.encode_queries_async([text])
        return vectors[0] if vectors else []

    async def encode_async(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return await self._provider.encode_async(texts)

    def encode_single(self, text: str) -> List[float]:
        vectors = self._provider.encode([text])
        return vectors[0] if vectors else []

    async def encode_single_async(self, text: str) -> List[float]:
        vectors = await self._provider.encode_async([text])
        return vectors[0] if vectors else []

    def encode_batch(self, texts: List[str]) -> List[List[float]]:
        """批量编码 — 与 encode 等价，语义别名以便调用方选用"""
        return self.encode(list(texts))

    def encode_to_numpy(self, texts: List[str]):
        vectors = self.encode(texts)
        if not vectors:
            return None
        if _HAS_NUMPY:
            return np.array(vectors, dtype="float32")
        return vectors

    # ---------- 质量评估辅助 ----------
    DEFAULT_QUALITY_SAMPLES = [
        "RAG (Retrieval-Augmented Generation) 结合了检索与语言模型生成。",
        "向量数据库存储高维向量用于相似度搜索。",
        "大语言模型如 GPT 和 Llama 用于文本生成任务。",
        "文档分块是将长文本切分为较小片段以便向量化。",
        "Python 是一种解释型高级编程语言。",
    ]

    async def quality_report_async(self, sample_texts: Optional[List[str]] = None) -> Dict[str, Any]:
        """质量报告 (异步: 向量计算放到线程 / 异步 HTTP 里)"""
        samples = sample_texts or self.DEFAULT_QUALITY_SAMPLES
        vectors = await self.encode_async(samples)
        return self._build_quality_report(samples, vectors)

    def quality_report(self, sample_texts: Optional[List[str]] = None) -> Dict[str, Any]:
        """生成当前 Embedding 服务的快速质量报告 (同步)"""
        samples = sample_texts or self.DEFAULT_QUALITY_SAMPLES
        return self._build_quality_report(samples, self.encode(samples))

    def _build_quality_report(self, samples: List[str], vectors: List[List[float]]) -> Dict[str, Any]:
        dim = self.dim

        sim_matrix: List[List[float]] = []
        for i in range(len(vectors)):
            row: List[float] = [round(cosine_similarity(vectors[i], vectors[j]), 4) for j in range(len(vectors))]
            sim_matrix.append(row)

        norms = [round(math.sqrt(sum(x * x for x in v)), 4) for v in vectors]
        dim_ok = dim <= 0 or all(len(v) == dim for v in vectors)
        finite_ok = all(math.isfinite(x) for v in vectors for x in v)

        return {
            "provider": self.provider_name,
            "dim": dim,
            "sample_count": len(vectors),
            "sample_texts": samples,
            "dim_ok": dim_ok,
            "finite_ok": finite_ok,
            "norms": norms,
            "cosine_similarity_matrix": sim_matrix,
        }


# ============================================================
#  进程级单例
# ============================================================
# 以前每个请求都 new 一个 EmbeddingService, 它自带的 LRU 缓存因此只活一个请求, 基本命不中。
# 代码里统一通过 get_embedding_service() 取同一个实例。

_embedding_service: Optional[EmbeddingService] = None
_embedding_service_lock = threading.Lock()


def get_embedding_service() -> EmbeddingService:
    global _embedding_service
    if _embedding_service is None:
        with _embedding_service_lock:
            if _embedding_service is None:
                _embedding_service = EmbeddingService.from_settings(settings)
    return _embedding_service


def reset_embedding_service() -> None:
    """丢弃单例 (配置变了之后重新创建; 测试之间也会调用)"""
    global _embedding_service
    with _embedding_service_lock:
        _embedding_service = None


# ============================================================
#  公开导出
# ============================================================

__all__ = [
    "BaseEmbeddingProvider",
    "MockEmbeddingProvider",
    "HashEmbeddingProvider",
    "SentenceTransformerEmbeddingProvider",
    "RemoteAPIEmbeddingProvider",
    "CachingEmbeddingProvider",
    "EmbeddingService",
    "EmbeddingUnavailable",
    "HASH_PROVIDER_NAME",
    "default_query_instruction",
    "get_embedding_service",
    "reset_embedding_service",
    "sentence_transformers_installed",
    "is_legacy_embedding_label",
    "normalize_vec",
    "cosine_similarity",
    "validate_vectors",
]

# 旧名字 (以前叫 LocalNumpy): 保留一个别名, 外部有引用也不会断
LocalNumpyEmbeddingProvider = HashEmbeddingProvider

HASH_PROVIDER_NAME = HashEmbeddingProvider.name

# 旧版本在 knowledge_bases.embedding_model 里存的是调用方随手填的名字 (默认 "default"), 不是指纹。
# 这些值一律按「没记录」处理。
_LEGACY_EMBEDDING_LABELS = ("", "default", "none", "null", "unknown")


def is_legacy_embedding_label(value: object) -> bool:
    """知识库上记的 embedding 是不是旧版本的占位名字 (而不是 provider/模型 这种指纹)"""
    return (value.strip().lower() if isinstance(value, str) else "") in _LEGACY_EMBEDDING_LABELS

"""启动配置校验: 不安全的配置在进程起来之前就被拒绝, 而不是在第一个登录请求上 500

背景: compose 里 SECRET_KEY 传了空串, APP_ENV=development 下进程照常启动,
直到注册 / 登录签发令牌时才因为「HMAC key must not be empty」崩掉 —— 这种配置问题应该在启动时暴露。
"""

from __future__ import annotations

import pytest

from app.core.config import APP_VERSION, PLACEHOLDER_SECRET_KEY, Settings, settings


GOOD_KEY = "unit-test-only-secret-key-0123456789abcdef0123456789abcdef"
# 默认的 embedding 是字面哈希 (auto 没配 API), 生产环境会拒绝 —— 这里默认给一个远程 API, 让密钥的用例只测密钥
REAL_EMBEDDING = {"EMBEDDING_PROVIDER": "remote_api", "EMBEDDING_API_URL": "https://embedding.example/v1"}


def _settings(**overrides):
    values = {"APP_ENV": "development", "SECRET_KEY": PLACEHOLDER_SECRET_KEY, "APP_DEBUG": False, **REAL_EMBEDDING}
    values.update(overrides)
    return Settings(**values)


class TestValidateForRuntime:
    def test_development_accepts_the_placeholder_key(self):
        _settings(APP_ENV="development").validate_for_runtime()  # 不抛异常
        _settings(APP_ENV="test").validate_for_runtime()

    @pytest.mark.parametrize("app_env", ["development", "test", "production"])
    def test_empty_key_is_rejected_in_every_environment(self, app_env):
        with pytest.raises(RuntimeError, match="SECRET_KEY"):
            _settings(APP_ENV=app_env, SECRET_KEY="").validate_for_runtime()

    def test_production_rejects_the_placeholder_key(self):
        with pytest.raises(RuntimeError, match="占位符"):
            _settings(APP_ENV="production").validate_for_runtime()

    def test_production_rejects_a_short_key(self):
        with pytest.raises(RuntimeError, match="至少要"):
            _settings(APP_ENV="production", SECRET_KEY="too-short").validate_for_runtime()

    def test_production_rejects_debug_mode(self):
        with pytest.raises(RuntimeError, match="APP_DEBUG"):
            _settings(APP_ENV="production", SECRET_KEY=GOOD_KEY, APP_DEBUG=True).validate_for_runtime()

    def test_production_accepts_a_proper_key(self):
        _settings(APP_ENV="production", SECRET_KEY=GOOD_KEY).validate_for_runtime()

    def test_staging_is_treated_as_strictly_as_production(self):
        with pytest.raises(RuntimeError, match="占位符"):
            _settings(APP_ENV="staging").validate_for_runtime()


class TestEmbeddingGuard:
    """生产环境不能带着字面哈希 embedding 起来 (它没有语义, 检索质量靠不住); 配置不完整的 provider 在哪个环境都拒绝"""

    HASH = {"EMBEDDING_PROVIDER": "auto", "EMBEDDING_API_URL": ""}

    def test_production_rejects_the_character_hash_embedding(self):
        with pytest.raises(RuntimeError, match="字面哈希 embedding"):
            _settings(APP_ENV="production", SECRET_KEY=GOOD_KEY, **self.HASH).validate_for_runtime()

    def test_production_accepts_it_when_explicitly_allowed(self):
        _settings(
            APP_ENV="production", SECRET_KEY=GOOD_KEY, EMBEDDING_ALLOW_HASH=True, **self.HASH
        ).validate_for_runtime()

    @pytest.mark.parametrize("app_env", ["development", "test"])
    def test_development_accepts_the_character_hash_embedding(self, app_env):
        _settings(APP_ENV=app_env, **self.HASH).validate_for_runtime()

    def test_production_accepts_a_local_model(self):
        pytest.importorskip("sentence_transformers")
        _settings(APP_ENV="production", SECRET_KEY=GOOD_KEY, EMBEDDING_PROVIDER="local_model").validate_for_runtime()

    def test_local_model_without_the_dependency_is_rejected_in_every_environment(self, monkeypatch):
        monkeypatch.setattr("app.core.config._module_installed", lambda name: False)
        for app_env in ("development", "test", "production"):
            with pytest.raises(RuntimeError, match="sentence-transformers"):
                _settings(APP_ENV=app_env, EMBEDDING_PROVIDER="local_model").validate_for_runtime()

    def test_local_model_without_a_model_name_is_rejected(self):
        with pytest.raises(RuntimeError, match="EMBEDDING_LOCAL_MODEL"):
            _settings(EMBEDDING_PROVIDER="local_model", EMBEDDING_LOCAL_MODEL=" ").validate_for_runtime()

    def test_remote_api_without_a_url_is_rejected_in_every_environment(self):
        for app_env in ("development", "test", "production"):
            with pytest.raises(RuntimeError, match="EMBEDDING_API_URL"):
                _settings(APP_ENV=app_env, EMBEDDING_PROVIDER="remote_api", EMBEDDING_API_URL="").validate_for_runtime()

    @pytest.mark.parametrize("app_env", ["development", "production"])
    def test_unknown_provider_is_rejected_in_every_environment(self, app_env):
        with pytest.raises(RuntimeError, match="EMBEDDING_PROVIDER 只能是"):
            _settings(APP_ENV=app_env, SECRET_KEY=GOOD_KEY, EMBEDDING_PROVIDER="banana").validate_for_runtime()


class TestCreateApp:
    def test_app_refuses_to_start_without_a_secret_key(self, monkeypatch):
        # 回归: development + 空密钥过去能启动, 然后在第一个登录请求上崩溃
        from app.main import create_app

        monkeypatch.setattr(settings, "SECRET_KEY", "")
        with pytest.raises(RuntimeError, match="SECRET_KEY"):
            create_app()

    def test_health_and_openapi_report_the_same_version(self):
        from app.api.health import __version__
        from app.main import app

        assert __version__ == APP_VERSION
        assert app.version == APP_VERSION

"""全局配置

所有可调参数集中在这里，按环境变量 / .env 覆盖 (环境变量优先)。

启动时的硬规则 (由 validate_for_runtime 检查, 不满足进程直接起不来):
  1. SECRET_KEY 不能为空 —— 任何环境下都一样 (空密钥签不出登录令牌, 第一个登录请求就是 500)
  2. APP_ENV 不是 development / test 时，SECRET_KEY 不能是代码里的占位符，且至少 32 字节
  3. APP_ENV 不是 development / test 时，不能开 APP_DEBUG (会把异常堆栈和 SQL 参数返回给客户端)
"""

from pathlib import Path
from typing import Dict, List, Optional


try:
    from pydantic_settings import BaseSettings
except ImportError:  # pragma: no cover - 没装 pydantic-settings 时退回 pydantic v1 自带的
    from pydantic import BaseSettings


PLACEHOLDER_SECRET_KEY = "change-this-in-production"
_DEV_ENVIRONMENTS = ("development", "test")

# 应用版本号 (OpenAPI 文档和 /health 里显示的都是它)
APP_VERSION = "2.1.0"

# EMBEDDING_PROVIDER 允许的取值 (hash = 字面哈希, 只适合开发和测试)
_EMBEDDING_PROVIDERS = ("auto", "hash", "local_model", "remote_api")

# 相关性下限的内置默认值, 按 embedding provider 的分数分布定 (评估集 backend/evaluation/retrieval_eval.yaml 实测):
#   hash        0.35  相关 0.3~0.5, 无关最高 0.26
#   local_model 0.45  bge-small-zh-v1.5 带检索指令: 相关的最低 0.47, 无关的最高 0.52 —— 两者有重叠,
#                     0.45 时 8 条无关查询拒答 7 条, recall@5 0.96; 提到 0.54 能全拒答但 recall@5 掉到 0.86
#   remote_api  没有内置值 (远程模型差别太大), 用 RAG_MIN_SCORE, 或者按模型用 RAG_MIN_SCORE_OVERRIDES 标定
_BUILTIN_MIN_SCORE = {"hash": 0.35, "local_model": 0.45}

_warned: set = set()


def _module_installed(name: str) -> bool:
    """包装了没有 (只查模块在不在, 不导入它 —— torch 导入要好几百 MB 内存)"""
    import importlib.util

    return importlib.util.find_spec(name) is not None


def logger_once(message: str) -> None:
    """同一条提醒在进程里只打一次 (配置对象不该依赖 logging 模块, 放在这里只为启动提醒)"""
    if message in _warned:
        return
    _warned.add(message)
    try:
        from app.core.logging import logger

        logger.warning(message)
    except Exception:  # pragma: no cover - 日志模块出问题时提醒也不能让启动失败
        pass


class Settings(BaseSettings):
    """全局配置管理"""

    APP_NAME: str = "RAG Knowledge Base System"
    APP_ENV: str = "development"
    APP_DEBUG: bool = False
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    # 启动时自动执行 alembic upgrade head。多实例部署不要开 (多个实例同时迁移会抢),
    # 用 compose 的 migrate 服务或 CI 里的显式步骤; 单实例开发可以开。
    RUN_MIGRATIONS_ON_STARTUP: bool = False

    # ===== 数据库 (PostgreSQL) =====
    # 异步驱动 URL (asyncpg) — 用于 API 层
    DATABASE_URL: str = "postgresql+asyncpg://rag_user:rag_dev_password@localhost:5432/rag_system"
    # 同步驱动 URL (psycopg2) — 用于 Alembic 迁移、Celery Worker
    DATABASE_SYNC_URL: str = "postgresql+psycopg2://rag_user:rag_dev_password@localhost:5432/rag_system"

    # 连接池
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 3600
    # SQLite 等锁的最长秒数 (写操作并发时数据库会锁表)
    SQLITE_TIMEOUT_SECONDS: int = 30

    # ===== Redis =====
    REDIS_URL: str = "redis://localhost:6379/0"

    # ===== Celery (Phase 3) =====
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"
    CELERY_TASK_TIME_LIMIT: int = 600  # 单任务最大执行时间 (秒)
    CELERY_TASK_SOFT_TIME_LIMIT: int = 540  # 软超时 (提前 60s 通知)
    CELERY_WORKER_PREFETCH_MULTIPLIER: int = 1  # 每次只取 1 个任务 (公平调度)
    CELERY_WORKER_MAX_TASKS_PER_CHILD: int = 100  # 子进程执行 100 个任务后回收 (防内存泄漏)
    # Celery 投递失败后，这段时间内不再重试 (直接走本地兜底)，避免 broker 掉线时每个请求都去等连接超时
    CELERY_CIRCUIT_OPEN_SECONDS: int = 60

    # ===== 限流 =====
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_ANONYMOUS: int = 30  # 匿名: 次 / 窗口
    RATE_LIMIT_AUTHENTICATED: int = 120  # 已登录: 次 / 窗口
    RATE_LIMIT_ADMIN: int = 600  # 管理员: 次 / 窗口
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    # 登录失败锁定 (按用户名 + IP 计数)
    LOGIN_MAX_FAILURES: int = 5
    LOGIN_LOCKOUT_SECONDS: int = 600

    # ===== 反向代理 =====
    # 部署在 nginx / traefik 等反向代理后面时开启, 才会从 X-Forwarded-For 取客户端 IP
    # (否则所有请求的 IP 都是代理的地址, 限流会把所有人算成同一个客户端)
    TRUSTED_PROXY_ENABLED: bool = False
    TRUSTED_PROXY_IPS: str = "127.0.0.1"  # 逗号分隔; 只信任这些地址发来的转发头

    # ===== 鉴权 =====
    SECRET_KEY: str = PLACEHOLDER_SECRET_KEY
    SECRET_KEY_MIN_LENGTH: int = 32
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_EXPIRE_MINUTES: int = 15
    JWT_REFRESH_EXPIRE_DAYS: int = 7

    # ===== 大语言模型 (LLM) 配置 =====
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_API_URL: str = "https://api.deepseek.com/v1"
    DEEPSEEK_MODEL: str = "deepseek-chat"

    OPENAI_API_KEY: str = ""
    OPENAI_API_URL: str = "https://api.openai.com/v1"
    OPENAI_MODEL: str = "gpt-3.5-turbo"

    LLM_PROVIDER: str = "mock"
    LLM_CUSTOM_API_URL: str = ""
    LLM_CUSTOM_API_KEY: str = ""
    LLM_CUSTOM_MODEL: str = "custom-model"

    LLM_TEMPERATURE: float = 0.3
    LLM_MAX_TOKENS: int = 1024
    LLM_TOP_P: float = 0.9
    LLM_TIMEOUT: int = 60
    LLM_MAX_RETRIES: int = 3
    LLM_RETRY_BACKOFF: float = 1.5

    # ===== Embedding 配置 =====
    # 用哪一个 embedding:
    #   hash         字符哈希向量: 不联网、不装模型, 但只看字面重合, 没有语义 —— 只适合开发和测试
    #   local_model  进程内加载一个真实的模型 (sentence-transformers, 见 EMBEDDING_LOCAL_MODEL)
    #   remote_api   远程 HTTP Embedding API (OpenAI / SiliconFlow 等兼容接口, 见 EMBEDDING_API_URL)
    #   auto         配了 EMBEDDING_API_URL 就用 remote_api, 否则 hash
    # 生产环境 (APP_ENV 不是 development / test) 以 hash 启动会被拒绝, 见 validate_for_runtime。
    EMBEDDING_PROVIDER: str = "auto"
    EMBEDDING_API_KEY: str = ""
    EMBEDDING_API_URL: str = ""
    # 远程 API 用的模型名
    EMBEDDING_MODEL: str = "bge-m3"
    # 本地模型: huggingface.co 上的模型名, 或者已经下载好的模型目录。bge-small-zh-v1.5 是中文模型, 512 维, CPU 上也很快。
    # 下载需要能访问 huggingface.co (或者把 HF_ENDPOINT 指向镜像站); 模型缓存在 HF_HOME 下。
    EMBEDDING_LOCAL_MODEL: str = "BAAI/bge-small-zh-v1.5"
    # 本地模型跑在哪: cpu / cuda / 留空自动
    EMBEDDING_DEVICE: str = ""
    # 本地模型的问题检索指令 (只加在用户问题前面, 文档不加)。
    # 留空 = 按模型名自动决定 (BGE 系列有官方指令); "-" = 不加; 其它值 = 固定用这句。
    EMBEDDING_QUERY_INSTRUCTION: str = ""
    # 模型下载 / 缓存目录。留空用 huggingface 的默认位置 (HF_HOME, 再否则 ~/.cache/huggingface)。
    # 第一次使用需要能访问 huggingface.co, 或者把 HF_ENDPOINT 指向镜像站。
    EMBEDDING_CACHE_DIR: str = ""
    EMBEDDING_BATCH_SIZE: int = 16
    EMBEDDING_TIMEOUT: int = 60
    EMBEDDING_CACHE_SIZE: int = 1000
    EMBEDDING_MAX_RETRIES: int = 3
    # 向量维度。决定 pgvector 列的类型 (迁移时写入), 换模型要同时改它并重建索引 (python -m app.cli reindex --dim N)。
    # 设为 0 表示用远程 API 时按返回结果自动探测 (只有 SQLite 模式能这样做: 列是 JSON, 没有固定维度)。
    # bge-small-zh-v1.5 是 512 维; 字面哈希向量的维度可以随便定 (默认 384)。
    EMBEDDING_DEFAULT_DIM: int = 384
    # 生产环境确实只需要字面匹配时, 用它显式放行 hash embedding
    EMBEDDING_ALLOW_HASH: bool = False

    # ===== RAG 检索配置 =====
    RAG_TOP_K: int = 5
    # 相关性下限: 查询与片段的余弦相似度 (0~1), 低于它的片段不作为回答依据。
    # hash / local_model 各有内置的标定值 (见文件头的 _BUILTIN_MIN_SCORE); 这里是其它 provider (remote_api) 的下限,
    # 以及想一刀切时所有 provider 的兜底。换了模型先用 `python -m app.cli eval` 看分数分布再调。
    RAG_MIN_SCORE: float = 0.35
    # 关键词覆盖率下限: 查询内容有这个比例以上出现在片段里 (英文按词、中文按双字组合),
    # 就视为相关, 不受上面向量下限的约束。字面哈希向量在中文上的余弦相似度只有 0.2 左右,
    # 中文查询主要靠这一条被检索到; 换成真实模型后它继续负责编号、专有名词这类「必须逐字命中」的查询。
    # 它同时是 BM25 候选参与融合的门槛 (见 RetrievalService.search)。
    RAG_KEYWORD_MIN_COVERAGE: float = 0.5
    # 按 embedding 分别覆盖下限, 形如 "hash=0.35,local_model=0.45,remote_api/bge-m3=0.4"。
    # 键可以是 provider 名, 也可以是更具体的「provider/模型」; 越具体的优先级越高, 都高于内置值和 RAG_MIN_SCORE。
    RAG_MIN_SCORE_OVERRIDES: str = ""
    RAG_MAX_CONTEXT_CHARS: int = 3000
    # 每路候选取 top_k 的多少倍再融合
    RAG_CANDIDATE_MULTIPLIER: int = 4
    # 重排 (可选): 需要 sentence-transformers 和模型文件, 不可用时自动跳过
    RAG_RERANK_ENABLED: bool = False
    RAG_RERANK_MODEL: str = "BAAI/bge-reranker-base"

    # ===== 文件存储 =====
    # 向量存在数据库的 chunks.embedding 里, 没有单独的向量文件目录
    UPLOAD_DIR: str = "./data/uploads"
    MAX_UPLOAD_SIZE: int = 20 * 1024 * 1024  # 单文件上传大小上限 (bytes)
    # 不超过这个大小的文件在当前请求里处理完 (放到线程池, 不阻塞事件循环);
    # 更大的文件交给 Celery 异步处理。Celery 不可用时一律在请求里处理。
    UPLOAD_INLINE_MAX_BYTES: int = 512 * 1024
    # 卡在 processing 状态超过这么久的文档视为处理中断, 可以重新入队
    DOCUMENT_STUCK_SECONDS: int = 900
    # 分块策略:
    #   paragraph  (默认) 按段落 → 句子切分再合并 (原有行为)
    #   recursive  按分隔符递归切分
    #   markdown   按标题结构切分 (适合 Markdown / 技术文档)
    #   semantic   按语义边界切分 (需要 sentence-transformers, 没装会退回 recursive)
    CHUNKING_STRATEGY: str = "paragraph"

    # ===== 索引缓存 (SQLite 模式: 向量从表里读进内存做精确检索) =====
    INDEX_CACHE_MAX_KBS: int = 32

    # ===== 外部集成 / Webhook =====
    SHOPIFY_WEBHOOK_SECRET: str = ""
    # webhook 令牌有效期 (天); 0 表示不过期
    WEBHOOK_TOKEN_TTL_DAYS: int = 0

    # ===== 健康检查 =====
    # readiness 里每个依赖检查的超时 (秒); 超过即视为该依赖不可用, 不无限等待。
    # 1 秒足够 (正常的检查只要几十毫秒), 这样依赖卡住时探针也能在 1 秒左右给出 503
    HEALTH_CHECK_TIMEOUT_SECONDS: float = 1.0

    # ===== CORS =====
    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:5173"

    # ===== OAuth2 三方登录 (Phase 5) =====
    OAUTH_GITHUB_CLIENT_ID: str = ""
    OAUTH_GITHUB_CLIENT_SECRET: str = ""
    OAUTH_GOOGLE_CLIENT_ID: str = ""
    OAUTH_GOOGLE_CLIENT_SECRET: str = ""
    OAUTH_REDIRECT_BASE: str = "http://localhost:8000/api/v1/oauth"
    # 登录成功后跳回的前端页面; 一次性授权码放在这个 URL 上, 由前端再用它换取令牌
    OAUTH_FRONTEND_CALLBACK_URL: str = "http://localhost:5173/oauth/callback"

    class Config:
        env_file = ".env"
        case_sensitive = True

    # ============================================================
    #  派生属性
    # ============================================================
    @property
    def cors_origin_list(self) -> List[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]

    @property
    def is_sqlite(self) -> bool:
        return "sqlite" in self.DATABASE_URL

    @property
    def is_development(self) -> bool:
        return self.APP_ENV.strip().lower() in _DEV_ENVIRONMENTS

    @property
    def database_url_async(self) -> str:
        """返回异步驱动 URL"""
        url = self.DATABASE_URL
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url

    @property
    def database_url_sync(self) -> str:
        """返回同步驱动 URL (Alembic 用)"""
        url = self.DATABASE_SYNC_URL or self.DATABASE_URL
        if url.startswith("postgresql+asyncpg://"):
            return url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
        return url

    @property
    def trusted_proxy_ips(self) -> List[str]:
        return [ip.strip() for ip in self.TRUSTED_PROXY_IPS.split(",") if ip.strip()]

    @property
    def embedding_provider_name(self) -> str:
        """实际会用哪个 embedding provider (auto 在这里落成具体的名字)"""
        provider = (self.EMBEDDING_PROVIDER or "auto").strip().lower()
        if provider == "auto":
            return "remote_api" if self.EMBEDDING_API_URL else "hash"
        return provider

    @property
    def rag_min_score_by_provider(self) -> Dict[str, float]:
        """RAG_MIN_SCORE_OVERRIDES 解析结果: {"provider名": 下限}"""
        result: Dict[str, float] = {}
        for item in self.RAG_MIN_SCORE_OVERRIDES.split(","):
            item = item.strip()
            if not item or "=" not in item:
                continue
            name, _, value = item.partition("=")
            try:
                result[name.strip()] = float(value)
            except ValueError:
                continue
        return result

    def min_score_for(self, provider_name: str, signature: Optional[str] = None) -> float:
        """某个 embedding 实际生效的相关性下限

        优先级: RAG_MIN_SCORE_OVERRIDES 里的「provider/模型」-> provider 名 -> 内置标定值 -> RAG_MIN_SCORE。
        signature 是 EmbeddingService.signature (例如 "remote_api/bge-m3"); hash 的签名带维度, 只按 provider 匹配。
        """
        overrides = self.rag_min_score_by_provider
        if signature and signature in overrides:
            return overrides[signature]
        if provider_name in overrides:
            return overrides[provider_name]
        return _BUILTIN_MIN_SCORE.get(provider_name, self.RAG_MIN_SCORE)

    @property
    def active_llm_name(self) -> str:
        """当前激活的 LLM provider 名称"""
        provider = (self.LLM_PROVIDER or "mock").strip().lower()
        mapping = {
            "mock": "MockLLM (无 API Key 时的开发回退)",
            "deepseek": "DeepSeek (%s)" % (self.DEEPSEEK_MODEL or "deepseek-chat"),
            "openai": "OpenAI (%s)" % (self.OPENAI_MODEL or "gpt-3.5-turbo"),
            "custom": "Custom (%s)" % (self.LLM_CUSTOM_MODEL or "custom-model"),
        }
        return mapping.get(provider, mapping["mock"])

    def ensure_dirs(self) -> None:
        Path(self.UPLOAD_DIR).mkdir(parents=True, exist_ok=True)

    # ============================================================
    #  启动校验
    # ============================================================
    def validate_for_runtime(self) -> None:
        """启动校验: 不安全的配置直接拒绝启动。

        空密钥在任何环境下都拒绝 (根本签不出令牌); 占位密钥 / 过短的密钥 / APP_DEBUG
        只在 development / test 之外拒绝。

        Raises:
            RuntimeError: 配置不满足当前环境的要求
        """
        strict = not self.is_development
        problems: List[str] = []
        if not self.SECRET_KEY:
            problems.append(
                'SECRET_KEY 没有配置, 无法签发登录令牌 (生成: python -c "import secrets; print(secrets.token_hex(32))")'
            )
        elif strict and self.SECRET_KEY == PLACEHOLDER_SECRET_KEY:
            problems.append("SECRET_KEY 还是代码里的占位符 (任何人都能用它伪造登录令牌)")
        elif strict and len(self.SECRET_KEY.encode("utf-8")) < self.SECRET_KEY_MIN_LENGTH:
            problems.append(
                'SECRET_KEY 至少要 %d 字节 (生成: python -c "import secrets; print(secrets.token_hex(32))")'
                % self.SECRET_KEY_MIN_LENGTH
            )
        if strict and self.APP_DEBUG:
            problems.append("生产环境不能开 APP_DEBUG (会把异常堆栈和 SQL 参数返回给客户端)")
        if (self.EMBEDDING_PROVIDER or "auto").strip().lower() not in _EMBEDDING_PROVIDERS:
            problems.append(
                "EMBEDDING_PROVIDER 只能是 %s, 实际是 %r" % (" / ".join(_EMBEDDING_PROVIDERS), self.EMBEDDING_PROVIDER)
            )
        elif self.embedding_provider_name == "hash" and not self.EMBEDDING_ALLOW_HASH:
            if strict:
                problems.append(
                    "生产环境不能使用字面哈希 embedding (它只看字面重合, 没有语义, 同义词和换种说法都检索不到)。"
                    "请配置 EMBEDDING_PROVIDER=local_model (本地模型, 需要安装 requirements-ml.txt) "
                    "或 remote_api (设置 EMBEDDING_API_URL); 确实只需要字面匹配时设 EMBEDDING_ALLOW_HASH=true"
                )
            else:
                logger_once(
                    "当前 embedding 是字面哈希 (EMBEDDING_PROVIDER=hash): 只看字面重合, 没有语义。"
                    "语义检索请配置 EMBEDDING_PROVIDER=local_model 或 remote_api"
                )
        elif self.embedding_provider_name == "remote_api" and not (self.EMBEDDING_API_URL or "").strip():
            problems.append("EMBEDDING_PROVIDER=remote_api 需要配置 EMBEDDING_API_URL")
        elif self.embedding_provider_name == "local_model" and not (self.EMBEDDING_LOCAL_MODEL or "").strip():
            problems.append("EMBEDDING_PROVIDER=local_model 需要配置 EMBEDDING_LOCAL_MODEL (模型名或模型目录)")
        elif self.embedding_provider_name == "local_model" and not _module_installed("sentence_transformers"):
            problems.append(
                "EMBEDDING_PROVIDER=local_model 需要 sentence-transformers: pip install -r requirements-ml.txt "
                "(Docker 镜像用 INSTALL_ML=1 构建)"
            )
        if problems:
            raise RuntimeError(
                "当前 APP_ENV=%s 不允许这个配置，请通过环境变量修正后重试:\n  - %s"
                % (self.APP_ENV, "\n  - ".join(problems))
            )


settings = Settings()

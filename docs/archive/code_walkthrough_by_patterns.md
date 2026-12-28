# RAG-PY 代码走读文档

> 本文档覆盖 RAG-PY 项目（排除 `test-platform` 目录），对重复代码模式进行归纳总结，对独特设计进行完整代码粘贴和逐行解释。

---

## 目录

- [1. 项目概览与架构](#1-项目概览与架构)
- [2. 入口和配置层](#2-入口和配置层)
- [3. Core 层](#3-core-层)
- [4. Middleware 层](#4-middleware-层)
- [5. Models/Entities 层](#5-modelsentities-层)
- [6. Schemas 层](#6-schemas-层)
- [7. API 层](#7-api-层)
- [8. Services 层](#8-services-层)
- [9. Processors 层](#9-processors-层)
- [10. Tasks/Agents 层](#10-tasksagents-层)

---

## 1. 项目概览与架构

### 1.1 技术栈总览

| 层级 | 技术选型 |
|------|----------|
| Web 框架 | FastAPI（异步） |
| ORM | SQLAlchemy 2.0（asyncpg 异步引擎 + psycopg2 同步引擎） |
| 数据库 | PostgreSQL + pgvector（向量存储） |
| 降级数据库 | SQLite（开发/测试环境） |
| 缓存 | L1 本地 LRU（cachetools） + L2 Redis |
| 消息队列 | Celery（Redis broker） |
| 向量检索 | FAISS（降级）/ pgvector（生产） |
| LLM | OpenAI 兼容 API / 本地模型 / 模拟降级 |
| 日志 | structlog（结构化 JSON） |
| 监控 | Prometheus（HTTP + RAG 业务 + 系统指标） |
| 链路追踪 | OpenTelemetry（可选） |
| 容器化 | Docker 多阶段构建 + docker-compose（6 服务） |

### 1.2 项目目录结构

```
RAG-PY/
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI 应用工厂
│   │   ├── core/                    # 核心基础设施
│   │   │   ├── config.py            # Pydantic Settings 配置
│   │   │   ├── security.py          # 安全（JWT、密码哈希、Token 黑名单）
│   │   │   ├── redis.py             # Redis 客户端
│   │   │   ├── cache.py             # 多级缓存（L1 LRU + L2 Redis）
│   │   │   ├── celery_app.py        # Celery 配置
│   │   │   ├── exceptions.py        # 自定义异常 + 全局处理器
│   │   │   ├── logging.py           # structlog 结构化日志
│   │   │   ├── metrics.py           # Prometheus 指标
│   │   │   └── middleware/          # 中间件
│   │   │       ├── tracing.py       # 请求追踪（trace_id 注入）
│   │   │       ├── metrics.py       # HTTP 指标采集
│   │   │       ├── security.py      # 安全响应头
│   │   │       ├── idempotency.py   # 幂等性
│   │   │       ├── rate_limit.py    # 限流
│   │   │       └── audit.py         # 审计日志
│   │   ├── models/                  # 数据模型
│   │   │   ├── database.py          # 数据库引擎 + 种子数据
│   │   │   ├── entities/            # SQLAlchemy ORM 实体
│   │   │   ├── schemas/             # Pydantic 请求/响应 Schema
│   │   │   ├── schemas.py           # 统一 Schema 导出
│   │   │   └── response.py          # 统一响应包装
│   │   ├── api/                     # API 路由
│   │   │   ├── dependencies.py      # 依赖注入
│   │   │   ├── health.py            # 健康检查
│   │   │   └── v1/                  # v1 路由
│   │   ├── services/                # 业务逻辑层
│   │   ├── processors/              # 核心处理器
│   │   │   ├── document/            # 文档处理（解析、分块）
│   │   │   ├── embedding/           # 向量化
│   │   │   ├── llm/                 # LLM 调用
│   │   │   └── retrieval/           # 检索（向量存储、重排序）
│   │   ├── tasks/                   # Celery 异步任务
│   │   └── agents/                  # ReAct Agent（Day 10+）
│   └── start.py                     # 本地开发启动脚本
├── docker/
│   └── Dockerfile                   # 多阶段构建
├── docker-compose.yml               # 6 服务编排
└── pyproject.toml                   # 项目配置（lint/format/test）
```

### 1.3 请求处理流程

```
客户端请求
  → Nginx（反向代理）
    → FastAPI（ASGI - uvicorn）
      → TracingMiddleware（trace_id 注入）
      → MetricsMiddleware（HTTP 指标采集）
      → SecurityMiddleware（安全头 + 请求体大小限制）
      → IdempotencyMiddleware（幂等性检查）
      → RateLimitMiddleware（滑动窗口限流）
      → AuditMiddleware（审计日志）
      → 路由匹配
        → 依赖注入（认证、权限、数据库会话）
        → Service 层
        → 返回 ApiResponse
```

---

## 2. 入口和配置层

### 2.1 main.py — FastAPI 应用工厂

```python
# backend/app/main.py

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.core.config import settings
from app.core.logging import setup_logging, get_logger
from app.core.exceptions import setup_exception_handlers
from app.core.middleware.tracing import TracingMiddleware
from app.core.middleware.metrics import MetricsMiddleware
from app.core.middleware.security import SecurityMiddleware
from app.core.middleware.idempotency import IdempotencyMiddleware
from app.core.middleware.rate_limit import RateLimitMiddleware
from app.core.middleware.audit import AuditMiddleware
from app.api import health_router
from app.api.v1 import api_router
from app.models.database import engine, async_engine, init_db, close_db

# 初始化日志系统
setup_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI 生命周期管理（替代已弃用的 on_event）。
    使用 async context manager 确保启动/关闭顺序正确。
    """
    # ===== 启动阶段 =====
    logger.info("app_starting", version=settings.APP_VERSION)
    await init_db()                    # 创建表 + 种子数据
    await settings.redis_client.ping() # 验证 Redis 连接
    logger.info("app_started")
    yield
    # ===== 关闭阶段 =====
    logger.info("app_stopping")
    await close_db()                   # 关闭数据库连接池
    await settings.redis_client.close()# 关闭 Redis 连接
    logger.info("app_stopped")


def create_app() -> FastAPI:
    """应用工厂函数：构造并配置 FastAPI 实例。"""
    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        docs_url="/docs" if settings.DEBUG else None,  # 生产环境关闭文档
        redoc_url="/redoc" if settings.DEBUG else None,
        lifespan=lifespan,  # 使用 lifespan 管理启动/关闭
    )

    # ---- 1. CORS 中间件（最外层）----
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ---- 2. 自定义中间件（按处理顺序添加）----
    app.add_middleware(TracingMiddleware)       # trace_id 注入
    app.add_middleware(MetricsMiddleware)        # Prometheus 指标
    app.add_middleware(SecurityMiddleware)       # 安全头 + 大小限制
    app.add_middleware(IdempotencyMiddleware)    # 幂等性
    app.add_middleware(RateLimitMiddleware)      # 限流
    app.add_middleware(AuditMiddleware)          # 审计日志

    # ---- 3. 全局异常处理器 ----
    setup_exception_handlers(app)

    # ---- 4. 注册路由 ----
    app.include_router(health_router, tags=["health"])
    app.include_router(api_router, prefix="/api/v1")

    return app


# 模块级实例（uvicorn 导入使用）
app = create_app()
```

**逐行解释：**

| 行/区域 | 说明 |
|---------|------|
| `lifespan` | 使用 `@asynccontextmanager` 替代已弃用的 `on_event("startup")` / `on_event("shutdown")`。`yield` 之前是启动逻辑，`yield` 之后是关闭逻辑。FastAPI 保证按 LIFO 顺序执行关闭。 |
| `create_app()` | 工厂函数模式，便于测试时创建不同配置的 app 实例。 |
| `docs_url` | 生产环境通过 `settings.DEBUG` 控制是否暴露 Swagger/ReDoc，防止信息泄露。 |
| 中间件顺序 | FastAPI 中间件是**洋葱模型**，先添加的先执行（请求进入时），后添加的后执行（响应返回时）。所以 `TracingMiddleware` 最先执行，`AuditMiddleware` 最后执行。 |
| `setup_exception_handlers` | 注册全局异常处理器，将 `AppException` 及其子类转换为统一的 `ApiResponse` 格式。 |
| 路由注册 | 健康检查直接挂载，业务路由挂载在 `/api/v1` 前缀下。 |

### 2.2 config.py — Pydantic Settings 配置

```python
# backend/app/core/config.py

from typing import List, Optional
from pydantic_settings import BaseSettings
from pydantic import Field, field_validator


class Settings(BaseSettings):
    """应用配置类，所有配置项通过环境变量/`.env` 文件注入。"""

    # ---- 应用 ----
    APP_NAME: str = "RAG-PY"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    SECRET_KEY: str = Field(..., min_length=32)  # ... 表示必填

    # ---- 数据库 ----
    DATABASE_URL: str = "sqlite+aiosqlite:///./data/app.db"
    SYNC_DATABASE_URL: str = "sqlite:///./data/app.db"
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 10

    # ---- Redis ----
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_CACHE_TTL: int = 300  # 5 分钟

    # ---- JWT ----
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    JWT_ALGORITHM: str = "HS256"

    # ---- CORS ----
    CORS_ORIGINS: List[str] = ["http://localhost:3000"]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v):
        """支持逗号分隔的环境变量字符串 → List[str] 转换。"""
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",")]
        return v

    # ---- LLM ----
    OPENAI_API_KEY: Optional[str] = None
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    LLM_MODEL: str = "gpt-3.5-turbo"

    # ---- Embedding ----
    EMBEDDING_MODEL: str = "sentence-transformers/all-MiniLM-L6-v2"
    EMBEDDING_DEVICE: str = "cpu"  # cpu / cuda

    # ---- 限流 ----
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    RATE_LIMIT_MAX_REQUESTS: int = 100

    # ---- 文件上传 ----
    MAX_UPLOAD_SIZE_MB: int = 50
    ALLOWED_UPLOAD_EXTENSIONS: List[str] = [
        ".pdf", ".txt", ".md", ".docx", ".html", ".csv", ".json"
    ]

    # ---- Celery ----
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"

    # ---- 向量存储 ----
    VECTOR_STORE_TYPE: str = "pgvector"  # pgvector / faiss / memory
    FAISS_INDEX_PATH: str = "./data/faiss"

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = True  # 环境变量名区分大小写


settings = Settings()  # 全局单例
```

**逐行解释：**

| 行/区域 | 说明 |
|---------|------|
| `BaseSettings` | `pydantic_settings` 的基类，自动从环境变量、`.env` 文件读取配置，优先级：环境变量 > `.env` 文件 > 默认值。 |
| `Field(..., min_length=32)` | `...` 是 pydantic 中表示"必填"的标记，服务启动时如果缺少会立即报错，实现 fail-fast。 |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | SQLAlchemy 连接池参数：池大小 20，额外可溢出 10，最大并发连接 30。 |
| `@field_validator("CORS_ORIGINS", mode="before")` | 在 pydantic 验证之前先执行，将 `"http://a.com,http://b.com"` 字符串转为 `["http://a.com", "http://b.com"]` 列表。 |
| `case_sensitive = True` | 环境变量名区分大小写，如 `DATABASE_URL` 不会匹配 `database_url`。 |
| `settings = Settings()` | 模块级实例化，全局单例，所有模块通过 `from app.core.config import settings` 获取配置。 |

### 2.3 start.py — 本地开发启动

```python
# backend/start.py

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,          # 热重载
        reload_dirs=["app"],  # 仅监控 app 目录
        log_level="info",
    )
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `reload=True` | 开发模式下代码变更自动重启。 |
| `reload_dirs=["app"]` | 限制监控范围，避免 `.venv`、`__pycache__` 等触发重载。 |

### 2.4 pyproject.toml — 项目配置

```toml
[project]
name = "rag-py"
version = "1.0.0"
requires-python = ">=3.11"

[tool.ruff]
line-length = 100
target-version = "py311"

[tool.ruff.lint]
select = ["E", "F", "I", "N", "W", "UP", "B", "C4", "SIM"]

[tool.ruff.format]
quote-style = "double"
indent-style = "space"

[tool.mypy]
python_version = "3.11"
strict = true
ignore_missing_imports = true

[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"

[tool.coverage.run]
source = ["app"]
omit = ["*/tests/*", "*/migrations/*"]
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `ruff.lint select` | 启用 Ruff 规则集：E/F（pyflakes）、I（isort）、W（pycodestyle warning）、UP（pyupgrade）、B（flake8-bugbear）、C4（flake8-comprehension）、SIM（flake8-simplify）。 |
| `mypy strict = true` | 最严格的类型检查模式。 |
| `pytest asyncio_mode = "auto"` | 自动检测 async 测试函数，无需手动装饰 `@pytest.mark.asyncio`。 |

### 2.5 docker-compose.yml — 6 服务编排

```yaml
services:
  postgres:
    image: pgvector/pgvector:pg16
    environment:
      POSTGRES_DB: ragpy
      POSTGRES_USER: ragpy
      POSTGRES_PASSWORD: ragpy123
    ports:
      - "5432:5432"
    volumes:
      - pgdata:/var/lib/postgresql/data

  redis:
    image: redis:7-alpine
    ports:
      - "6379:6379"

  backend:
    build:
      context: .
      dockerfile: docker/Dockerfile
    depends_on:
      - postgres
      - redis
    environment:
      DATABASE_URL: postgresql+asyncpg://ragpy:ragpy123@postgres:5432/ragpy
      REDIS_URL: redis://redis:6379/0
    ports:
      - "8000:8000"

  celery_worker:
    build:
      context: .
      dockerfile: docker/Dockerfile
    command: celery -A app.core.celery_app worker --loglevel=info
    depends_on:
      - redis
      - postgres

  celery_beat:
    build:
      context: .
      dockerfile: docker/Dockerfile
    command: celery -A app.core.celery_app beat --loglevel=info
    depends_on:
      - redis
      - postgres

  nginx:
    image: nginx:alpine
    ports:
      - "80:80"
    volumes:
      - ./docker/nginx.conf:/etc/nginx/nginx.conf:ro
    depends_on:
      - backend

volumes:
  pgdata:
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `pgvector/pgvector:pg16` | 官方 pgvector 镜像，内置 pgvector 扩展，无需手动 `CREATE EXTENSION`。 |
| `depends_on` | 仅控制启动顺序，不保证服务就绪。生产环境应使用 `healthcheck` + `condition: service_healthy`。 |
| `celery_worker` / `celery_beat` | worker 执行异步任务，beat 执行定时任务（如审计日志清理）。 |
| 6 个服务 | PostgreSQL + Redis + Backend + Celery Worker + Celery Beat + Nginx。 |

### 2.6 Dockerfile — 多阶段构建

```dockerfile
# docker/Dockerfile

# ===== Stage 1: 构建依赖 =====
FROM python:3.11-slim AS builder
WORKDIR /app
COPY pyproject.toml .
RUN pip install --no-cache-dir -e .

# ===== Stage 2: 运行时 =====
FROM python:3.11-slim
WORKDIR /app
COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY backend/ ./backend/
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| Stage 1 (builder) | 安装所有依赖到 site-packages。 |
| Stage 2 (runtime) | 仅复制已安装的 site-packages 和源代码，不包含构建工具链。最终镜像更小，攻击面更少。 |
| `COPY --from=builder` | 从 builder 阶段复制文件，关键优化手段。 |

---

## 3. Core 层

### 3.1 database.py — 双引擎 + 种子数据

```python
# backend/app/models/database.py

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# ===== 异步引擎（FastAPI 请求处理使用）=====
async_engine = create_async_engine(
    settings.DATABASE_URL,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    echo=settings.DEBUG,
)
AsyncSessionLocal = async_sessionmaker(
    async_engine, class_=AsyncSession, expire_on_commit=False
)

# ===== 同步引擎（Celery 任务、Alembic 迁移、种子数据使用）=====
sync_engine = create_engine(
    settings.SYNC_DATABASE_URL,
    pool_size=5,
    max_overflow=5,
    echo=settings.DEBUG,
)
SyncSessionLocal = sessionmaker(sync_engine, expire_on_commit=False)


class Base(DeclarativeBase):
    """所有 ORM 实体的基类。"""
    pass


async def init_db():
    """创建所有表 + 插入种子数据。"""
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # 种子数据（RBAC 角色/权限）
    await _seed_data()
    logger.info("database_initialized")


async def close_db():
    """关闭数据库连接池。"""
    await async_engine.dispose()
    sync_engine.dispose()
    logger.info("database_closed")


async def _seed_data():
    """插入 RBAC 默认角色和权限。"""
    from app.models.entities.auth import Role, Permission
    # ... 种子数据插入逻辑 ...
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| 双引擎设计 | 异步引擎（`asyncpg`/`aiosqlite`）用于 FastAPI 请求处理，同步引擎（`psycopg2`/`sqlite`）用于 Celery 任务（Celery 天然是同步的）和种子数据。 |
| `async_sessionmaker` | SQLAlchemy 2.0 新 API，替代旧的 `sessionmaker`。`expire_on_commit=False` 防止 commit 后对象属性过期导致异步上下文中的懒加载错误。 |
| `conn.run_sync(Base.metadata.create_all)` | 在异步连接中执行同步的 `create_all`，因为 DDL 操作本质上是同步的。 |
| `_seed_data()` | 在 `init_db` 中调用，确保每次启动都有基础的 RBAC 数据。使用 `INSERT ... ON CONFLICT DO NOTHING` 避免重复插入。 |

### 3.2 security.py — JWT 双 Token + Argon2id

```python
# backend/app/core/security.py

from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple
import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from app.core.config import settings
from app.core.redis import get_redis

ph = PasswordHasher()  # Argon2id 密码哈希器（全局单例）


# ==================== 密码哈希 ====================

def hash_password(password: str) -> str:
    """
    使用 Argon2id 哈希密码。
    Argon2id 是 2015 年 Password Hashing Competition 的获胜者，
    抵抗 GPU/ASIC 暴力破解，比 bcrypt 更安全。
    """
    return ph.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """验证密码。"""
    try:
        return ph.verify(hashed_password, plain_password)
    except (VerificationError, InvalidHashError):
        return False


# ==================== JWT 双 Token 机制 ====================

def create_access_token(user_id: str, roles: list[str]) -> str:
    """
    创建 Access Token（短期，15 分钟）。
    包含用户标识和角色列表，用于快速鉴权。
    """
    payload = {
        "sub": user_id,
        "roles": roles,
        "type": "access",
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc)
        + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def create_refresh_token(user_id: str) -> Tuple[str, datetime]:
    """
    创建 Refresh Token（长期，7 天）。
    返回 (token, expires_at)，expires_at 存入数据库用于清理。
    """
    jti = _generate_jti()  # 唯一 Token ID
    expires_at = datetime.now(timezone.utc) + timedelta(
        days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS
    )
    payload = {
        "sub": user_id,
        "jti": jti,
        "type": "refresh",
        "iat": datetime.now(timezone.utc),
        "exp": expires_at,
    }
    token = jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return token, expires_at


def decode_token(token: str) -> dict:
    """解码 JWT Token，验证签名和过期时间。"""
    return jwt.decode(
        token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
    )


# ==================== Token 黑名单（Redis）====================

async def blacklist_token(token: str, ttl: int):
    """
    将 Token 加入 Redis 黑名单。
    用于登出、Token 轮换时撤销旧 Token。
    TTL 设为 Token 剩余有效期，过期自动清理。
    """
    redis = await get_redis()
    await redis.setex(f"blacklist:{token}", ttl, "1")


async def is_token_blacklisted(token: str) -> bool:
    """检查 Token 是否在黑名单中。"""
    redis = await get_redis()
    return await redis.exists(f"blacklist:{token}") > 0


# ==================== Token 轮换 ====================

async def rotate_refresh_token(
    old_token: str, user_id: str
) -> Tuple[str, datetime]:
    """
    Refresh Token 轮换机制：
    1. 将旧 Token 加入黑名单
    2. 生成新 Token 对
    防止 Refresh Token 被盗后的重放攻击。
    """
    # 解码旧 Token 获取剩余 TTL
    try:
        payload = decode_token(old_token)
        remaining_ttl = payload["exp"] - int(datetime.now(timezone.utc).timestamp())
        if remaining_ttl > 0:
            await blacklist_token(old_token, remaining_ttl)
    except jwt.ExpiredSignatureError:
        pass  # 已过期无需黑名单

    return create_refresh_token(user_id)
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `PasswordHasher()` | argon2-cffi 库的默认配置，使用 Argon2id 变体，自动生成随机盐值。 |
| Access Token 15 分钟 | 短期有效，即使泄露影响范围也有限。包含 `roles` 字段避免每次请求查数据库。 |
| Refresh Token 7 天 + jti | `jti`（JWT ID）是唯一标识符，用于 Token 轮换时精确撤销特定 Token。 |
| `blacklist_token` 使用 `setex` | Redis `SETEX` 命令同时设置值和过期时间，利用 Redis 的 TTL 自动清理过期黑名单。 |
| Token 轮换 | 每次刷新时旧 Token 立即失效，即使攻击者截获了旧 Refresh Token 也无法使用。 |
| `rotate_refresh_token` | 先尝试解码旧 Token 获取剩余 TTL，黑名单 TTL = 剩余有效期，已过期的 Token 不需要黑名单。 |

### 3.3 redis.py — 全局单例 Redis 客户端

```python
# backend/app/core/redis.py

import redis.asyncio as aioredis
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# 全局 Redis 客户端实例（懒初始化）
_redis_client: aioredis.Redis | None = None


async def get_redis() -> aioredis.Redis:
    """
    获取 Redis 客户端（懒初始化单例）。
    首次调用时创建连接，后续复用同一实例。
    """
    global _redis_client
    if _redis_client is None:
        _redis_client = aioredis.from_url(
            settings.REDIS_URL,
            encoding="utf-8",
            decode_responses=True,  # 自动解码为 str
            max_connections=50,
        )
        await _redis_client.ping()
        logger.info("redis_connected")
    return _redis_client


async def close_redis():
    """关闭 Redis 连接。"""
    global _redis_client
    if _redis_client:
        await _redis_client.close()
        _redis_client = None
        logger.info("redis_closed")
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `redis.asyncio` | 使用 `redis-py` 的异步 API（`redis.asyncio`），与 FastAPI 的 async/await 兼容。 |
| 懒初始化 | 不在模块导入时连接，避免在导入阶段（如测试、Celery worker）触发不必要的连接。 |
| `decode_responses=True` | 自动将 Redis 返回的 `bytes` 解码为 `str`，简化代码。 |
| `max_connections=50` | 连接池上限，与数据库连接池类似。 |

### 3.4 cache.py — 多级缓存（L1 LRU + L2 Redis）

```python
# backend/app/core/cache.py

import asyncio
import hashlib
import json
from typing import Any, Optional, Callable, Awaitable
from cachetools import LRUCache
from app.core.redis import get_redis
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# ===== L1 本地 LRU 缓存（进程内，极快）=====
_l1_cache = LRUCache(maxsize=1000)  # 最多缓存 1000 个 key


class CacheService:
    """
    Cache-Aside 模式的多级缓存服务。
    L1: 本地 LRU（毫秒级）
    L2: Redis（毫秒~十毫秒级）
    策略：读时 L1 → L2 → DB，写时双写失效。
    """

    @staticmethod
    def _build_key(prefix: str, *args) -> str:
        """构建缓存键：prefix:md5(args)。"""
        raw = json.dumps(args, sort_keys=True, default=str)
        return f"{prefix}:{hashlib.md5(raw.encode()).hexdigest()}"

    @staticmethod
    async def get(key: str) -> Optional[Any]:
        """L1 → L2 逐级读取。"""
        # L1 命中
        if key in _l1_cache:
            logger.debug("cache_l1_hit", key=key)
            return _l1_cache[key]

        # L2 命中
        redis = await get_redis()
        value = await redis.get(key)
        if value is not None:
            logger.debug("cache_l2_hit", key=key)
            _l1_cache[key] = json.loads(value)  # 回填 L1
            return _l1_cache[key]

        logger.debug("cache_miss", key=key)
        return None

    @staticmethod
    async def set(key: str, value: Any, ttl: int = None):
        """双写 L1 + L2。"""
        ttl = ttl or settings.REDIS_CACHE_TTL
        _l1_cache[key] = value
        redis = await get_redis()
        await redis.setex(key, ttl, json.dumps(value, default=str))

    @staticmethod
    async def delete(key: str):
        """双删 L1 + L2。"""
        _l1_cache.pop(key, None)
        redis = await get_redis()
        await redis.delete(key)

    @staticmethod
    async def get_or_set(
        key: str,
        factory: Callable[[], Awaitable[Any]],
        ttl: int = None,
    ) -> Any:
        """
        Cache-Aside 读取模式：
        1. 先查 L1/L2
        2. 未命中则调用 factory 获取数据
        3. 写入缓存后返回
        """
        cached = await CacheService.get(key)
        if cached is not None:
            return cached
        value = await factory()
        if value is not None:
            await CacheService.set(key, value, ttl)
        return value

    # ===== 缓存击穿防护（互斥锁）=====
    _locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    async def get_or_set_with_lock(
        key: str,
        factory: Callable[[], Awaitable[Any]],
        ttl: int = None,
    ) -> Any:
        """
        带互斥锁的 Cache-Aside，防止缓存击穿。
        当缓存失效时，多个并发请求只有一个执行 factory，
        其余等待并复用结果。
        """
        cached = await CacheService.get(key)
        if cached is not None:
            return cached

        # 获取或创建该 key 的互斥锁
        if key not in CacheService._locks:
            CacheService._locks[key] = asyncio.Lock()

        async with CacheService._locks[key]:
            # 双重检查：获取锁后再次检查缓存（可能已被前一个请求填充）
            cached = await CacheService.get(key)
            if cached is not None:
                return cached

            value = await factory()
            if value is not None:
                await CacheService.set(key, value, ttl)
            return value
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `LRUCache(maxsize=1000)` | `cachetools` 库的 LRU 实现，线程安全，自动淘汰最久未使用的条目。 |
| `_build_key` | 使用 `md5(json.dumps(args))` 生成确定性缓存键，`sort_keys=True` 确保参数顺序不影响键值。 |
| L1 → L2 逐级读 | 先从进程内存读（亚毫秒），未命中才从 Redis 读（网络 IO），Redis 命中后回填 L1。 |
| `get_or_set` | 标准 Cache-Aside 模式，避免缓存代码渗透到业务逻辑中。 |
| `get_or_set_with_lock` | **缓存击穿防护**的关键实现。使用 `asyncio.Lock` 作为互斥锁，双重检查锁（DCL）确保只有第一个请求执行 `factory`，其余等待。 |
| `_locks: dict[str, asyncio.Lock]` | 按 key 粒度加锁，不同 key 的请求不会互相阻塞。 |

### 3.5 celery_app.py — Celery 配置

```python
# backend/app/core/celery_app.py

from celery import Celery
from app.core.config import settings

celery_app = Celery(
    "rag_py",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=["app.tasks.document_tasks", "app.tasks.audit_tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Asia/Shanghai",
    enable_utc=True,
    task_acks_late=True,          # 任务执行完成后才确认（防止任务丢失）
    worker_prefetch_multiplier=1, # 每次只取一个任务（适合长任务）
    task_track_started=True,      # 记录任务开始状态
    task_soft_time_limit=600,     # 软超时 10 分钟
    task_time_limit=900,          # 硬超时 15 分钟
)

# 定时任务调度
celery_app.conf.beat_schedule = {
    "cleanup-expired-tokens": {
        "task": "app.tasks.audit_tasks.cleanup_expired_tokens",
        "schedule": 3600.0,  # 每小时执行
    },
    "cleanup-old-audit-logs": {
        "task": "app.tasks.audit_tasks.cleanup_old_audit_logs",
        "schedule": 86400.0,  # 每天执行
    },
}
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `task_acks_late=True` | 任务在 worker 执行完成后才向 broker 发送 ACK。如果 worker 在执行中崩溃，任务会被重新投递到其他 worker，防止任务丢失。 |
| `worker_prefetch_multiplier=1` | 每个 worker 一次只预取一个任务，适合长任务（如文档处理），避免任务堆积在单个 worker 上。 |
| `task_soft_time_limit` vs `task_time_limit` | 软超时（600s）抛出 `SoftTimeLimitExceeded` 异常，任务可以捕获并做清理；硬超时（900s）直接 kill 进程。 |
| `beat_schedule` | Celery Beat 的定时任务配置，`cleanup_expired_tokens` 每小时清理过期 Token，`cleanup_old_audit_logs` 每天清理旧审计日志。 |

### 3.6 exceptions.py — 异常体系 + 全局处理器

```python
# backend/app/core/exceptions.py

from typing import Any, Optional
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from app.core.logging import get_logger

logger = get_logger(__name__)


class AppException(Exception):
    """
    应用级异常基类。
    所有业务异常继承此类，由全局处理器统一捕获。
    """
    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_code: str = "UNKNOWN_ERROR",
        details: Any = None,
    ):
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.details = details
        super().__init__(message)


# ===== 具体异常子类 =====

class NotFoundException(AppException):
    """资源不存在（404）。"""
    def __init__(self, message: str = "Resource not found", details: Any = None):
        super().__init__(message, 404, "NOT_FOUND", details)


class UnauthorizedException(AppException):
    """未认证（401）。"""
    def __init__(self, message: str = "Unauthorized", details: Any = None):
        super().__init__(message, 401, "UNAUTHORIZED", details)


class ForbiddenException(AppException):
    """无权限（403）。"""
    def __init__(self, message: str = "Forbidden", details: Any = None):
        super().__init__(message, 403, "FORBIDDEN", details)


class ValidationException(AppException):
    """参数校验失败（422）。"""
    def __init__(self, message: str = "Validation error", details: Any = None):
        super().__init__(message, 422, "VALIDATION_ERROR", details)


class ConflictException(AppException):
    """资源冲突（409）。"""
    def __init__(self, message: str = "Conflict", details: Any = None):
        super().__init__(message, 409, "CONFLICT", details)


class RateLimitException(AppException):
    """限流（429）。"""
    def __init__(self, message: str = "Too many requests", details: Any = None):
        super().__init__(message, 429, "RATE_LIMITED", details)


class ServiceUnavailableException(AppException):
    """服务不可用（503）。"""
    def __init__(self, message: str = "Service unavailable", details: Any = None):
        super().__init__(message, 503, "SERVICE_UNAVAILABLE", details)


# ===== 全局异常处理器 =====

def setup_exception_handlers(app: FastAPI):
    """注册全局异常处理器。"""

    @app.exception_handler(AppException)
    async def app_exception_handler(request: Request, exc: AppException):
        """处理所有 AppException 子类。"""
        logger.warning(
            "app_exception",
            error_code=exc.error_code,
            message=exc.message,
            path=request.url.path,
            method=request.method,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "success": False,
                "error_code": exc.error_code,
                "message": exc.message,
                "details": exc.details,
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        """兜底处理器：捕获所有未处理的异常。"""
        logger.error(
            "unhandled_exception",
            error=str(exc),
            type=type(exc).__name__,
            path=request.url.path,
            method=request.method,
            exc_info=True,
        )
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error_code": "INTERNAL_ERROR",
                "message": "An internal error occurred",
                "details": str(exc) if settings.DEBUG else None,
            },
        )
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `AppException` 基类 | 统一 `status_code`、`error_code`、`message`、`details` 四个字段，前端可以根据 `error_code` 做国际化或特定处理。 |
| 具体子类 | 每个 HTTP 状态码对应一个异常类，业务代码中 `raise NotFoundException("KB not found")` 比手动构造 `JSONResponse` 更简洁。 |
| `app_exception_handler` | 捕获所有 `AppException` 子类，统一转换 JSON 响应格式。 |
| `unhandled_exception_handler` | 兜底处理器，捕获 `Exception`（非 `AppException`），生产环境隐藏 `details`，仅在 `DEBUG=True` 时暴露。 |
| `exc_info=True` | structlog 的 `exc_info=True` 会记录完整的 traceback，方便排查。 |

### 3.7 logging.py — structlog 结构化日志

```python
# backend/app/core/logging.py

import structlog
from structlog.types import Processor
import logging
from app.core.config import settings

def setup_logging():
    """配置 structlog 结构化日志。"""
    timestamper = structlog.processors.TimeStamper(fmt="iso")

    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,  # 合并 contextvars 中的上下文
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        timestamper,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
    ]

    if settings.DEBUG:
        # 开发环境：彩色控制台输出
        structlog.configure(
            processors=shared_processors
            + [structlog.dev.ConsoleRenderer(colors=True)],
            wrapper_class=structlog.stdlib.BoundLogger,
            context_class=dict,
            logger_factory=structlog.PrintLoggerFactory(),
            cache_logger_on_first_use=True,
        )
    else:
        # 生产环境：JSON 输出（方便 ELK/Loki 采集）
        structlog.configure(
            processors=shared_processors
            + [structlog.processors.JSONRenderer()],
            wrapper_class=structlog.stdlib.BoundLogger,
            context_class=dict,
            logger_factory=structlog.stdlib.LoggerFactory(),
            cache_logger_on_first_use=True,
        )

    # 设置第三方库的日志级别
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


def get_logger(name: str = __name__) -> structlog.stdlib.BoundLogger:
    """获取结构化日志实例。"""
    return structlog.get_logger(name)
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `structlog.contextvars.merge_contextvars` | 将 `structlog.contextvars.bind_contextvars(trace_id="xxx")` 绑定的变量自动合并到每条日志中，实现全链路 trace_id 追踪。 |
| `JSONRenderer` vs `ConsoleRenderer` | 生产环境输出 JSON 格式，方便 ELK/Loki 结构化搜索；开发环境彩色输出，方便肉眼阅读。 |
| `cache_logger_on_first_use=True` | 缓存 logger 实例，避免重复创建，提升性能。 |
| 第三方库日志降噪 | 将 `uvicorn.access` 和 `sqlalchemy.engine` 设为 WARNING 级别，避免请求日志和 SQL 日志淹没业务日志。 |

### 3.8 metrics.py — Prometheus 指标

```python
# backend/app/core/metrics.py

from prometheus_client import Counter, Histogram, Gauge, Info, generate_latest
from typing import Optional

# ===== HTTP 指标 =====
http_requests_total = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "endpoint", "status"],
)
http_request_duration_seconds = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "endpoint"],
    buckets=[0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10],
)

# ===== RAG 业务指标 =====
rag_queries_total = Counter(
    "rag_queries_total",
    "Total RAG queries",
    ["kb_id", "status"],
)
rag_query_duration_seconds = Histogram(
    "rag_query_duration_seconds",
    "RAG query duration",
    ["kb_id"],
    buckets=[0.1, 0.5, 1, 2, 5, 10, 30],
)
rag_chunks_retrieved = Histogram(
    "rag_chunks_retrieved",
    "Number of chunks retrieved per query",
    buckets=[1, 3, 5, 10, 20, 50],
)
rag_hallucination_denied = Counter(
    "rag_hallucination_denied",
    "Total hallucination denials",
    ["level"],  # L1/L2/L3
)

# ===== 系统指标 =====
db_connections_active = Gauge(
    "db_connections_active",
    "Active database connections",
)
cache_hit_ratio = Gauge(
    "cache_hit_ratio",
    "Cache hit ratio (L1+L2)",
)
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `Counter` | 只增不减的计数器，适合统计请求总数、错误数等。 |
| `Histogram` | 分桶统计分布，适合统计延迟（P50/P95/P99）、chunk 数量等。 |
| `Gauge` | 可增可减的瞬时值，适合统计连接数、缓存命中率等。 |
| `buckets` | 手动指定分桶边界，比默认值更适合业务场景。 |
| `rag_hallucination_denied` | 按幻觉抑制层级（L1/L2/L3）分别计数，用于监控幻觉抑制策略的有效性。 |

---

## 4. Middleware 层

### 4.1 tracing.py — 请求追踪中间件

```python
# backend/app/core/middleware/tracing.py

import uuid
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
import structlog

class TracingMiddleware(BaseHTTPMiddleware):
    """
    请求追踪中间件。
    为每个请求生成唯一 trace_id，注入到 structlog 上下文和响应头中。
    在所有中间件中排最前面，确保 trace_id 覆盖整个请求生命周期。
    """

    async def dispatch(self, request: Request, call_next):
        trace_id = request.headers.get("X-Trace-ID", str(uuid.uuid4()))
        structlog.contextvars.bind_contextvars(trace_id=trace_id)
        response: Response = await call_next(request)
        response.headers["X-Trace-ID"] = trace_id
        structlog.contextvars.unbind_contextvars("trace_id")
        return response
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `BaseHTTPMiddleware` | Starlette 的中间件基类，`dispatch` 方法接收 `call_next` 调用链。 |
| `X-Trace-ID` 请求头 | 优先使用客户端传入的 trace_id（分布式追踪场景），没有则生成新的 UUID4。 |
| `bind_contextvars` / `unbind_contextvars` | 将 trace_id 注入 structlog 上下文，后续所有日志自动携带；请求结束后清理，避免上下文泄漏到下一个请求。 |

### 4.2 metrics.py（中间件）— HTTP 指标采集

与 [3.8 metrics.py](#38-metricspy--prometheus-指标) 中的指标定义配合使用，在请求前后记录计数和耗时。

```python
# backend/app/core/middleware/metrics.py

import time
from starlette.middleware.base import BaseHTTPMiddleware
from app.core.metrics import http_requests_total, http_request_duration_seconds

class MetricsMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        start = time.time()
        response = await call_next(request)
        duration = time.time() - start
        endpoint = request.url.path
        http_requests_total.labels(
            method=request.method,
            endpoint=endpoint,
            status=response.status_code,
        ).inc()
        http_request_duration_seconds.labels(
            method=request.method,
            endpoint=endpoint,
        ).observe(duration)
        return response
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `time.time()` | 记录请求开始时间，用于计算耗时。 |
| `.labels(...).inc()` | Prometheus client 的标签化计数，`inc()` 自增 1。 |
| `.observe(duration)` | Histogram 的 `observe` 方法，记录一次观测值。 |

### 4.3 security.py — 安全响应头

```python
# backend/app/core/middleware/security.py

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from app.core.config import settings

class SecurityMiddleware(BaseHTTPMiddleware):
    """安全响应头 + 请求体大小限制。"""

    async def dispatch(self, request: Request, call_next):
        # 请求体大小限制
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024:
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=413,
                content={"success": False, "message": "Request body too large"},
            )

        response = await call_next(request)

        # 安全响应头
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| 请求体大小限制 | 在中间件层检查 `Content-Length` 头，超过 `MAX_UPLOAD_SIZE_MB` 直接返回 413，避免大文件消耗内存。 |
| `X-Content-Type-Options: nosniff` | 禁止浏览器 MIME 类型嗅探，防止 MIME 混淆攻击。 |
| `X-Frame-Options: DENY` | 禁止页面被嵌入 iframe，防止点击劫持。 |
| `Strict-Transport-Security` | HSTS 头，强制浏览器使用 HTTPS，有效期一年。 |

### 4.4 rate_limit.py — 滑动窗口限流（Lua 脚本）

```python
# backend/app/core/middleware/rate_limit.py

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from app.core.config import settings
from app.core.redis import get_redis
from app.core.logging import get_logger

logger = get_logger(__name__)

# ===== 滑动窗口限流 Lua 脚本 =====
SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local window = tonumber(ARGV[1])  -- 窗口大小（秒）
local limit = tonumber(ARGV[2])   -- 限制次数
local now = tonumber(ARGV[3])     -- 当前时间戳

-- 1. 移除窗口外的旧记录
redis.call("ZREMRANGEBYSCORE", key, 0, now - window)

-- 2. 统计当前窗口内的请求数
local count = redis.call("ZCARD", key)

-- 3. 判断是否超限
if count >= limit then
    return 0  -- 限流
end

-- 4. 记录当前请求
redis.call("ZADD", key, now, now .. "-" .. count)
redis.call("EXPIRE", key, window + 1)  -- TTL 略大于窗口
return 1  -- 放行
"""


class RateLimitMiddleware(BaseHTTPMiddleware):
    """滑动窗口限流中间件。"""

    async def dispatch(self, request, call_next):
        if not settings.RATE_LIMIT_ENABLED:
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        key = f"rate_limit:{client_ip}"

        redis = await get_redis()
        now = int(__import__("time").time())
        allowed = await redis.eval(
            SLIDING_WINDOW_LUA,
            1,
            key,
            settings.RATE_LIMIT_WINDOW_SECONDS,
            settings.RATE_LIMIT_MAX_REQUESTS,
            now,
        )

        if not allowed:
            logger.warning("rate_limited", ip=client_ip)
            return JSONResponse(
                status_code=429,
                content={"success": False, "message": "Too many requests"},
            )

        return await call_next(request)
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| Lua 脚本 | 在 Redis 服务端原子执行，避免多次网络往返和竞态条件。 |
| `ZREMRANGEBYSCORE` | 使用 Redis Sorted Set 实现滑动窗口，`score` 为时间戳，移除窗口外的旧记录。 |
| `ZCARD` | 获取 Sorted Set 中的元素数量，即当前窗口内的请求数。 |
| `ZADD` + `EXPIRE` | 记录当前请求，并设置 Key 的 TTL，防止死 Key 积累。 |
| `client_ip` | 以客户端 IP 作为限流键，生产环境应考虑 Nginx 代理后的 `X-Forwarded-For`。 |

### 4.5 idempotency.py — 幂等性中间件

```python
# backend/app/core/middleware/idempotency.py

import hashlib
import json
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from app.core.redis import get_redis
from app.core.logging import get_logger

logger = get_logger(__name__)

IDEMPOTENCY_HEADER = "Idempotency-Key"
IDEMPOTENCY_TTL = 86400  # 24 小时


class IdempotencyMiddleware(BaseHTTPMiddleware):
    """
    幂等性中间件。
    基于 Idempotency-Key 请求头，相同 key 的请求只执行一次，
    后续请求返回缓存的响应。
    """

    async def dispatch(self, request, call_next):
        idempotency_key = request.headers.get(IDEMPOTENCY_HEADER)
        if not idempotency_key:
            return await call_next(request)

        redis = await get_redis()
        cache_key = f"idempotency:{idempotency_key}"

        # 1. 检查是否已有缓存响应
        cached = await redis.get(cache_key)
        if cached:
            logger.info("idempotency_hit", key=idempotency_key)
            return self._reconstruct_response(json.loads(cached))

        # 2. 执行请求
        response = await call_next(request)

        # 3. 缓存响应（仅成功请求）
        if 200 <= response.status_code < 300:
            response_body = b""
            async for chunk in response.body_iterator:
                response_body += chunk
            await redis.setex(
                cache_key,
                IDEMPOTENCY_TTL,
                json.dumps({
                    "status_code": response.status_code,
                    "headers": dict(response.headers),
                    "body": response_body.decode("utf-8"),
                }),
            )
            return JSONResponse(
                content=json.loads(response_body),
                status_code=response.status_code,
                headers=dict(response.headers),
            )

        return response
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `Idempotency-Key` | 客户端生成唯一 key，用于支付、下单等幂等场景，网络重试不会重复执行。 |
| 缓存命中 | 直接返回上次的响应，不执行实际业务逻辑。 |
| 仅缓存成功响应 | 失败的请求不缓存，允许客户端重试。 |
| `response.body_iterator` | StreamingResponse 的 body 是异步迭代器，需要遍历读取。 |

### 4.6 audit.py — 审计日志中间件

```python
# backend/app/core/middleware/audit.py

from starlette.middleware.base import BaseHTTPMiddleware
from app.tasks.audit_tasks import log_audit_async

class AuditMiddleware(BaseHTTPMiddleware):
    """
    审计日志中间件。
    记录每个请求的操作审计信息，异步写入数据库。
    """

    async def dispatch(self, request, call_next):
        response = await call_next(request)

        # 异步写入审计日志（Celery 任务，不阻塞响应）
        log_audit_async.delay(
            user_id=getattr(request.state, "user_id", None),
            action=f"{request.method} {request.url.path}",
            resource=request.url.path,
            ip_address=request.client.host if request.client else None,
            status_code=response.status_code,
        )

        return response
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `log_audit_async.delay(...)` | 使用 Celery 的 `.delay()` 异步投递任务，不阻塞主请求响应。 |
| `request.state.user_id` | 从请求状态中获取用户 ID（由认证中间件或依赖注入设置）。 |
| 审计日志最后执行 | 在所有中间件中排最后，确保能记录到完整的请求处理结果。 |

---

## 5. Models/Entities 层

### 5.1 实体总览

所有 ORM 实体都继承自 `Base`（`DeclarativeBase`），使用 SQLAlchemy 2.0 的声明式映射风格。

| 实体 | 表名 | 关键字段 |
|------|------|---------|
| `User` | `users` | id, email, hashed_password, is_active, tenant_id |
| `Tenant` | `tenants` | id, name, plan (free/pro/enterprise) |
| `Role` | `roles` | id, name, description |
| `Permission` | `permissions` | id, name, resource, action |
| `RefreshToken` | `refresh_tokens` | id, user_id, token_jti, expires_at |
| `AuditLog` | `audit_logs` | id, user_id, action, resource, ip_address, created_at |
| `KnowledgeBase` | `knowledge_bases` | id, name, user_id, tenant_id, embedding_model |
| `Document` | `documents` | id, filename, kb_id, status (pending/processing/completed/failed) |
| `DocumentChunk` | `document_chunks` | id, document_id, chunk_index, content, embedding (pgvector) |
| `Conversation` | `conversations` | id, user_id, kb_id, title |
| `ChatMessageRecord` | `chat_message_records` | id, conversation_id, role (user/assistant), content, sources |

**重复模式：** 所有实体都遵循相同的 SQLAlchemy 2.0 `Mapped` + `mapped_column` 声明式风格，包含 `id`（UUID 主键）、`created_at`、`updated_at` 三个通用字段。以下仅展示关键差异。

### 5.2 User 实体

```python
# backend/app/models/entities/user.py

import uuid
from datetime import datetime
from sqlalchemy import String, Boolean, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.database import Base

class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_superuser: Mapped[bool] = mapped_column(Boolean, default=False)
    tenant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("tenants.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    # 关系
    tenant: Mapped["Tenant"] = relationship("Tenant", back_populates="users")
    roles: Mapped[list["Role"]] = relationship(
        "Role", secondary="user_roles", back_populates="users"
    )
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `Mapped[str]` | SQLAlchemy 2.0 的类型注解语法，`Mapped` 泛型指定 Python 类型，`mapped_column` 指定数据库列属性。 |
| `default=lambda: str(uuid.uuid4())` | 使用 lambda 确保每次生成新 UUID，若直接传 `str(uuid.uuid4())` 会在类定义时只执行一次。 |
| `secondary="user_roles"` | 多对多关系，通过中间表 `user_roles` 关联。 |
| `onupdate=datetime.utcnow` | 每次更新自动设置 `updated_at` 为当前时间。 |

### 5.3 Auth 实体（RBAC）

```python
# backend/app/models/entities/auth.py

from sqlalchemy import Table, Column, String, ForeignKey

# 多对多关联表
user_roles = Table(
    "user_roles",
    Base.metadata,
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("role_id", String(36), ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
)

role_permissions = Table(
    "role_permissions",
    Base.metadata,
    Column("role_id", String(36), ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
    Column("permission_id", String(36), ForeignKey("permissions.id", ondelete="CASCADE"), primary_key=True),
)


class Role(Base):
    __tablename__ = "roles"
    id: Mapped[str] = mapped_column(...)  # 省略重复字段
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String(500))

    users: Mapped[list["User"]] = relationship("User", secondary="user_roles", back_populates="roles")
    permissions: Mapped[list["Permission"]] = relationship(
        "Permission", secondary="role_permissions", back_populates="roles"
    )


class Permission(Base):
    __tablename__ = "permissions"
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    resource: Mapped[str] = mapped_column(String(100), nullable=False)  # 资源（kb, document, user）
    action: Mapped[str] = mapped_column(String(50), nullable=False)     # 操作（create, read, update, delete）

    roles: Mapped[list["Role"]] = relationship("Role", secondary="role_permissions", back_populates="permissions")


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    token_jti: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(255), nullable=False)
    resource: Mapped[str] = mapped_column(String(255), nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    status_code: Mapped[int] = mapped_column(nullable=True)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `user_roles` / `role_permissions` | 使用 `Table` 对象定义关联表，而非 ORM 实体，这是 SQLAlchemy 多对多的标准做法。 |
| `ondelete="CASCADE"` | 数据库级别的级联删除，删除用户/角色时自动删除关联记录。 |
| `Permission.resource` + `action` | RBAC 细粒度权限模型：`resource:action` 如 `kb:read`、`document:delete`。 |
| `RefreshToken.token_jti` | JWT 的 `jti` 字段，用于 Token 轮换时精确撤销。 |
| `AuditLog.details` | `Text` 类型（无长度限制），用于存储审计细节的 JSON 字符串。 |

### 5.4 Document 实体（含 pgvector 动态类型）

```python
# backend/app/models/entities/document.py

from app.models.database import Base, _is_sqlite

# 根据数据库类型动态选择列类型
if _is_sqlite:
    VectorType = JSON          # SQLite 用 JSON 存向量
    TSVectorType = Text
else:
    try:
        from pgvector.sqlalchemy import Vector
        VectorType = Vector(384)  # 384 维向量
    except ImportError:
        VectorType = JSON
    from sqlalchemy.dialects.postgresql import TSVector
    TSVectorType = TSVector()

class Document(Base):
    __tablename__ = "documents"
    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    knowledge_base_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=False)
    filename = Column(String(500), nullable=False)
    file_type = Column(String(50))
    status = Column(String(50), default="pending")
    total_chunks = Column(Integer, default=0)
    content_text = Column(Text, nullable=True)
    # ...

class DocumentChunk(Base):
    __tablename__ = "chunks"
    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=False)
    content = Column(Text, nullable=False)
    chunk_index = Column(Integer, default=0)
    # Phase 4: PostgreSQL 原生检索
    embedding = Column("embedding", VectorType, nullable=True)  # pgvector 向量列
    search_vector = Column("search_vector", TSVectorType, nullable=True)  # FTS 列
    # 索引：仅 PostgreSQL 生效
    __table_args__ = (
        Index("ix_chunks_embedding_cosine", "embedding", postgresql_using="ivfflat"),
        Index("ix_chunks_search_vector", "search_vector", postgresql_using="gin"),
    ) if not _is_sqlite else ()
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `VectorType = Vector(384)` | pgvector 要求指定向量维度，384 是 `all-MiniLM-L6-v2` 的输出维度。 |
| `TSVectorType` | PostgreSQL 的 `tsvector` 类型，用于全文检索的 GIN 索引。 |
| `Vector(384)` 动态导入 | 使用 `try/except` 处理 pgvector 未安装的情况（SQLite 降级），保证代码在不同环境下都能运行。 |
| `__table_args__` | `ivfflat` 是 pgvector 的 IVF 近似索引（适合大规模数据），`gin` 是全文检索的倒排索引。SQLite 环境下 `__table_args__ = ()` 跳过索引创建。 |
| `_is_sqlite` | 全局检测变量，在 `database.py` 中通过检查 `DATABASE_URL` 是否以 `sqlite` 开头来设置。 |

### 5.5 其余实体（KnowledgeBase、Conversation、Tenant）

**重复模式：** 这三个实体与前面 `User`、`Document` 的写法完全一致：`Column(Integer/String/Text/DateTime/Boolean)` + `ForeignKey` + `relationship`。不再重复粘贴。

**关键差异点：**
- `KnowledgeBase` 有 `is_public` 字段（公开/私有），`embedding_model` 字段（指定向量模型）。
- `Conversation` 关联 `user_id` 和 `kb_id`，`ChatMessageRecord` 关联 `conversation_id`，`role` 字段为 `user`/`assistant`。
- `Tenant` 有 `plan` 字段（`free`/`pro`/`enterprise`），用于多租户分级。

---

## 6. Schemas 层

### 6.1 统一响应包装

```python
# backend/app/models/response.py

from typing import Generic, TypeVar, Optional
from pydantic import BaseModel

T = TypeVar("T")

class ApiResponse(BaseModel, Generic[T]):
    """统一 API 响应格式。"""
    success: bool = True
    message: str = "OK"
    data: Optional[T] = None
    error_code: Optional[str] = None

    @classmethod
    def ok(cls, data: T = None, message: str = "OK") -> "ApiResponse[T]":
        return cls(success=True, message=message, data=data)

    @classmethod
    def fail(cls, message: str, error_code: str = "ERROR") -> "ApiResponse":
        return cls(success=False, message=message, error_code=error_code)
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `Generic[T]` | 泛型响应包装，`data` 的类型由调用方决定，保持类型安全。 |
| `ok()` / `fail()` | 工厂方法，简化成功/失败响应的构造。`ApiResponse.ok(data=user)` 比手动构造更简洁。 |

### 6.2 业务 Schema 总览

**重复模式：** 所有业务 Schema 都是 Pydantic `BaseModel`，字段与对应实体一一映射，使用 `Optional` 和 `Field` 描述。以下仅列出关键差异，不逐行粘贴。

| Schema 文件 | 关键 Schema | 特点 |
|-------------|------------|------|
| `kb_schemas.py` | `KBCreate`、`KBUpdate`、`KBResponse` | 请求/响应分离，`KBCreate` 有 `name`、`description`、`embedding_model` |
| `document_schemas.py` | `DocumentUpload`、`DocumentResponse` | 包含 `file_type` 校验 |
| `user_schemas.py` | `UserCreate`、`UserLogin`、`TokenResponse` | `UserCreate` 有 `email`、`password` 字段，`TokenResponse` 包含 `access_token` + `refresh_token` |
| `chat_schemas.py` | `ChatRequest`、`ChatResponse`、`StreamEvent` | `ChatRequest` 包含 `kb_id`、`query`、`history`、`stream` 等参数 |
| `retrieval_schemas.py` | `SearchRequest`、`SearchResponse`、`RetrievalHitResponse` | `SearchRequest` 有 `query`、`top_k`、`min_score`、`enable_rerank` 等参数 |
| `common_schemas.py` | `PaginationParams`、`PaginationResponse` | 通用分页参数 |
| `embedding_schemas.py` | `EmbeddingRequest`、`EmbeddingResponse` | 文本向量化接口 |

---

## 7. API 层

### 7.1 dependencies.py — 依赖注入

```python
# backend/app/api/dependencies.py

from fastapi import Depends, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.database import AsyncSessionLocal
from app.core.security import decode_token, is_token_blacklisted
from app.core.exceptions import UnauthorizedException, ForbiddenException

security = HTTPBearer()

async def get_db() -> AsyncSession:
    """获取数据库会话（请求级生命周期）。"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    """
    从 JWT Token 解析当前用户。
    1. 解码 Token
    2. 检查黑名单
    3. 从数据库加载用户
    """
    token = credentials.credentials
    if await is_token_blacklisted(token):
        raise UnauthorizedException("Token has been revoked")

    try:
        payload = decode_token(token)
    except Exception:
        raise UnauthorizedException("Invalid or expired token")

    user_id = payload.get("sub")
    # ... 从数据库加载用户并返回 ...
    return user

def require_permission(resource: str, action: str):
    """
    权限检查依赖工厂。
    用法: @router.get("/kb", dependencies=[Depends(require_permission("kb", "read"))])
    """
    async def checker(
        current_user = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ):
        # 检查用户角色是否有 resource:action 权限
        has_perm = await check_user_permission(db, current_user.id, resource, action)
        if not has_perm:
            raise ForbiddenException(f"Missing permission: {resource}:{action}")
    return checker
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `get_db` | 使用 `yield` 实现请求级会话管理，`commit` 在成功时提交，`rollback` 在异常时回滚，`finally` 确保关闭。 |
| `get_current_user` | FastAPI 依赖注入链：`security` → `get_db` → `get_current_user`。先验证 Bearer Token，再解码 JWT，最后查数据库。 |
| `require_permission` | **依赖工厂模式**：返回一个闭包函数，携带 `resource` 和 `action` 参数。在路由装饰器中通过 `Depends(require_permission("kb", "read"))` 使用。 |

### 7.2 auth.py — 认证路由

```python
# backend/app/api/v1/auth.py（核心逻辑）

@router.post("/register", response_model=ApiResponse[UserResponse])
async def register(user_data: UserCreate, db: AsyncSession = Depends(get_db)):
    """用户注册。"""
    # 检查邮箱/用户名唯一性
    existing = await db.execute(select(User).where(
        (User.email == user_data.email) | (User.username == user_data.username)
    ))
    if existing.scalars().first():
        raise ConflictException("Email or username already exists")
    # 创建用户
    user = User(
        email=user_data.email,
        username=user_data.username,
        hashed_password=hash_password(user_data.password),
    )
    db.add(user)
    await db.flush()
    return ApiResponse.ok(UserResponse.from_orm(user))

@router.post("/login", response_model=ApiResponse[TokenResponse])
async def login(credentials: UserLogin, db: AsyncSession = Depends(get_db)):
    """用户登录 → 返回双 Token。"""
    user = await db.execute(select(User).where(User.email == credentials.email))
    user = user.scalars().first()
    if not user or not verify_password(credentials.password, user.hashed_password):
        raise UnauthorizedException("Invalid credentials")
    # 生成双 Token
    access_token = create_access_token(user.id, [r.name for r in user.roles])
    refresh_token, expires_at = create_refresh_token(user.id)
    # 保存 Refresh Token 到数据库
    db.add(RefreshToken(user_id=user.id, token_jti=..., expires_at=expires_at))
    return ApiResponse.ok(TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
    ))

@router.post("/refresh", response_model=ApiResponse[TokenResponse])
async def refresh_token(refresh_data: RefreshRequest, db: AsyncSession = Depends(get_db)):
    """Refresh Token 轮换。"""
    payload = decode_token(refresh_data.refresh_token)
    # 验证数据库中 token_jti 存在且未撤销
    # 调用 rotate_refresh_token 生成新 Token 对
    # 返回新 Token 对
    ...

@router.post("/logout")
async def logout(
    credentials: HTTPAuthorizationCredentials = Depends(security),
):
    """登出 → 将 Access Token 加入黑名单。"""
    await blacklist_token(credentials.credentials, ttl=900)
    return ApiResponse.ok(message="Logged out")
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `/register` | 先检查唯一性再创建，`flush()` 而非 `commit()`（由 `get_db` 依赖统一提交）。 |
| `/login` | 生成双 Token，Refresh Token 的 `jti` 存入数据库用于后续轮换。 |
| `/refresh` | Token 轮换：旧 Token 失效，生成新 Token 对。 |
| `/logout` | 将 Access Token 加入 Redis 黑名单，TTL 设为 900 秒（15 分钟）。 |

### 7.3 chat.py — RAG 对话路由（含 SSE 流式）

```python
# backend/app/api/v1/chat.py（核心逻辑）

@router.post("/chat", response_model=ApiResponse[ChatResponse])
async def chat(
    request: ChatRequest,
    current_user = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """RAG 对话（非流式）。"""
    pipeline = RAGPipeline()
    result = await pipeline.answer(
        knowledge_base_id=request.kb_id,
        query_text=request.query,
        history=[ChatMessage(role=h["role"], content=h["content"]) for h in (request.history or [])],
    )
    # 保存对话记录
    ...
    return ApiResponse.ok(ChatResponse(answer=result.llm_answer, sources=[...]))

@router.post("/chat/stream")
async def chat_stream(
    request: ChatRequest,
    current_user = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """RAG 对话（SSE 流式）。"""
    pipeline = RAGPipeline()

    async def event_generator():
        async for event in pipeline.answer_stream(
            knowledge_base_id=request.kb_id,
            query_text=request.query,
            history=[...],
        ):
            yield f"data: {json.dumps(event)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 禁用 Nginx 缓冲
        },
    )
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `StreamingResponse` | FastAPI 的流式响应，`media_type="text/event-stream"` 是 SSE 协议标准。 |
| `event_generator` | 异步生成器，`yield` 的每个 chunk 格式为 `data: {json}\n\n`（SSE 规范）。 |
| `X-Accel-Buffering: no` | 禁用 Nginx 的代理缓冲，确保 SSE 事件实时推送（否则 Nginx 会等响应结束才发送）。 |
| `[DONE]` | SSE 流结束标记，前端据此关闭连接。 |

### 7.4 其余 API 路由

> `knowledge_base.py` 和 `document.py` 为标准 CRUD 路由，写法与前面的 `auth.py` 和 `chat.py` 一致：`Depends(get_db)` + `Depends(get_current_user)` + 参数校验 + 调用 Service 层 + 返回 `ApiResponse`，不再展开。下面详细讲解其余 6 个路由文件。

---

#### 7.4.1 OAuth2 三方登录（oauth.py）

```python
"""OAuth2 三方登录 — GitHub / Google

设计:
1. /oauth/{provider}/login — 重定向到三方授权页
2. /oauth/{provider}/callback — 回调换取 token, 查找或创建本地用户, 返回双 Token
3. state 参数防 CSRF (Redis 存 5min)
4. 未配置 Client ID 的 provider 返回 400

流程:
  客户端 → GET /oauth/github/login
  → 重定向到 GitHub 授权页 (带 state)
  → 用户授权
  → GitHub 回调 /oauth/github/callback?code=xxx&state=yyy
  → 用 code 换 access_token
  → 用 access_token 获取用户信息
  → 查找或创建本地用户
  → 返回 access_token + refresh_token
"""

from __future__ import annotations

import uuid
import httpx
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db_dep
from app.core.config import settings
from app.core.logging import logger
from app.core.redis import get_redis_client, is_redis_available
from app.core.security import (
    hash_password,
    create_access_token,
    create_refresh_token,
)
from app.models.entities.user import User
from app.models.response import ApiResponse

router = APIRouter(prefix="/oauth", tags=["OAuth2"])

# ============================================================
#  Provider 配置
# ============================================================

PROVIDERS = {
    "github": {
        "auth_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "user_url": "https://api.github.com/user",
        "client_id": settings.OAUTH_GITHUB_CLIENT_ID,
        "client_secret": settings.OAUTH_GITHUB_CLIENT_SECRET,
        "scopes": "read:user user:email",
    },
    "google": {
        "auth_url": "https://accounts.google.com/o/oauth2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "user_url": "https://www.googleapis.com/oauth2/v2/userinfo",
        "client_id": settings.OAUTH_GOOGLE_CLIENT_ID,
        "client_secret": settings.OAUTH_GOOGLE_CLIENT_SECRET,
        "scopes": "openid email profile",
    },
}


# ============================================================
#  登录入口
# ============================================================

@router.get("/{provider}/login")
async def oauth_login(provider: str):
    """重定向到三方授权页

    Args:
        provider: "github" 或 "google"
    """
    if provider not in PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")

    config = PROVIDERS[provider]
    if not config["client_id"]:
        raise HTTPException(
            status_code=400,
            detail=f"OAuth2 {provider} not configured. Set OAUTH_{provider.upper()}_CLIENT_ID."
        )

    # 生成 state 防 CSRF
    state = uuid.uuid4().hex[:16]

    # 存入 Redis (5min 过期)
    if is_redis_available():
        redis = get_redis_client()
        if redis:
            await redis.setex(f"oauth:state:{state}", 300, provider)

    # 构造授权 URL
    redirect_uri = f"{settings.OAUTH_REDIRECT_BASE}/{provider}/callback"
    auth_url = (
        f"{config['auth_url']}"
        f"?client_id={config['client_id']}"
        f"&redirect_uri={redirect_uri}"
        f"&scope={config['scopes']}"
        f"&state={state}"
        f"&response_type=code"
    )

    logger.info("OAuth2 login redirect: provider=%s, state=%s", provider, state)
    return RedirectResponse(url=auth_url)


# ============================================================
#  回调
# ============================================================

@router.get("/{provider}/callback")
async def oauth_callback(
    provider: str,
    code: str,
    state: str,
    db: AsyncSession = Depends(get_db_dep),
):
    """三方登录回调

    Args:
        provider: "github" 或 "google"
        code: 授权码
        state: CSRF 防护 state
    """
    if provider not in PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")

    config = PROVIDERS[provider]
    if not config["client_id"]:
        raise HTTPException(status_code=400, detail=f"OAuth2 {provider} not configured")

    # 1. 校验 state
    if is_redis_available():
        redis = get_redis_client()
        if redis:
            saved_provider = await redis.get(f"oauth:state:{state}")
            if not saved_provider:
                raise HTTPException(status_code=400, detail="Invalid or expired state")
            await redis.delete(f"oauth:state:{state}")

    # 2. 换取 access_token
    redirect_uri = f"{settings.OAUTH_REDIRECT_BASE}/{provider}/callback"
    token_data = {
        "client_id": config["client_id"],
        "client_secret": config["client_secret"],
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }

    async with httpx.AsyncClient() as client:
        # GitHub 返回 JSON, Google 返回 JSON
        token_resp = await client.post(
            config["token_url"],
            data=token_data,
            headers={"Accept": "application/json"},
        )

        if token_resp.status_code != 200:
            logger.error("OAuth token exchange failed: %s", token_resp.text)
            raise HTTPException(status_code=400, detail="Token exchange failed")

        token_json = token_resp.json()
        oauth_access_token = token_json.get("access_token")
        if not oauth_access_token:
            raise HTTPException(status_code=400, detail="No access_token in response")

        # 3. 获取用户信息
        user_resp = await client.get(
            config["user_url"],
            headers={"Authorization": f"Bearer {oauth_access_token}"},
        )

        if user_resp.status_code != 200:
            logger.error("OAuth user info failed: %s", user_resp.text)
            raise HTTPException(status_code=400, detail="Failed to get user info")

        user_info = user_resp.json()

    # 4. 提取用户信息 (GitHub / Google 格式不同)
    if provider == "github":
        oauth_id = str(user_info.get("id", ""))
        username = user_info.get("login", "")
        email = user_info.get("email") or f"{username}@github.oauth"
        full_name = user_info.get("name") or username
    else:  # google
        oauth_id = user_info.get("id", "")
        email = user_info.get("email", "")
        username = email.split("@")[0] if email else f"google_{oauth_id}"
        full_name = user_info.get("name", "")

    if not oauth_id:
        raise HTTPException(status_code=400, detail="Failed to extract user ID")

    # 5. 查找或创建本地用户
    oauth_user_id = f"{provider}_{oauth_id}"

    # 先查 username (provider_oauthid)
    result = await db.execute(
        select(User).where(User.username == oauth_user_id)
    )
    user = result.scalar_one_or_none()

    if user is None:
        # 创建新用户
        user = User(
            username=oauth_user_id,
            email=email,
            password_hash=hash_password(uuid.uuid4().hex),  # 随机密码 (OAuth 用户不使用密码登录)
            is_active=True,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        logger.info("OAuth2 user created: provider=%s, user_id=%d", provider, user.id)
    else:
        logger.info("OAuth2 user login: provider=%s, user_id=%d", provider, user.id)

    # 6. 生成双 Token
    access_token = create_access_token(
        data={"sub": str(user.id), "username": user.username, "roles": []}
    )
    refresh_token = await create_refresh_token(
        db=db,
        user_id=user.id,
    )

    # 7. 返回 Token (重定向到前端, 通过 query param 传递)
    frontend_url = settings.cors_origin_list[0] if settings.cors_origin_list else "http://localhost:3000"
    redirect_url = (
        f"{frontend_url}/oauth/callback"
        f"?access_token={access_token}"
        f"&refresh_token={refresh_token}"
        f"&token_type=bearer"
    )

    return RedirectResponse(url=redirect_url)


# ============================================================
#  查询 OAuth 配置状态
# ============================================================

@router.get("/status")
async def oauth_status():
    """查询已配置的 OAuth provider"""
    available = []
    for provider, config in PROVIDERS.items():
        if config["client_id"]:
            available.append(provider)
    return {
        "available_providers": available,
        "configured": len(available) > 0,
    }
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `PROVIDERS` | 字典配置两个 Provider（GitHub / Google），`client_id` / `client_secret` 从 `settings` 读取，未配置则为空字符串，login 接口会返回 400。 |
| `/login` | 生成 `state = uuid.uuid4().hex[:16]` 存入 Redis（`oauth:state:{state}`，TTL 300s），防止 CSRF 攻击。构造 OAuth 授权 URL 后 `RedirectResponse` 跳转。 |
| `/callback` 第1步 | 校验 Redis 中的 `state`，若不存在或过期则返回 400，防止 CSRF 重放。 |
| 第2步 | 用 `httpx.AsyncClient` 向 Provider 的 `token_url` POST `authorization_code` 换取 `access_token`。 |
| 第3步 | 用 `access_token` 请求 Provider 的 `user_url` 获取用户信息。 |
| 第4步 | 不同 Provider 返回的 JSON 格式不同：GitHub 用 `id` + `login`，Google 用 `id` + `email`。统一提取 `oauth_id`、`username`、`email`。 |
| 第5步 | 以 `{provider}_{oauth_id}` 作为本地用户名查找用户，不存在则创建（密码为随机 UUID，OAuth 用户不通过密码登录）。 |
| 第6步 | 生成双 Token（`access_token` + `refresh_token`），与 `/login` 接口一致。 |
| 第7步 | 将 Token 通过 query parameter 拼接到前端 URL 上，`RedirectResponse` 重定向。前端 `/oauth/callback` 页面解析 URL 参数并存储 Token。 |
| `/status` | 返回已配置的 Provider 列表，前端据此决定是否显示对应登录按钮。 |

---

#### 7.4.2 向量索引管理（retrieval.py）

```python
"""Retrieval API - 向量索引管理与搜索"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from app.core.config import settings
from app.models.response import ApiResponse
from app.api.dependencies import get_current_user_optional, CurrentUser
from app.models.schemas import (
    VectorSearchQuery,
    VectorSearchItem,
    VectorSearchResponse,
    IndexStatusResponse,
    IndexOperationResponse,
    GlobalIndexStatusResponse,
)
from app.processors import (
    EmbeddingService,
    VectorStoreManager,
    _HAS_FAISS,
    _HAS_NUMPY,
)

router = APIRouter(prefix="/retrieval", tags=["Retrieval"])

# 全局 VectorStoreManager 单例
_manager_singleton: Optional[VectorStoreManager] = None
_embedding_singleton: Optional[EmbeddingService] = None


def _get_manager() -> VectorStoreManager:
    global _manager_singleton
    if _manager_singleton is None:
        _manager_singleton = VectorStoreManager(
            base_dir=settings.VECTOR_STORE_DIR,
            default_dim=settings.EMBEDDING_DEFAULT_DIM,
            prefer_faiss=True,
        )
    return _manager_singleton


def _get_embedding() -> EmbeddingService:
    global _embedding_singleton
    if _embedding_singleton is None:
        _embedding_singleton = EmbeddingService.from_settings(settings)
    return _embedding_singleton


# ---------- 全局索引状态 ----------
@router.get("/status", response_model=ApiResponse[GlobalIndexStatusResponse])
async def get_global_status(
    manager: VectorStoreManager = Depends(_get_manager),
):
    """全局索引状态 - 列出磁盘上所有知识库索引"""
    stored = manager.list_stored_kbs()
    return ApiResponse[GlobalIndexStatusResponse](
        data=GlobalIndexStatusResponse(
            base_dir=manager.base_dir,
            total_kbs_on_disk=len(stored),
            stored_kbs=stored,
            faiss_available=bool(_HAS_FAISS),
            numpy_available=bool(_HAS_NUMPY),
            default_dim=manager.default_dim,
        )
    )


# ---------- 知识库索引状态 ----------
@router.get("/index/{kb_id}", response_model=ApiResponse[IndexStatusResponse])
async def get_kb_index_status(
    kb_id: int,
    manager: VectorStoreManager = Depends(_get_manager),
):
    """查询某个知识库的向量索引状态"""
    st = manager.get_status(kb_id)
    return ApiResponse[IndexStatusResponse](
        data=IndexStatusResponse(
            knowledge_base_id=kb_id,
            exists=st.get("exists", False),
            loaded=st.get("loaded", False),
            consistent=st.get("consistent"),
            backend=st.get("backend"),
            dim=st.get("dim"),
            total_vectors=st.get("total_vectors"),
            next_index=st.get("next_index"),
            metadata_count=st.get("metadata_count"),
            nlist=st.get("nlist"),
            nprobe=st.get("nprobe"),
            is_trained=st.get("is_trained"),
            ntotal=st.get("ntotal"),
            issues=st.get("issues"),
            path=st.get("path"),
        )
    )


# ---------- 强制落盘 ----------
@router.post("/index/{kb_id}/flush", response_model=ApiResponse[IndexOperationResponse])
async def flush_kb_index(
    kb_id: int,
    manager: VectorStoreManager = Depends(_get_manager),
    user: Optional[CurrentUser] = Depends(get_current_user_optional),
):
    """将内存中的向量索引强制写入磁盘"""
    ok = manager.save(kb_id)
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(
            success=ok,
            knowledge_base_id=kb_id,
            message=("已写入磁盘" if ok else "该知识库未在内存中加载或写入失败"),
        )
    )


# ---------- 删除索引 ----------
@router.delete("/index/{kb_id}", response_model=ApiResponse[IndexOperationResponse])
async def delete_kb_index(
    kb_id: int,
    manager: VectorStoreManager = Depends(_get_manager),
):
    """删除某个知识库的向量索引（同时清内存和磁盘）"""
    ok = manager.delete(kb_id)
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(
            success=ok,
            knowledge_base_id=kb_id,
            message=("已删除索引" if ok else "没有可删除的索引"),
        )
    )


# ---------- 清理内存缓存 ----------
@router.post("/index/clear-memory", response_model=ApiResponse[IndexOperationResponse])
async def clear_memory_cache(
    manager: VectorStoreManager = Depends(_get_manager),
):
    """释放内存中已加载的所有索引（磁盘文件保留）"""
    manager.clear_memory(None)
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(
            success=True,
            knowledge_base_id=0,
            message="内存中的所有向量索引已释放",
        )
    )


# ---------- 直接向量搜索 (文本 -> 向量 -> top_k) ----------
@router.post("/search/{kb_id}", response_model=ApiResponse[VectorSearchResponse])
async def vector_search(
    kb_id: int,
    payload: VectorSearchQuery,
    manager: VectorStoreManager = Depends(_get_manager),
    embedding: EmbeddingService = Depends(_get_embedding),
):
    """基于文本在指定知识库做向量相似度搜索

    - 自动编码查询文本
    - 检索 top_k 个相似 chunk
    - 过滤 score 低于 min_score 的结果
    """
    store = manager.get_store(kb_id, dim=embedding.dim)
    if store.total() == 0:
        return ApiResponse[VectorSearchResponse](
            data=VectorSearchResponse(
                knowledge_base_id=kb_id,
                query_text=payload.query_text,
                hits=0,
                items=[],
                backend=store.stats().get("backend", "unknown"),
            )
        )

    # 编码查询
    query_vec = embedding.encode_single(payload.query_text)

    # 搜索
    raw_results = store.search(query_vec, top_k=payload.top_k)

    items = []
    for r in raw_results:
        # store.search 返回 List[Dict]: {"index": int, "score": float, "metadata": Dict}
        vec_idx = r.get("index")
        score = r.get("score", 0.0)
        meta = r.get("metadata") or store.get_metadata(vec_idx) or {}
        if score < payload.min_score:
            continue
        items.append(
            VectorSearchItem(
                vector_index=vec_idx,
                score=float(score),
                chunk_id=meta.get("chunk_id"),
                document_id=meta.get("document_id"),
                content_preview=(meta.get("content") or "")[:120] if meta.get("content") else None,
                metadata=meta,
            )
        )

    return ApiResponse[VectorSearchResponse](
        data=VectorSearchResponse(
            knowledge_base_id=kb_id,
            query_text=payload.query_text,
            hits=len(items),
            items=items,
            backend=store.stats().get("backend", "unknown"),
        )
    )


__all__ = ["router", "_get_manager", "_get_embedding"]
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `_get_manager()` | 懒加载 `VectorStoreManager` 单例，`base_dir` 使用 `settings.VECTOR_STORE_DIR`，`prefer_faiss=True` 优先使用 FAISS 后端。 |
| `_get_embedding()` | 懒加载 `EmbeddingService` 单例，通过 `Depends` 注入到搜索端点。 |
| `GET /status` | 全局索引状态：列出磁盘上所有知识库索引，返回 `faiss_available`、`numpy_available` 等运行环境信息。 |
| `GET /index/{kb_id}` | 查询单个知识库索引状态，包括 `exists`、`loaded`、`total_vectors`、`backend`、`ntotal`（FAISS 总向量数）、`is_trained` 等。 |
| `POST /index/{kb_id}/flush` | 强制将内存中的索引写入磁盘，适用于关闭服务前持久化。 |
| `DELETE /index/{kb_id}` | 删除索引（同时清内存和磁盘），通常在知识库删除后调用。 |
| `POST /index/clear-memory` | 释放内存中所有已加载索引（磁盘文件保留），用于内存压力大的场景。 |
| `POST /search/{kb_id}` | 核心搜索端点：`embedding.encode_single(query)` 编码查询文本 → `store.search(query_vec, top_k)` 向量检索 → 按 `min_score` 过滤低分结果 → 返回带 `chunk_id`、`document_id`、`content_preview` 的搜索结果。 |

---

#### 7.4.3 外部渠道集成（integration.py）

```python
from __future__ import annotations

"""外部渠道集成 API —— Shopify / 通用 Webhook 接入

核心端点:
  POST /integration/generic/{kb_id}/chat       通用 HTTP 客服（无需 token，适合自家前端）
  POST /integration/webhook/{token}            带签名 token 的 Webhook（适合 Shopify Webhook 等第三方）
  GET  /integration/generate-token/{kb_id}     生成指定渠道的 Webhook token（需要登录）

典型 Shopify 接入方式:
  方式 1 (简单): 商家用 App Proxy 把 /tools/chat-proxy 请求转发到
                 POST /integration/generic/{kb_id}/chat，响应里 message_html 可直接嵌入 Liquid
  方式 2 (标准): 在 Shopify 后台配置 Webhook 到 POST /integration/webhook/{token}
"""

from typing import Optional, Dict, Any
import json
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Header
from pydantic import BaseModel, Field
from sqlalchemy import select, delete, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db_dep, get_current_user_optional, CurrentUser
from app.processors.llm.llm_service import ChatMessage
from app.services.integration_service import (
    IntegrationService,
    InboundMessage,
    OutboundReply,
    CHANNEL_GENERIC,
    CHANNEL_SHOPIFY,
    VALID_CHANNELS,
)
from app.services.chat_service import RAGPipeline
from app.services.agent_service import AgentService
from app.processors import EmbeddingService, VectorStoreManager

router = APIRouter(prefix="/integration", tags=["Integration"])


# ---------- 请求/响应模型 ----------

class GenericChatRequest(BaseModel):
    """通用 Chat 请求（前端/Shopify App Proxy 可用）"""
    query: str
    user_id: Optional[str] = None
    conversation_id: Optional[str] = None
    use_agent: bool = False           # True = 使用 Agent(多步推理), False = 普通 RAG
    max_turns: int = 2
    history: Optional[list] = None    # 备用：直接传历史对话
    metadata: Optional[Dict[str, Any]] = None


class GenerateTokenRequest(BaseModel):
    """生成 Webhook Token 请求"""
    channel: str = "generic_http"
    kb_id: int


# ---------- 1) 通用 HTTP Chat 入口（最简接入方式） ----------

@router.post("/generic/{kb_id}/chat")
async def generic_chat(
    kb_id: int,
    payload: GenericChatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db_dep),
    x_forwarded_for: Optional[str] = Header(default=None),
):
    """通用 HTTP 客服聊天接口 —— 推荐给 Shopify App Proxy 或自家前端直接调用

    响应包含:
      - plain: 纯文本回答
      - message_html: 可直接嵌入 Shopify 主题的 HTML（带来源列表）
      - sources: 引用的知识库 chunks
    """
    start = time.perf_counter()

    if not payload.query or not payload.query.strip():
        raise HTTPException(status_code=400, detail="query 不能为空")

    # A) 校验 kb_id 是否存在
    from app.models.entities.knowledge_base import KnowledgeBase
    result = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
    kb = result.scalars().first()
    if kb is None:
        raise HTTPException(status_code=404, detail=f"知识库 #{kb_id} 不存在")

    # B) 调用 RAG Pipeline 或 Agent
    try:
        if payload.use_agent:
            # Agent 模式（多步推理 + 工具调用）
            agent = AgentService(db)
            agent_result = await agent.run(
                query=payload.query,
                kb_id=kb_id,
                max_turns=payload.max_turns,
                history=payload.history,
            )
            if not agent_result.success:
                raise RuntimeError(agent_result.error or "Agent 执行失败")
            answer_text = agent_result.answer
            steps_for_output = [
                {
                    "thought": s.thought,
                    "action": s.action,
                    "action_input": s.action_input,
                    "observation": s.observation[:500],
                    "latency_ms": round(s.latency_ms, 1),
                }
                for s in agent_result.steps
            ]
            sources: list = []
        else:
            # 普通 RAG Pipeline（单次检索+生成）
            import tempfile as _tf
            _tmp_dir = _tf.mkdtemp(prefix="rag_integration_")
            rag = RAGPipeline(
                embedding=EmbeddingService(),
                vector_manager=VectorStoreManager(_tmp_dir),
            )
            history_msgs = [
                ChatMessage(role=h.get("role", "user"), content=h.get("content", ""))
                for h in (payload.history or [])
                if isinstance(h, dict) and h.get("role") in {"user", "assistant", "system"}
            ]
            rag_result = await rag.answer(
                knowledge_base_id=kb_id,
                query_text=payload.query,
                history=history_msgs,
                top_k=5,
                min_score=0.2,
            )
            if not rag_result.success:
                raise RuntimeError(rag_result.error or "RAG 回答失败")
            answer_text = rag_result.llm_answer
            steps_for_output = []
            sources = [c.to_dict() for c in (rag_result.retrieved_chunks or [])]
    except HTTPException:
        raise
    except Exception as exc:
        from app.core.logging import logger as _log
        _log.error("Integration generic_chat exception: %s", exc, exc_info=True)
        # 友好降级：返回一条默认提示，而不是 500
        answer_text = "抱歉，系统处理您的问题时出现了临时故障，请稍后重试。"
        sources = []
        steps_for_output = []

    latency = (time.perf_counter() - start) * 1000

    # C) 按渠道格式输出（这里默认 Shopify 风格，带 message_html 方便嵌入）
    reply = OutboundReply(
        answer_text=answer_text,
        sources=sources,
        agent_steps=steps_for_output,
        latency_ms=latency,
        raw_context={
            "kb_id": kb_id,
            "kb_title": kb.name if kb else "",
            "channel": CHANNEL_GENERIC,
            "remote_ip": x_forwarded_for or (request.client.host if request.client else ""),
        },
    )
    integration = IntegrationService(db)
    return integration.render_reply_for_channel(CHANNEL_SHOPIFY, reply)


# ---------- 2) 签名 Webhook 入口（适合 Shopify 后台 Webhook 配置） ----------

@router.post("/webhook/{token}")
async def webhook_entry(
    token: str,
    request: Request,
    db: AsyncSession = Depends(get_db_dep),
    content_type: Optional[str] = Header(default=None),
    x_shopify_topic: Optional[str] = Header(default=None),
    x_shopify_hmac_sha256: Optional[str] = Header(default=None),
):
    """带签名 Token 的 Webhook 接入点

    用法:
      1. 先调用 GET /integration/generate-token/{kb_id}?channel=shopify 获得 token
      2. 在 Shopify 后台 → Settings → Notifications → Webhooks
         填入:  POST https://<你的域名>/api/v1/integration/webhook/{token}
      3. Shopify 一有消息就 POST 到这里，我们返回 JSON 回答
    """
    # A) 校验 token
    parsed = IntegrationService.verify_webhook_token(token)
    if not parsed:
        raise HTTPException(status_code=401, detail="无效或过期的 webhook token")
    channel_from_token, kb_id = parsed
    headers_dict = {
        "content-type": content_type or "",
        "x-shopify-topic": x_shopify_topic or "",
        "x-shopify-hmac-sha256": x_shopify_hmac_sha256 or "",
    }

    # B) 解析请求体（JSON / form）
    try:
        raw_body = await request.body()
        if raw_body:
            try:
                payload = json.loads(raw_body.decode("utf-8", errors="ignore"))
            except Exception:
                payload = {"raw": raw_body.decode("utf-8", errors="ignore")[:2000]}
        else:
            payload = {}
    except Exception:
        payload = {}

    # C) 根据渠道选择解析器
    integration = IntegrationService(db)
    if channel_from_token == CHANNEL_SHOPIFY or x_shopify_topic:
        msg = integration.parse_shopify_webhook(payload, headers_dict, kb_id)
        channel_used = CHANNEL_SHOPIFY
    else:
        msg = integration.parse_generic_http(payload, kb_id)
        channel_used = CHANNEL_GENERIC

    if msg is None:
        return {"ok": False, "answer": "", "_debug": "无法从请求体中提取客户消息"}

    # D) 调用 RAG（走 RAGPipeline）
    start = time.perf_counter()
    try:
        import tempfile as _tf2
        _tmp_dir = _tf2.mkdtemp(prefix="rag_webhook_")
        rag = RAGPipeline(
            embedding=EmbeddingService(),
            vector_manager=VectorStoreManager(_tmp_dir),
        )
        result = await rag.answer(
            knowledge_base_id=kb_id,
            query_text=msg.query_text,
            history=[],
            top_k=5,
            min_score=0.2,
        )
        answer_text = result.llm_answer if result.success else "抱歉，我暂时无法回答这个问题。"
        sources = [c.to_dict() for c in (result.retrieved_chunks or [])]
    except Exception as exc:
        _get_logger().error("Webhook RAG 异常: %s", exc, exc_info=True)
        answer_text = "系统处理中出现临时问题，请稍后再试。"
        sources = []

    latency = (time.perf_counter() - start) * 1000
    reply = OutboundReply(
        answer_text=answer_text,
        sources=sources,
        latency_ms=latency,
        raw_context={
            "kb_id": kb_id,
            "external_user": msg.external_user_id,
            "external_conv": msg.external_conversation_id,
        },
    )
    return integration.render_reply_for_channel(channel_used, reply)


# ---------- 3) 生成 Webhook Token ----------

@router.get("/generate-token/{kb_id}")
async def generate_webhook_token_endpoint(
    kb_id: int,
    channel: str = "generic_http",
    db: AsyncSession = Depends(get_db_dep),
    user: Optional[CurrentUser] = Depends(get_current_user_optional),
):
    """生成 Webhook 访问 Token（可选校验用户是否有该知识库权限）"""
    if channel not in VALID_CHANNELS:
        raise HTTPException(status_code=400, detail=f"channel 必须是 {sorted(VALID_CHANNELS)} 之一")
    from app.models.entities.knowledge_base import KnowledgeBase
    result = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
    kb = result.scalars().first()
    if kb is None:
        raise HTTPException(status_code=404, detail="知识库不存在")
    # 可选的权限校验（如果 user 存在且非管理员，检查是否 owner）
    if user and not user.is_admin:
        if kb.user_id != user.user_id:
            raise HTTPException(status_code=403, detail="无权为该知识库生成 token")
    token = IntegrationService.generate_webhook_token(channel, kb_id)
    return {
        "ok": True,
        "channel": channel,
        "kb_id": kb_id,
        "webhook_url": f"/api/v1/integration/webhook/{token}",
        "token": token,
        "shopify_instructions": {
            "步骤1": "Shopify 后台 → Settings → Notifications → Webhooks → Create webhook",
            "步骤2": "Event 选: Order creation / 其他需要的事件（或使用 App Proxy 模式）",
            "步骤3": "URL 填入: https://<你的域名>/api/v1/integration/webhook/" + token,
            "步骤4": "保存，Shopify 会发 test webhook，应返回 ok=True 的 JSON",
            "说明": "推荐同时使用 通用 Chat 接口（generic/{kb_id}/chat），配合 App Proxy 嵌入到店铺页面实时聊天。",
        },
    }


# ---------- 4) 根路径 ----------

@router.get("/")
async def integration_root():
    return {
        "service": "integration",
        "description": "外部渠道集成（Shopify / 通用 HTTP Webhook / 微信等）",
        "endpoints": {
            "POST /integration/generic/{kb_id}/chat": "通用 HTTP 聊天（推荐 Shopify App Proxy + 自家前端）",
            "POST /integration/webhook/{token}": "带签名的 Webhook 入口（Shopify 后台配置）",
            "GET  /integration/generate-token/{kb_id}?channel=shopify|generic_http": "生成 webhook token",
        },
        "channels": sorted(VALID_CHANNELS),
    }


# ---------- 工具 ----------
def _get_logger():
    from app.core.logging import logger
    return logger
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `GenericChatRequest` | Pydantic 请求模型，`use_agent` 控制走 Agent 还是普通 RAG，`history` 支持直接传对话历史。 |
| `POST /generic/{kb_id}/chat` | 通用 HTTP 客服接口，无需 token。先校验 `kb_id` 存在性，再根据 `use_agent` 决定走 `AgentService`（ReAct 多步推理）还是 `RAGPipeline`（单次检索+生成）。异常时友好降级返回提示语而非 500。 |
| `use_agent=True` 分支 | 调用 `AgentService.run()`，返回 `answer_text` + `steps_for_output`（含 thought/action/observation，observation 截断到 500 字符）。 |
| `use_agent=False` 分支 | 构造 `RAGPipeline` 实例，解析 `history` 为 `ChatMessage` 列表，调用 `rag.answer()` 得到 `llm_answer` 和 `retrieved_chunks`。 |
| `render_reply_for_channel` | 将 `OutboundReply` 按渠道格式渲染，Shopify 渠道额外返回 `message_html` 字段（可直接嵌入 Liquid 模板）。 |
| `POST /webhook/{token}` | 带签名 Token 的 Webhook 入口。`verify_webhook_token()` 验证 Token 合法性并解析出 `(channel, kb_id)`。支持 Shopify 专属 Header（`x-shopify-topic`、`x-shopify-hmac-sha256`）。 |
| `parse_shopify_webhook` / `parse_generic_http` | 根据渠道选择对应的解析器，从请求体中提取 `InboundMessage`（含 `query_text`、`external_user_id` 等）。 |
| `GET /generate-token/{kb_id}` | 为指定知识库生成 Webhook Token，非管理员用户需校验 `kb.user_id == user.user_id`。返回 `shopify_instructions` 步骤指引。 |

---

#### 7.4.4 会话历史管理（conversation.py）

```python
"""Conversation API - 对话会话历史管理"""
from __future__ import annotations

from typing import List, Optional
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger
from app.models.response import ApiResponse
from app.api.dependencies import get_current_user_optional, get_db_dep, CurrentUser

router = APIRouter(prefix="/conversation", tags=["Conversation"])


# --- Pydantic Schemas ---

class ConversationCreate(BaseModel):
    """创建会话"""
    title: Optional[str] = "新对话"
    knowledge_base_id: Optional[int] = None


class ConversationItem(BaseModel):
    """会话列表项"""
    id: int
    title: str
    knowledge_base_id: Optional[int]
    message_count: int = 0
    updated_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class MessageItem(BaseModel):
    """单条消息"""
    id: int
    role: str
    content: str
    metadata: Optional[dict] = None
    created_at: Optional[datetime] = None


@router.get("", response_model=ApiResponse[List[ConversationItem]])
async def list_conversations(
    user: Optional[CurrentUser] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db_dep),
):
    """列出当前用户的所有会话"""
    if user is None:
        return ApiResponse[List[ConversationItem]](success=False, code=401, message="请先登录")

    from app.services.conversation_service import ConversationService
    service = ConversationService(db)
    raw = await service.list_conversations(user.user_id)
    items = [
        ConversationItem(
            id=r["id"],
            title=r["title"],
            knowledge_base_id=r["knowledge_base_id"],
            message_count=r.get("message_count", 0),
            created_at=r.get("created_at"),
            updated_at=r.get("updated_at"),
        )
        for r in raw
    ]
    return ApiResponse[List[ConversationItem]](data=items)


@router.post("", response_model=ApiResponse[ConversationItem])
async def create_conversation(
    payload: ConversationCreate,
    user: Optional[CurrentUser] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db_dep),
):
    """创建一个新会话"""
    if user is None:
        return ApiResponse[ConversationItem](success=False, code=401, message="请先登录")

    from app.services.conversation_service import ConversationService
    service = ConversationService(db)
    conv = await service.create_conversation(
        user_id=user.user_id,
        title=payload.title or "新对话",
        knowledge_base_id=payload.knowledge_base_id,
    )
    return ApiResponse[ConversationItem](
        data=ConversationItem(
            id=conv.id,
            title=conv.title,
            knowledge_base_id=conv.knowledge_base_id,
            message_count=0,
            created_at=conv.created_at,
            updated_at=conv.updated_at,
        )
    )


@router.get("/{conv_id}", response_model=ApiResponse[List[MessageItem]])
async def get_messages(
    conv_id: int,
    user: Optional[CurrentUser] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db_dep),
):
    """获取一个会话的完整消息历史"""
    if user is None:
        return ApiResponse[List[MessageItem]](success=False, code=401, message="请先登录")

    from app.services.conversation_service import ConversationService
    service = ConversationService(db)

    # 先校验归属
    conv = await service.get_conversation(conv_id, user.user_id)
    if conv is None:
        return ApiResponse[List[MessageItem]](success=False, code=404, message="会话不存在或无权访问")

    raw = await service.get_messages(conv_id, user.user_id)
    items = [
        MessageItem(
            id=m["id"],
            role=m["role"],
            content=m["content"],
            metadata=m.get("metadata"),
            created_at=m.get("created_at"),
        )
        for m in raw
    ]
    return ApiResponse[List[MessageItem]](data=items)


@router.delete("/{conv_id}", response_model=ApiResponse[bool])
async def delete_conversation(
    conv_id: int,
    user: Optional[CurrentUser] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db_dep),
):
    """删除一个会话及其所有消息"""
    if user is None:
        return ApiResponse[bool](success=False, code=401, message="请先登录")

    from app.services.conversation_service import ConversationService
    service = ConversationService(db)
    ok = await service.delete_conversation(conv_id, user.user_id)
    return ApiResponse[bool](
        data=ok,
        success=ok,
        code=200 if ok else 404,
        message="已删除" if ok else "会话不存在或无权删除",
    )


__all__ = ["router"]
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `ConversationCreate` | 创建会话的请求体：`title` 默认 "新对话"，可选绑定 `knowledge_base_id`。 |
| `ConversationItem` | 会话列表项：包含 `id`、`title`、`message_count`（消息数）、`updated_at`（最后活跃时间）。 |
| `MessageItem` | 单条消息：`role`（user/assistant/system）、`content`、`metadata`（可存检索来源等）。 |
| `GET /conversation` | 列出当前用户所有会话，通过 `ConversationService.list_conversations(user.user_id)` 查询，返回带消息数的列表。 |
| `POST /conversation` | 创建新会话，返回 `ConversationItem`（`message_count=0`）。 |
| `GET /conversation/{conv_id}` | 获取某会话的完整消息历史。先调用 `get_conversation(conv_id, user_id)` 校验归属（防止越权），再加载消息列表。 |
| `DELETE /conversation/{conv_id}` | 删除会话及所有关联消息，同样校验归属。返回 `success` 和 `message` 区分成功/不存在两种情况。 |

---

#### 7.4.5 Agent 推理（agent.py）

```python
from __future__ import annotations

from typing import List, Optional, Dict, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db_dep, get_current_user_optional, CurrentUser

from app.services.agent_service import AgentService

router = APIRouter(prefix="/agent", tags=["Agent"])


# ---------- 请求/响应模型 ----------

class AgentQueryRequest(BaseModel):
    """Agent 查询请求"""
    query: str
    knowledge_base_id: Optional[int] = None
    max_turns: int = 3
    include_raw_steps: bool = False
    history: Optional[List[Dict[str, Any]]] = None


class AgentStepItem(BaseModel):
    """单步推理"""
    thought: str
    action: str
    action_input: str
    observation: str
    latency_ms: float


class AgentResponse(BaseModel):
    """Agent 响应"""
    success: bool
    answer: str
    steps: List[AgentStepItem] = []
    latency_ms: float = 0.0
    error: Optional[str] = None


# ---------- 1) 主接口：Agent 推理 ----------

@router.post("/run", response_model=AgentResponse)
async def agent_run(
    payload: AgentQueryRequest,
    db: AsyncSession = Depends(get_db_dep),
    user: Optional[CurrentUser] = Depends(get_current_user_optional),
):
    """执行 Agent 推理循环 —— 通过 ReAct 风格查询知识库并回答用户问题

    - query: 用户问题（中文 / 英文均可）
    - knowledge_base_id: 目标知识库 ID（必须）
    - max_turns: 最大工具调用次数（默认 3）
    - history: 可选对话历史，格式: [{"role": "user"|"assistant", "content": "..."}]
    """
    if not payload.knowledge_base_id:
        raise HTTPException(status_code=400, detail="knowledge_base_id 不能为空")

    agent = AgentService(db)
    result = await agent.run(
        query=payload.query,
        kb_id=payload.knowledge_base_id,
        user_id=user.user_id if user else None,
        max_turns=payload.max_turns,
        history=payload.history,
        include_raw_steps=payload.include_raw_steps,
    )

    return AgentResponse(
        success=result.success,
        answer=result.answer,
        steps=[
            AgentStepItem(
                thought=s.thought,
                action=s.action,
                action_input=s.action_input,
                observation=s.observation,
                latency_ms=round(s.latency_ms, 1),
            )
            for s in result.steps
        ],
        latency_ms=round(result.latency_ms, 1),
        error=result.error,
    )


# ---------- 2) 工具列表（供前端调试/展示） ----------

@router.get("/tools")
async def agent_tools(db: AsyncSession = Depends(get_db_dep)):
    """返回当前 Agent 可用的工具列表"""
    agent = AgentService(db)
    return {
        "tools": [
            {
                "name": t.name,
                "description": t.description,
            }
            for t in agent.tools.values()
        ]
    }


# ---------- 3) 根路径 ----------

@router.get("/")
async def agent_root():
    """Agent API 根路径"""
    return {
        "service": "agent",
        "description": "基于 ReAct 推理的智能客服 Agent，可调用知识库搜索、文档查询等工具。",
        "endpoints": {
            "POST /agent/run": "执行一次 Agent 推理对话",
            "GET  /agent/tools": "查看可用工具",
        },
    }
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `AgentQueryRequest` | 请求体：`max_turns` 控制最大工具调用次数（默认 3，防止无限循环），`include_raw_steps` 控制是否返回原始推理步骤。 |
| `AgentStepItem` | 单步推理结果：`thought`（思考）、`action`（动作名）、`action_input`（动作参数）、`observation`（观察结果）、`latency_ms`（该步耗时）。 |
| `AgentResponse` | 最终响应：`steps` 记录每一步的推理过程，`latency_ms` 为总耗时，`error` 为失败时的错误信息。 |
| `POST /agent/run` | 核心端点：`knowledge_base_id` 必填，调用 `AgentService.run()` 执行 ReAct 循环。将 `AgentResult` 映射为 `AgentResponse`，`latency_ms` 四舍五入到 0.1ms。 |
| `GET /agent/tools` | 返回 `agent.tools` 字典中所有工具的名称和描述，供前端展示或调试。 |
| `GET /` | 根路径，返回服务描述和可用端点列表。 |

---

#### 7.4.6 文本向量化（embedding.py）

```python
"""Embedding API - 文本向量化接口"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends

from app.core.config import settings
from app.core.logging import logger
from app.models.response import ApiResponse
from app.models.schemas import (
    EncodeRequest,
    EncodeSingleRequest,
    EncodingInfo,
    EncodeResponse,
    SimilarityRequest,
    SimilarityResponse,
    EmbeddingStatus,
)
from app.processors.embedding.embedding_service import (
    CachingEmbeddingProvider,
    EmbeddingService,
    cosine_similarity,
)


router = APIRouter(prefix="/embeddings", tags=["Embeddings"])


# ---------- 单例（实际生产推荐用依赖注入池） ----------
_service_singleton: Optional[EmbeddingService] = None


def get_embedding_service() -> EmbeddingService:
    """获取 EmbeddingService 单例（带缓存）"""
    global _service_singleton
    if _service_singleton is None:
        _service_singleton = EmbeddingService.from_settings(settings)
        logger.info(
            "EmbeddingService initialized: provider=%s, dim=%d",
            _service_singleton.provider_name,
            _service_singleton.dim,
        )
    return _service_singleton


def _extract_cache_stats(
    service: EmbeddingService,
) -> Optional[Dict[str, Any]]:
    """如果外层是 Caching Provider，返回统计信息"""
    provider = getattr(service, "_provider", None)
    if isinstance(provider, CachingEmbeddingProvider):
        return provider.stats()
    return None


def _interpret_similarity(score: float) -> str:
    """根据余弦相似度返回文字描述"""
    if score >= 0.85:
        return "语义高度相似（近乎复述）"
    if score >= 0.6:
        return "语义较相似（同一主题）"
    if score >= 0.35:
        return "存在部分语义关联"
    if score >= 0.15:
        return "语义较弱关联"
    return "语义几乎无关"


# ---------- API ----------

@router.get("/status", response_model=ApiResponse[EmbeddingStatus])
async def get_status(
    service: EmbeddingService = Depends(get_embedding_service),
):
    """获取当前 Embedding 服务的状态与质量速览"""
    report = service.quality_report()
    return ApiResponse[EmbeddingStatus](
        data=EmbeddingStatus(
            provider=report["provider"],
            dim=report["dim"],
            caching_enabled=isinstance(
                getattr(service, "_provider", None),
                CachingEmbeddingProvider,
            ),
            sample_similarity_matrix=report["cosine_similarity_matrix"],
            sample_texts=[
                "RAG (Retrieval-Augmented Generation) 结合了检索与语言模型生成。",
                "向量数据库存储高维向量用于相似度搜索。",
                "大语言模型如 GPT 和 Llama 用于文本生成任务。",
                "文档分块是将长文本切分为较小片段以便向量化。",
                "Python 是一种解释型高级编程语言。",
            ],
        )
    )


@router.post("/encode", response_model=ApiResponse[EncodeResponse])
async def encode_texts(
    payload: EncodeRequest,
    service: EmbeddingService = Depends(get_embedding_service),
):
    """对一组文本进行向量化

    - 返回向量维度、L2 范数、前若干维预览
    - 不返回完整向量（避免响应过大）；完整向量在后台使用
    """
    texts = payload.texts
    vectors = service.encode(texts)
    dim = service.dim
    preview_n = min(5, dim)

    items: List[EncodingInfo] = []
    for vec in vectors:
        norm = math.sqrt(sum(x * x for x in vec))
        items.append(
            EncodingInfo(
                dim=dim,
                norm=round(norm, 4),
                sample_preview=[round(x, 4) for x in vec[:preview_n]],
            )
        )

    return ApiResponse[EncodeResponse](
        data=EncodeResponse(
            provider=service.provider_name,
            dim=dim,
            count=len(items),
            items=items,
            cache_stats=_extract_cache_stats(service),
        )
    )


@router.post("/encode-single", response_model=ApiResponse[EncodeResponse])
async def encode_single_text(
    payload: EncodeSingleRequest,
    service: EmbeddingService = Depends(get_embedding_service),
):
    """单文本向量化"""
    vec = service.encode_single(payload.text)
    dim = service.dim
    preview_n = min(5, dim)
    norm = math.sqrt(sum(x * x for x in vec))

    return ApiResponse[EncodeResponse](
        data=EncodeResponse(
            provider=service.provider_name,
            dim=dim,
            count=1,
            items=[
                EncodingInfo(
                    dim=dim,
                    norm=round(norm, 4),
                    sample_preview=[round(x, 4) for x in vec[:preview_n]],
                )
            ],
            cache_stats=_extract_cache_stats(service),
        )
    )


@router.post("/similarity", response_model=ApiResponse[SimilarityResponse])
async def compute_similarity(
    payload: SimilarityRequest,
    service: EmbeddingService = Depends(get_embedding_service),
):
    """计算两段文本的语义相似度（基于余弦相似度）"""
    vec_a = service.encode_single(payload.text_a)
    vec_b = service.encode_single(payload.text_b)
    score = cosine_similarity(vec_a, vec_b)

    return ApiResponse[SimilarityResponse](
        data=SimilarityResponse(
            provider=service.provider_name,
            score=round(float(score), 4),
            interpretation=_interpret_similarity(float(score)),
        )
    )


__all__ = ["router", "get_embedding_service"]
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `get_embedding_service()` | 懒加载 `EmbeddingService` 单例，通过 `EmbeddingService.from_settings(settings)` 初始化，自动选择 Provider（OpenAI / 本地模型 / 兼容 API），输出 `provider_name` 和 `dim`。 |
| `_interpret_similarity()` | 将余弦相似度转为人类可读的文字描述：≥0.85 "高度相似"、≥0.6 "较相似"、≥0.35 "部分关联"、≥0.15 "较弱关联"、<0.15 "几乎无关"。 |
| `GET /status` | 调用 `service.quality_report()` 获取质量报告，返回 `sample_similarity_matrix`（5 条示例文本两两之间的余弦相似度矩阵），用于快速验证 Embedding 质量。 |
| `POST /encode` | 批量文本向量化。`service.encode(texts)` 返回向量列表，计算每个向量的 L2 范数（`norm`），返回前 5 维 `sample_preview`（不返回完整向量以防止响应过大）。 |
| `POST /encode-single` | 单文本向量化，逻辑与批量接口一致，只是 `count=1`。 |
| `POST /similarity` | 计算两段文本的语义相似度：分别编码后调用 `cosine_similarity(vec_a, vec_b)`，返回 `score` 和 `interpretation`。 |
| `_extract_cache_stats()` | 如果 `_provider` 是 `CachingEmbeddingProvider` 实例，返回缓存命中率等统计信息，附加在响应中。 |

---

## 8. Services 层

### 8.1 RAGPipeline — 幻觉抑制三层策略

这是整个项目最核心的业务逻辑，完整代码已在 [chat_service.py] 中展示。以下是关键设计点：

**三层幻觉抑制策略：**

| 层级 | 触发条件 | 行为 |
|------|---------|------|
| L1 | `store.total() == 0`（知识库为空） | 直接返回拒绝消息，不调用 LLM |
| L2 | `max_score < REJECT_SCORE_THRESHOLD`（最高分低于阈值） | 直接返回拒绝消息，不调用 LLM |
| L3 | System Prompt 约束 + LLM 返回为空 | 要求 LLM 在无上下文时如实回答，若 LLM 仍返回空则替换为拒绝消息 |

**上下文组装与引用标注：**

```python
# 组装上下文时带编号，让 LLM 在回答中用 [来源 #N] 引用
seg = "[#%d] (来源: %s, 相似度: %.3f)\n%s" % (
    i, c.document_filename, c.score, c.content
)
```

**流式 vs 非流式：** `answer()` 返回完整结果，`answer_stream()` 是异步生成器，`yield` 三种事件：`retrieval_done`（检索完成）、`token`（LLM token 增量）、`done`（最终结果）。

### 8.2 RetrievalService — 混合检索三路融合

完整代码已在 [retrieval_service.py] 中展示。核心设计：

**自动策略选择：**

```
PostgreSQL 可用？→ pgvector + FTS 原生检索（高性能）
    ↓ 否
FAISS + BM25 内存检索（降级模式）
```

**三路融合权重（降级模式）：**

```
final_score = 0.50 * vector_score  +  0.35 * bm25_score  +  0.15 * keyword_score
```

**BM25 纯 Python 实现：**

- 中文分词：`\u4e00-\u9fa5` 正则提取中文，单字直接保留，2-4 字用 bigram 分词
- 英文分词：`[A-Za-z][A-Za-z0-9\-']{1,}` 正则提取
- 停用词过滤：中英文常见停用词
- 核心公式：`score = idf * (tf * (k1+1)) / (tf + k1 * (1 - b + b * dl / avg_len))`

**重叠内容合并：** `_merge_overlapping` 使用 Jaccard 相似度（`|A ∩ B| / |A ∪ B|`）判断两个 chunk 内容是否重叠（阈值 0.7），重叠则保留更长的内容。

### 8.3 PostgreSQLHybridSearch — PostgreSQL 原生混合检索

完整代码已在 [postgres_search.py] 中展示。核心设计：

**两种融合策略：**

1. **线性加权融合（Linear Weighted）：**
   ```
   final_score = 0.6 * vector_score + 0.4 * normalized_fts_score
   ```

2. **倒数排名融合（RRF - Reciprocal Rank Fusion）：**
   ```
   score = 1/(k + rank_vector) + 1/(k + rank_fts)
   ```
   RRF 不依赖原始分数，仅依赖排名，对分数分布不敏感，更加鲁棒。

**中文查询预处理：** 由于 PostgreSQL 默认分词器不支持中文，`_preprocess_query` 将中文查询拆分为单个字符，用 `|`（OR 逻辑）连接，英文用 `&`（AND 逻辑）。

### 8.4 AgentService — ReAct 推理循环

完整代码已在 [agent_service.py] 中展示。核心设计：

**ReAct 循环流程：**

```
User Query
  → System Prompt（工具列表 + 规则）
    → LLM 产生 Thought + Action + Action Input
      → 解析输出（正则匹配 Thought/Action/Action Input）
        → 执行工具（SearchKBTool / GetDocTool）
          → Observation 追加到 messages
            → 循环 1~3 次
              → Final Answer
```

**输出解析（`_parse_agent_output`）：** 使用正则同时匹配中英文前缀（`Thought|思考`、`Action|动作`、`Action Input|动作输入`、`Final Answer|最终回答`），兼容 ASCII 和全角冒号，兼容大小写。

**工具系统：** `BaseTool` 抽象基类 → `SearchKBTool`（知识库搜索）、`GetDocTool`（文档全文查询）。每个工具有 `name`、`description`、`run(args, context)` 方法。

**循环终止：** 当 LLM 输出 `Action: Final Answer` 或循环次数达到 `max_turns`（默认 3）时结束。如果循环结束但未产出最终答案，追加一条 summary prompt 要求 LLM 总结。

### 8.5 其余 Service

本小节涵盖其余 6 个 Service 的完整代码与逐行解释。

---

#### 8.5.1 KnowledgeBaseService — 知识库 CRUD + Redis 缓存

**文件：** `backend/app/services/kb_service.py`（230 行）

CRUD 部分与前面的 Service 模式一致：`__init__(self, db: AsyncSession)` + 异步方法 + `select()` 查询。以下重点展开**缓存策略**和**级联删除**。

**完整代码：**

```python
from __future__ import annotations

from typing import List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import or_, and_, select, delete, func

from app.models.entities.knowledge_base import KnowledgeBase
from app.models.schemas import KnowledgeBaseCreate, KnowledgeBaseUpdate


class KnowledgeBaseService:
    """知识库服务 - 封装所有知识库的业务逻辑"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, payload: KnowledgeBaseCreate, user_id: Optional[int]) -> KnowledgeBase:
        """创建知识库"""
        kb = KnowledgeBase(
            name=payload.name,
            description=payload.description,
            user_id=user_id,
            embedding_model=payload.embedding_model or "default",
            chunk_size=payload.chunk_size or 500,
            chunk_overlap=payload.chunk_overlap or 50,
            is_public=payload.is_public or False,
            status="active",
            total_documents=0,
            total_chunks=0,
        )
        self.db.add(kb)
        await self.db.commit()
        await self.db.refresh(kb)
        return kb

    async def get_by_id(self, kb_id: int, user_id: Optional[int] = None) -> Optional[KnowledgeBase]:
        """通过 ID 获取知识库（用户仅能访问自己的或公开的）

        读多写少场景, 使用 Redis Cache-Aside 缓存 (TTL=60s).
        用户权限变更时 (update/delete) 主动失效.
        """
        # 公开知识库或用户自己的知识库 → 缓存
        if user_id is not None:
            from app.core.cache import get_kb_cached

            async def _fetch():
                stmt = select(KnowledgeBase).where(KnowledgeBase.id == kb_id)
                stmt = stmt.where(
                    or_(
                        KnowledgeBase.user_id == user_id,
                        KnowledgeBase.is_public == True,
                    )
                )
                result = await self.db.execute(stmt)
                kb = result.scalars().first()
                if kb:
                    return {
                        "id": kb.id,
                        "name": kb.name,
                        "description": kb.description,
                        "user_id": kb.user_id,
                        "is_public": kb.is_public,
                        "status": kb.status,
                        "total_documents": kb.total_documents,
                        "total_chunks": kb.total_chunks,
                        "embedding_model": kb.embedding_model,
                        "chunk_size": kb.chunk_size,
                        "chunk_overlap": kb.chunk_overlap,
                        "created_at": kb.created_at.isoformat() if kb.created_at else None,
                        "updated_at": kb.updated_at.isoformat() if kb.updated_at else None,
                    }
                return None

            cached_data = await get_kb_cached(kb_id, _fetch, ttl=60)
            if cached_data is None:
                return None

            # 从缓存数据重建 ORM 对象 (轻量级, 仅用于下游使用)
            kb = KnowledgeBase()
            for key, value in cached_data.items():
                setattr(kb, key, value)
            return kb

        # 无用户 ID → 直接查 DB (公开知识库无需缓存)
        stmt = select(KnowledgeBase).where(KnowledgeBase.id == kb_id)
        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def list(self, user_id: Optional[int] = None,
                   page: int = 1, page_size: int = 20,
                   keyword: Optional[str] = None) -> Tuple[List[KnowledgeBase], int]:
        """获取知识库列表

        Returns:
            (知识库列表, 总条数)
        """
        conditions = []

        if user_id is not None:
            conditions.append(
                or_(
                    KnowledgeBase.user_id == user_id,
                    KnowledgeBase.is_public == True,
                )
            )

        if keyword:
            like_pattern = "%" + keyword + "%"
            conditions.append(
                or_(
                    KnowledgeBase.name.like(like_pattern),
                    KnowledgeBase.description.like(like_pattern),
                )
            )

        # 总条数
        count_stmt = select(func.count()).select_from(KnowledgeBase)
        for cond in conditions:
            count_stmt = count_stmt.where(cond)
        total_result = await self.db.execute(count_stmt)
        total = total_result.scalar()

        # 分页列表
        items_stmt = select(KnowledgeBase)
        for cond in conditions:
            items_stmt = items_stmt.where(cond)
        items_stmt = items_stmt.order_by(KnowledgeBase.updated_at.desc()).offset((page - 1) * page_size).limit(page_size)
        items_result = await self.db.execute(items_stmt)
        items = items_result.scalars().all()

        return items, total

    async def update(self, kb_id: int, payload: KnowledgeBaseUpdate, user_id: int) -> Optional[KnowledgeBase]:
        """更新知识库（仅限所有者）"""
        stmt = select(KnowledgeBase).where(
            and_(
                KnowledgeBase.id == kb_id,
                KnowledgeBase.user_id == user_id,
            )
        )
        result = await self.db.execute(stmt)
        kb = result.scalars().first()

        if kb is None:
            return None

        update_data = payload.dict(exclude_unset=True)
        for field, value in update_data.items():
            if value is not None:
                setattr(kb, field, value)

        await self.db.commit()
        await self.db.refresh(kb)

        # 失效缓存
        from app.core.cache import invalidate_kb_cache
        await invalidate_kb_cache(kb_id)

        return kb

    async def delete(self, kb_id: int, user_id: int) -> bool:
        """删除知识库（仅限所有者）

        级联删除：文档分块 → 文档 → 会话消息 → 会话 → 知识库
        """
        stmt = select(KnowledgeBase).where(
            and_(
                KnowledgeBase.id == kb_id,
                KnowledgeBase.user_id == user_id,
            )
        )
        result = await self.db.execute(stmt)
        kb = result.scalars().first()

        if kb is None:
            return False

        from app.models.entities.document import Document, DocumentChunk
        from app.models.entities.conversation import Conversation, ChatMessageRecord

        # 1) 删除所有分块（通过 knowledge_base_id 直接关联）
        await self.db.execute(
            delete(DocumentChunk).where(DocumentChunk.knowledge_base_id == kb_id)
        )

        # 2) 删除所有文档
        await self.db.execute(
            delete(Document).where(Document.knowledge_base_id == kb_id)
        )

        # 3) 删除会话消息（先查会话 ID，再删消息）
        conv_stmt = select(Conversation).where(Conversation.knowledge_base_id == kb_id)
        conv_result = await self.db.execute(conv_stmt)
        conv_ids = [c.id for c in conv_result.scalars().all()]
        if conv_ids:
            await self.db.execute(
                delete(ChatMessageRecord).where(ChatMessageRecord.conversation_id.in_(conv_ids))
            )

        # 4) 删除会话
        await self.db.execute(
            delete(Conversation).where(Conversation.knowledge_base_id == kb_id)
        )

        # 5) 删除知识库本身
        await self.db.delete(kb)
        await self.db.commit()

        # 失效缓存
        from app.core.cache import invalidate_kb_cache
        await invalidate_kb_cache(kb_id)

        return True

    async def increment_documents(self, kb_id: int, delta: int = 1) -> None:
        """更新文档计数"""
        result = await self.db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
        kb = result.scalars().first()
        if kb:
            kb.total_documents = max(0, kb.total_documents + delta)
            await self.db.commit()

    async def increment_chunks(self, kb_id: int, delta: int = 1) -> None:
        """更新分块计数"""
        result = await self.db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
        kb = result.scalars().first()
        if kb:
            kb.total_chunks = max(0, kb.total_chunks + delta)
            await self.db.commit()
```

**逐行解释：**

| 行号 | 代码 | 解释 |
|------|------|------|
| 1-9 | `from __future__ import annotations` ... | 导入 SQLAlchemy 异步支持、ORM 模型和 Pydantic schema |
| 12-16 | `class KnowledgeBaseService:` / `__init__` | 标准构造函数，接收 `AsyncSession` 注入 |
| 18-35 | `create(payload, user_id)` | 创建知识库：从 Pydantic schema 解包字段，填充默认值（`embedding_model="default"`, `chunk_size=500`, `chunk_overlap=50`），`status="active"`，计数器初始为 0 |
| 37-88 | `get_by_id(kb_id, user_id)` | **核心缓存逻辑**：当 `user_id` 不为 None 时，使用 `get_kb_cached()` 实现 Cache-Aside 模式。`_fetch()` 闭包查询 DB（带权限过滤 `or_(user_id==?, is_public==True)`），返回字典。缓存命中后通过 `setattr` 重建轻量 ORM 对象。无 `user_id` 时直接查 DB |
| 90-132 | `list(user_id, page, page_size, keyword)` | 分页列表查询：动态构建 `conditions` 列表（权限过滤 + 关键词模糊搜索），先 `count()` 再分页 `select()`，按 `updated_at` 倒序 |
| 134-160 | `update(kb_id, payload, user_id)` | 更新知识库：`and_` 联合条件确保只有所有者能修改，`payload.dict(exclude_unset=True)` 只更新非空字段。更新后调用 `invalidate_kb_cache(kb_id)` 主动失效缓存 |
| 162-214 | `delete(kb_id, user_id)` | **级联删除**：按顺序执行 5 步——(1) 删除 DocumentChunk（通过 `knowledge_base_id`），(2) 删除 Document，(3) 先查 `conversation_ids` 再批量删除 ChatMessageRecord，(4) 删除 Conversation，(5) 最终删除 KnowledgeBase。最后失效缓存 |
| 216-230 | `increment_documents` / `increment_chunks` | 辅助计数器方法：使用 `max(0, ...)` 防止负数，被 DocumentService 在文档处理过程中调用 |

**关键设计决策：**

1. **Cache-Aside 模式**：读多写少的场景下，`get_by_id` 优先从 Redis 读取（TTL=60s），缓存未命中时回源 DB 并回填缓存。更新/删除操作主动 `invalidate`，避免脏读。
2. **级联删除顺序**：必须先删子表（Chunk → Document → Message → Conversation），最后删父表（KnowledgeBase），否则外键约束报错。
3. **权限模型**：`user_id == kb.user_id OR is_public == True`，即"我的知识库"或"公开知识库"均可访问。

---

#### 8.5.2 DocumentService — 文档处理全流程

**文件：** `backend/app/services/document_service.py`（625 行）

**完整代码：**

```python
"""Document Service - 文档业务服务

整合 DocumentProcessor + EmbeddingService + VectorStoreManager
处理上传、分块、向量化、索引、搜索的完整业务流程。
"""
from __future__ import annotations

import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple

from sqlalchemy import select, delete, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.entities.document import Document, DocumentChunk as Chunk
from app.models.entities.knowledge_base import KnowledgeBase
from app.processors import (
    DocumentProcessor,
    EmbeddingService,
    VectorStoreManager,
    SUPPORTED_EXTENSIONS,
)


class DocumentService:
    """文档服务"""

    def __init__(self, db: AsyncSession):
        self.db = db
        self._processor: Optional[DocumentProcessor] = None
        self._embedding: Optional[EmbeddingService] = None
        self._vector_manager: Optional[VectorStoreManager] = None

    # ============================================================
    # 依赖的处理器（懒加载）
    # ============================================================
    @property
    def processor(self) -> DocumentProcessor:
        if self._processor is None:
            self._processor = DocumentProcessor(chunk_size=500, chunk_overlap=50)
        return self._processor

    @property
    def embedding(self) -> EmbeddingService:
        if self._embedding is None:
            self._embedding = EmbeddingService.from_settings(settings)
        return self._embedding

    @property
    def vector_manager(self) -> VectorStoreManager:
        if self._vector_manager is None:
            self._vector_manager = VectorStoreManager(
                base_dir=settings.VECTOR_STORE_DIR,
                default_dim=self.embedding.dim,
            )
        return self._vector_manager

    # ============================================================
    # 权限检查
    # ============================================================
    async def _check_kb_owner(self, kb_id: int, user_id: int) -> Optional[KnowledgeBase]:
        """检查用户是否为知识库所有者"""
        result = await self.db.execute(
            select(KnowledgeBase).where(
                KnowledgeBase.id == kb_id,
                KnowledgeBase.user_id == user_id,
            )
        )
        kb = result.scalars().first()
        return kb

    async def _check_document_owner(self, doc_id: int, user_id: int) -> Optional[Document]:
        result = await self.db.execute(
            select(Document).where(Document.id == doc_id)
        )
        doc = result.scalars().first()
        if doc is None:
            return None
        # 通过知识库检查权限
        result = await self.db.execute(
            select(KnowledgeBase).where(
                KnowledgeBase.id == doc.knowledge_base_id,
                KnowledgeBase.user_id == user_id,
            )
        )
        kb = result.scalars().first()
        return doc if kb else None

    # ============================================================
    # 文件上传
    # ============================================================

    # 异步处理阈值: 文件大于此值时走 Celery 异步处理 (bytes)
    ASYNC_THRESHOLD = 500 * 1024  # 500KB

    async def prepare_upload(
        self,
        kb_id: int,
        user_id: int,
        filename: str,
        file_content: bytes,
    ) -> Optional[Tuple[Document, str]]:
        """准备文件上传 — 保存文件 + 创建 Document 记录 (status=processing)

        不做文本提取/分块/向量化. 用于 Celery 异步处理的前置步骤.

        Returns: (Document, file_path) 或 None (权限不足)
        """
        # 1. 权限检查
        kb = await self._check_kb_owner(kb_id, user_id)
        if kb is None:
            return None

        # 2. 检查文件类型
        suffix = Path(filename).suffix.lower()
        if not suffix:
            suffix = ".txt"

        # 3. 保存文件
        kb_upload_dir = os.path.join(settings.UPLOAD_DIR, "kb_%d" % kb_id)
        Path(kb_upload_dir).mkdir(parents=True, exist_ok=True)
        safe_filename = "%s_%s" % (uuid.uuid4().hex[:8], Path(filename).name)
        file_path = os.path.join(kb_upload_dir, safe_filename)

        with open(file_path, "wb") as f:
            f.write(file_content)

        file_size = len(file_content)

        # 4. 创建 Document 记录 (status=processing)
        file_type = self.processor.detect_file_type(file_path)
        doc = Document(
            knowledge_base_id=kb_id,
            filename=filename,
            file_path=file_path,
            file_type=file_type,
            file_size=file_size,
            status="processing",
            total_chunks=0,
        )
        self.db.add(doc)
        await self.db.commit()
        await self.db.refresh(doc)

        return doc, file_path

    async def process_upload(
        self,
        kb_id: int,
        user_id: int,
        filename: str,
        file_content: bytes,
        chunk_size: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Optional[Document]:
        """处理文件上传

        流程:
        1. 检查权限（必须是知识库所有者）
        2. 保存文件到磁盘
        3. 在数据库中创建 Document 记录（状态 pending）
        4. 提取文本 + 分块 + 向量化 + 建立向量索引
        5. 更新 Document 状态为 processed
        """
        # 1. 权限检查
        kb = await self._check_kb_owner(kb_id, user_id)
        if kb is None:
            return None

        # 2. 检查文件类型
        suffix = Path(filename).suffix.lower()
        if not suffix:
            suffix = ".txt"

        # 3. 保存文件
        kb_upload_dir = os.path.join(settings.UPLOAD_DIR, "kb_%d" % kb_id)
        Path(kb_upload_dir).mkdir(parents=True, exist_ok=True)
        safe_filename = "%s_%s" % (uuid.uuid4().hex[:8], Path(filename).name)
        file_path = os.path.join(kb_upload_dir, safe_filename)

        with open(file_path, "wb") as f:
            f.write(file_content)

        file_size = len(file_content)

        # 4. 创建 Document 记录
        file_type = self.processor.detect_file_type(file_path)
        doc = Document(
            knowledge_base_id=kb_id,
            filename=filename,
            file_path=file_path,
            file_type=file_type,
            file_size=file_size,
            status="processing",
            total_chunks=0,
        )
        self.db.add(doc)
        await self.db.flush()

        try:
            # 5. 提取文本
            text = self.processor.extract_text(file_path, file_type)
            doc.content_text = text if len(text) < 500000 else text[:500000]  # 限制大小

            if not text or len(text.strip()) < 10:
                doc.status = "skipped"
                doc.total_chunks = 0
                await self.db.commit()
                await self.db.refresh(doc)
                return doc

            # 6. 智能分块
            use_chunk_size = chunk_size if chunk_size else kb.chunk_size
            use_chunk_overlap = chunk_overlap if chunk_overlap else kb.chunk_overlap
            chunks_data = self.processor.split_chunks(
                text,
                chunk_size=use_chunk_size,
                chunk_overlap=use_chunk_overlap,
            )

            if not chunks_data:
                doc.status = "processed"
                doc.total_chunks = 0
                await self.db.commit()
                await self.db.refresh(doc)
                return doc

            # 7. 向量化
            chunk_texts = [c["content"] for c in chunks_data]
            vectors = self.embedding.encode(chunk_texts)

            # 8. 写入 Chunk 表 + 向量存储
            store = self.vector_manager.get_store(kb_id, dim=self.embedding.dim)
            metadata_list = []
            chunk_objs = []

            for i, (chunk_info, vec) in enumerate(zip(chunks_data, vectors)):
                chunk_obj = Chunk(
                    document_id=doc.id,
                    knowledge_base_id=kb_id,
                    content=chunk_info["content"],
                    chunk_index=chunk_info["index"],
                    vector_index=-1,  # 先占位
                    metadata_="",
                )
                self.db.add(chunk_obj)
                chunk_objs.append(chunk_obj)

                metadata_list.append({
                    "chunk_id_placeholder": i,
                    "document_id": doc.id,
                    "knowledge_base_id": kb_id,
                    "document_filename": filename,
                    "content": chunk_info["content"],
                })

            await self.db.flush()  # 让 chunk_objs 获得真实的 id

            # 更新 metadata 中的 chunk_id
            for i, chunk_obj in enumerate(chunk_objs):
                metadata_list[i]["chunk_id"] = chunk_obj.id

            # 添加到向量索引
            vector_indices = store.add(vectors, metadata_list)

            # 更新 Chunk 的 vector_index
            for chunk_obj, v_idx in zip(chunk_objs, vector_indices):
                chunk_obj.vector_index = v_idx

            # 保存向量索引到磁盘
            self.vector_manager.save(kb_id)

            doc.status = "processed"
            doc.total_chunks = len(chunk_objs)

            # 更新知识库统计
            kb.total_documents = (kb.total_documents or 0) + 1
            kb.total_chunks = (kb.total_chunks or 0) + len(chunk_objs)

            await self.db.commit()
            await self.db.refresh(doc)
            return doc

        except Exception as e:
            doc.status = "error"
            doc.content_text = str(e)[:2000]
            await self.db.commit()
            await self.db.refresh(doc)
            raise

    # ============================================================
    # 查询
    # ============================================================
    async def list_documents(
        self,
        kb_id: int,
        user_id: Optional[int],
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Document], int]:
        """获取知识库的文档列表"""
        # 权限: 可以访问自己的知识库 + 公开知识库
        result = await self.db.execute(
            select(KnowledgeBase).where(KnowledgeBase.id == kb_id)
        )
        kb = result.scalars().first()
        if kb is None:
            return [], 0

        can_access = (user_id is not None and kb.user_id == user_id) or kb.is_public
        if not can_access:
            return [], 0

        total_result = await self.db.execute(
            select(func.count()).select_from(Document).where(
                Document.knowledge_base_id == kb_id
            )
        )
        total = total_result.scalar()

        docs_result = await self.db.execute(
            select(Document)
            .where(Document.knowledge_base_id == kb_id)
            .order_by(Document.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        docs = docs_result.scalars().all()
        return docs, total

    async def get_document(
        self,
        doc_id: int,
        user_id: Optional[int],
    ) -> Optional[Document]:
        """获取单个文档"""
        result = await self.db.execute(
            select(Document).where(Document.id == doc_id)
        )
        doc = result.scalars().first()
        if doc is None:
            return None

        result = await self.db.execute(
            select(KnowledgeBase).where(
                KnowledgeBase.id == doc.knowledge_base_id
            )
        )
        kb = result.scalars().first()
        if kb is None:
            return None

        can_access = (user_id is not None and kb.user_id == user_id) or kb.is_public
        return doc if can_access else None

    async def get_document_chunks(
        self,
        doc_id: int,
        user_id: Optional[int],
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Chunk], int]:
        """获取文档的分块列表"""
        doc = await self.get_document(doc_id, user_id)
        if doc is None:
            return [], 0

        total_result = await self.db.execute(
            select(func.count()).select_from(Chunk).where(Chunk.document_id == doc_id)
        )
        total = total_result.scalar()

        chunks_result = await self.db.execute(
            select(Chunk)
            .where(Chunk.document_id == doc_id)
            .order_by(Chunk.chunk_index.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        chunks = chunks_result.scalars().all()
        return chunks, total

    # ============================================================
    # 删除
    # ============================================================
    async def delete_document(self, doc_id: int, user_id: int) -> bool:
        """删除文档（仅知识库所有者）"""
        doc = await self._check_document_owner(doc_id, user_id)
        if doc is None:
            return False

        kb_id = doc.knowledge_base_id
        result = await self.db.execute(
            select(KnowledgeBase).where(KnowledgeBase.id == kb_id)
        )
        kb = result.scalars().first()

        # 删除磁盘文件
        try:
            if os.path.isfile(doc.file_path):
                os.remove(doc.file_path)
        except Exception:
            pass

        # 删除 chunks
        chunks_result = await self.db.execute(
            select(Chunk).where(Chunk.document_id == doc_id)
        )
        chunks = chunks_result.scalars().all()
        deleted_chunk_count = len(chunks)
        for chunk in chunks:
            await self.db.delete(chunk)

        # 删除文档
        await self.db.delete(doc)

        # 更新知识库统计
        if kb:
            kb.total_documents = max(0, (kb.total_documents or 0) - 1)
            kb.total_chunks = max(0, (kb.total_chunks or 0) - deleted_chunk_count)

        # 重建该知识库的向量索引（简单实现: 删除后下次使用时重新构建）
        # 因为 chunks 的 vector_index 是全局递增的，所以需要重建
        if self.vector_manager.has_store(kb_id):
            self.vector_manager.delete(kb_id)
            # 重新索引剩余文档的 chunk
            remaining_result = await self.db.execute(
                select(Chunk)
                .where(Chunk.knowledge_base_id == kb_id)
                .order_by(Chunk.id.asc())
            )
            remaining_chunks = remaining_result.scalars().all()
            if remaining_chunks:
                # 重新向量化（这里简化处理：只重建向量索引结构）
                store = self.vector_manager.get_store(kb_id, dim=self.embedding.dim)
                texts = [c.content for c in remaining_chunks]
                vectors = self.embedding.encode(texts)
                # 根据 document_id 反查 filename
                doc_map = {}
                docs_result = await self.db.execute(
                    select(Document).where(
                        Document.knowledge_base_id == kb_id
                    )
                )
                for d in docs_result.scalars().all():
                    doc_map[d.id] = d.filename
                metas = [
                    {
                        "chunk_id": c.id,
                        "document_id": c.document_id,
                        "knowledge_base_id": kb_id,
                        "document_filename": doc_map.get(c.document_id, ""),
                        "content": c.content,
                    }
                    for c in remaining_chunks
                ]
                v_indices = store.add(vectors, metas)
                for c, vi in zip(remaining_chunks, v_indices):
                    c.vector_index = vi
                self.vector_manager.save(kb_id)

        await self.db.commit()
        return True

    async def delete_all_for_kb(self, kb_id: int, user_id: int) -> int:
        """删除知识库下的所有文档"""
        kb = await self._check_kb_owner(kb_id, user_id)
        if kb is None:
            return 0

        docs_result = await self.db.execute(
            select(Document).where(Document.knowledge_base_id == kb_id)
        )
        docs = docs_result.scalars().all()
        count = 0
        for doc in docs:
            if await self.delete_document(doc.id, user_id):
                count += 1

        # 删除向量存储
        if self.vector_manager.has_store(kb_id):
            self.vector_manager.delete(kb_id)

        return count

    # ============================================================
    # 向量搜索
    # ============================================================
    async def search_in_kb(
        self,
        kb_id: int,
        user_id: Optional[int],
        query_text: str,
        top_k: int = 5,
        min_score: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """在知识库中进行语义搜索"""
        # 权限检查
        result = await self.db.execute(
            select(KnowledgeBase).where(KnowledgeBase.id == kb_id)
        )
        kb = result.scalars().first()
        if kb is None:
            return []
        can_access = (user_id is not None and kb.user_id == user_id) or kb.is_public
        if not can_access:
            return []

        # 检查知识库是否有分块
        total_chunks_result = await self.db.execute(
            select(func.count()).select_from(Chunk).where(
                Chunk.knowledge_base_id == kb_id
            )
        )
        total_chunks = total_chunks_result.scalar()
        if total_chunks == 0:
            return []

        # 获取/重建向量索引
        store = self.vector_manager.get_store(kb_id, dim=self.embedding.dim)

        # 如果向量索引还没有数据（可能是从磁盘加载或首次使用），需要确保已有 chunk 被索引
        if store.total() == 0:
            await self._rebuild_vector_index(kb_id)
            store = self.vector_manager.get_store(kb_id, dim=self.embedding.dim)
            if store.total() == 0:
                return []

        # 编码查询
        query_vec = self.embedding.encode_single(query_text)
        if not query_vec:
            return []

        # 搜索
        results = store.search(query_vec, top_k=max(top_k, 1))

        # 组装结果
        final_results = []
        for r in results:
            # store.search 返回 List[Dict]: {"index": int, "score": float, "metadata": Dict}
            vec_idx = r.get("index")
            score = r.get("score", 0.0)
            meta = r.get("metadata") or {}

            if vec_idx is None:
                continue
            if score < min_score:
                continue

            chunk_id = meta.get("chunk_id")
            doc_id = meta.get("document_id")

            if chunk_id is None:
                continue

            chunk_result = await self.db.execute(
                select(Chunk).where(Chunk.id == chunk_id)
            )
            chunk = chunk_result.scalars().first()
            if chunk is None:
                continue
            doc_result = await self.db.execute(
                select(Document).where(Document.id == chunk.document_id)
            )
            doc = doc_result.scalars().first()

            final_results.append({
                "chunk_id": chunk.id,
                "document_id": chunk.document_id,
                "knowledge_base_id": kb_id,
                "content": chunk.content,
                "score": float(score),
                "document_filename": doc.filename if doc else None,
            })

        return final_results

    async def _rebuild_vector_index(self, kb_id: int) -> None:
        """重建某个知识库的向量索引"""
        chunks_result = await self.db.execute(
            select(Chunk)
            .where(Chunk.knowledge_base_id == kb_id)
            .order_by(Chunk.id.asc())
        )
        chunks = chunks_result.scalars().all()
        if not chunks:
            return

        store = self.vector_manager.get_store(kb_id, dim=self.embedding.dim)

        texts = [c.content for c in chunks]
        vectors = self.embedding.encode(texts)

        # 根据 document_id 反查 filename
        doc_ids = set(c.document_id for c in chunks)
        doc_map = {}
        docs_result = await self.db.execute(
            select(Document).where(Document.id.in_(doc_ids))
        )
        for d in docs_result.scalars().all():
            doc_map[d.id] = d.filename

        metas = [
            {
                "chunk_id": c.id,
                "document_id": c.document_id,
                "knowledge_base_id": kb_id,
                "document_filename": doc_map.get(c.document_id, ""),
                "content": c.content,
            }
            for c in chunks
        ]
        v_indices = store.add(vectors, metas)
        for c, vi in zip(chunks, v_indices):
            c.vector_index = vi

        await self.db.commit()
        self.vector_manager.save(kb_id)


__all__ = ["DocumentService"]
```

**逐行解释：**

| 行号 | 代码 | 解释 |
|------|------|------|
| 1-27 | 导入区 | 导入 `os`, `uuid`, `Path` 等标准库；SQLAlchemy `select/delete/func`；`Document`/`DocumentChunk`/`KnowledgeBase` 模型；`DocumentProcessor`/`EmbeddingService`/`VectorStoreManager` 三个处理器 |
| 29-36 | `class DocumentService:` / `__init__` | 构造函数初始化三个懒加载处理器为 `None` |
| 41-60 | `processor` / `embedding` / `vector_manager` 属性 | **懒加载模式**：首次访问时才实例化。`processor` 用默认 `chunk_size=500, chunk_overlap=50`；`embedding` 从 `settings` 读取模型配置；`vector_manager` 依赖 `embedding.dim` 作为默认维度 |
| 65-74 | `_check_kb_owner(kb_id, user_id)` | 权限校验：查询 `KnowledgeBase` 表的 `id` + `user_id` 联合条件 |
| 76-91 | `_check_document_owner(doc_id, user_id)` | 文档权限校验：先查 Document，再通过 `doc.knowledge_base_id` 反查 KnowledgeBase 验证所有权 |
| 98 | `ASYNC_THRESHOLD = 500 * 1024` | 异步处理阈值 500KB，超过此大小的文件走 Celery 异步处理 |
| 100-149 | `prepare_upload(kb_id, user_id, filename, file_content)` | **Celery 前置步骤**：权限检查 → 用 `uuid.uuid4().hex[:8]` 生成安全文件名 → 保存到 `UPLOAD_DIR/kb_{id}/` → 创建 `status="processing"` 的 Document 记录 → 返回 `(Document, file_path)` 供 Celery 任务继续处理 |
| 151-293 | `process_upload(kb_id, user_id, filename, file_content, ...)` | **同步处理全流程（核心方法）**：权限检查 → 保存文件 → 创建 Document 记录 → `flush()` 获取 ID → 提取文本 → 文本过短则 `status="skipped"` → 智能分块（使用 kb 的 `chunk_size`/`chunk_overlap` 配置）→ 向量化 → 写入 Chunk 表 + 向量存储 → 回填 `vector_index` → 保存向量索引 → 更新 KB 统计计数器 → 异常时设置 `status="error"` 并保存错误信息 |
| 298-333 | `list_documents(kb_id, user_id, page, page_size)` | 分页文档列表：权限检查（所有者或公开 KB），先 `count()` 再 `select()`，按 `created_at` 倒序 |
| 335-358 | `get_document(doc_id, user_id)` | 获取单个文档：查 Document → 查 KnowledgeBase → 权限校验 |
| 360-385 | `get_document_chunks(doc_id, user_id, page, page_size)` | 获取文档分块列表：复用 `get_document` 做权限校验，按 `chunk_index` 升序排列 |
| 390-467 | `delete_document(doc_id, user_id)` | **删除文档**：权限校验 → 删除磁盘文件 → 删除所有 Chunk → 删除 Document → 更新 KB 统计计数器 → **向量索引重建**：删除旧向量存储 → 重新编码剩余 chunks → 重建向量索引 |
| 469-488 | `delete_all_for_kb(kb_id, user_id)` | 批量删除：遍历所有文档逐个调用 `delete_document`，最后删除整个向量存储 |
| 493-580 | `search_in_kb(kb_id, user_id, query_text, top_k, min_score)` | **语义搜索**：权限检查 → 确认有分块 → 获取/重建向量存储 → 编码查询文本 → `store.search()` 搜索 → 过滤 `min_score` → 组装结果（含 `chunk_id`, `content`, `score`, `document_filename`） |
| 582-622 | `_rebuild_vector_index(kb_id)` | 向量索引重建：查询所有 chunks → 编码文本 → 构建 metadata 字典（含 `chunk_id`, `document_id`, `document_filename`）→ 写入向量存储 → 回填 `vector_index` |

**关键设计决策：**

1. **懒加载处理器**：`processor`/`embedding`/`vector_manager` 通过 `@property` 实现懒加载，避免 Service 实例化时就加载所有重依赖。
2. **双路径处理**：`prepare_upload`（Celery 异步）和 `process_upload`（同步）共享相同的文件保存逻辑，区别在于 `prepare_upload` 不做文本处理，返回 `(doc, path)` 交给 Celery 任务。
3. **删除后向量索引重建**：由于 FAISS 的 `vector_index` 是全局递增的，删除一个文档后剩余 chunks 的索引会不连续，所以需要完全重建向量索引。
4. **文本大小限制**：`content_text` 截断到 500KB，避免超大文本撑爆内存；文本过短（<10 字符）直接标记 `skipped`。

---

#### 8.5.3 ConversationService — 对话历史管理

**文件：** `backend/app/services/conversation_service.py`（237 行）

**完整代码：**

```python
from __future__ import annotations

"""对话服务 —— 持久化用户的多轮对话历史

说明:
- Conversation: 一次"对话"容器（类似会话）
- ChatMessageRecord: 单条消息（user / assistant / system）
- 为 RAG 提供历史上下文 + 后续检索优化依据
"""

from typing import List, Optional, Dict, Any
from datetime import datetime
import json

from sqlalchemy import select, delete, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger
from app.models.entities.conversation import Conversation, ChatMessageRecord as Message
from app.processors import ChatMessage as LlmChatMessage


class ConversationService:
    """对话历史服务"""

    MAX_MESSAGES_PER_CONVERSATION = 200
    MAX_CONVERSATIONS_PER_USER = 50

    def __init__(self, db: AsyncSession):
        self.db = db

    # ---------- 会话: 创建 / 查询 ----------
    async def create_conversation(
        self,
        user_id: int,
        title: str = "新对话",
        knowledge_base_id: Optional[int] = None,
    ) -> Conversation:
        """创建一个新的对话会话"""
        # 超限清理：删除最旧的
        result = await self.db.execute(
            select(func.count()).select_from(Conversation).where(Conversation.user_id == user_id)
        )
        total = result.scalar()
        if total >= self.MAX_CONVERSATIONS_PER_USER:
            result = await self.db.execute(
                select(Conversation)
                .where(Conversation.user_id == user_id)
                .order_by(Conversation.updated_at.asc())
            )
            oldest = result.scalars().first()
            if oldest:
                await self.db.execute(
                    delete(Message).where(Message.conversation_id == oldest.id)
                )
                await self.db.delete(oldest)
                await self.db.commit()
                logger.info("ConversationService: 清理用户 %d 最旧的会话 %d", user_id, oldest.id)

        conv = Conversation(
            user_id=user_id,
            title=title[:80] or "新对话",
            knowledge_base_id=knowledge_base_id,
        )
        self.db.add(conv)
        await self.db.commit()
        await self.db.refresh(conv)
        return conv

    async def list_conversations(self, user_id: int) -> List[Dict[str, Any]]:
        """列出用户的所有会话（按更新时间倒序）"""
        result = await self.db.execute(
            select(Conversation)
            .where(Conversation.user_id == user_id)
            .order_by(Conversation.updated_at.desc())
        )
        convs = result.scalars().all()
        out: List[Dict[str, Any]] = []
        for c in convs:
            cnt_result = await self.db.execute(
                select(func.count()).select_from(Message).where(Message.conversation_id == c.id)
            )
            msg_count = cnt_result.scalar()
            out.append({
                "id": c.id,
                "title": c.title,
                "knowledge_base_id": c.knowledge_base_id,
                "created_at": c.created_at,
                "updated_at": c.updated_at,
                "message_count": msg_count,
            })
        return out

    async def get_conversation(self, conv_id: int, user_id: Optional[int]) -> Optional[Conversation]:
        """获取单个会话（带所属校验；user_id=None 表示已在外部校验过）"""
        result = await self.db.execute(
            select(Conversation).where(Conversation.id == conv_id)
        )
        conv = result.scalars().first()
        if conv is None:
            return None
        if user_id is not None and conv.user_id != user_id:
            return None
        return conv

    async def rename_conversation(self, conv_id: int, user_id: int, new_title: str) -> Optional[Conversation]:
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return None
        conv.title = (new_title or "")[:80] or "新对话"
        conv.updated_at = datetime.utcnow()
        await self.db.commit()
        await self.db.refresh(conv)
        return conv

    async def delete_conversation(self, conv_id: int, user_id: int) -> bool:
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return False
        await self.db.execute(delete(Message).where(Message.conversation_id == conv.id))
        await self.db.delete(conv)
        await self.db.commit()
        return True

    # ---------- 消息: 追加 / 查询 ----------
    async def append_user_message(self, conv_id: int, content: str, user_id: int,
                          extra: Optional[Dict[str, Any]] = None) -> Optional[Message]:
        """追加一条 user 消息"""
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return None
        msg = await self._append_message(
            conv_id=conv.id, role="user", content=content, extra=extra)
        conv.updated_at = datetime.utcnow()
        cnt_result = await self.db.execute(
            select(func.count()).select_from(Message).where(Message.conversation_id == conv.id)
        )
        msg_count = cnt_result.scalar()
        if msg_count <= 2 and (conv.title in ("新对话", "New Conversation", None, "")):
            conv.title = content[:30]
        await self.db.commit()
        return msg

    async def append_assistant_message(
        self,
        conv_id: int,
        content: str,
        user_id: int,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[Message]:
        """追加一条 assistant 消息"""
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return None
        msg = await self._append_message(conv_id=conv.id, role="assistant",
                                   content=content, extra=extra)
        conv.updated_at = datetime.utcnow()
        await self.db.commit()
        return msg

    async def _append_message(self, conv_id: int, role: str, content: str,
                        extra: Optional[Dict[str, Any]] = None) -> Message:
        msg = Message(
            conversation_id=conv_id,
            role=role,
            content=content,
            retrieved_contexts=json.dumps(extra or {}, ensure_ascii=False) if extra else None,
        )
        self.db.add(msg)

        # 超限：删除最早的超出部分
        cnt_result = await self.db.execute(
            select(func.count()).select_from(Message).where(Message.conversation_id == conv_id)
        )
        total = cnt_result.scalar()
        if total > self.MAX_MESSAGES_PER_CONVERSATION:
            result = await self.db.execute(
                select(Message)
                .where(Message.conversation_id == conv_id)
                .order_by(Message.id.asc())
                .limit(total - self.MAX_MESSAGES_PER_CONVERSATION)
            )
            to_remove = result.scalars().all()
            for m in to_remove:
                await self.db.delete(m)

        await self.db.flush()
        await self.db.commit()
        await self.db.refresh(msg)
        return msg

    async def get_messages(self, conv_id: int, user_id: int,
                    limit: int = 50) -> List[Dict[str, Any]]:
        """获取一个会话的消息列表（最新的在末尾）"""
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return []
        result = await self.db.execute(
            select(Message)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.id.asc())
            .limit(limit)
        )
        msgs = result.scalars().all()
        out: List[Dict[str, Any]] = []
        for m in msgs:
            try:
                meta = json.loads(m.retrieved_contexts) if m.retrieved_contexts else {}
            except Exception:
                meta = {}
            out.append({
                "id": m.id,
                "conversation_id": m.conversation_id,
                "role": m.role,
                "content": m.content,
                "metadata": meta,
                "created_at": m.created_at,
            })
        return out

    async def get_llm_context(
        self,
        conv_id: int,
        user_id: int,
        max_turns: int = 6,
    ) -> List[LlmChatMessage]:
        """获取给 LLM 作为上下文的最近若干轮对话"""
        raw = await self.get_messages(conv_id, user_id, limit=max_turns * 2)
        ctx: List[LlmChatMessage] = []
        for m in raw:
            if m["role"] in ("user", "assistant", "system"):
                ctx.append(LlmChatMessage(role=m["role"], content=m["content"]))
        return ctx[-max_turns * 2:]


__all__ = ["ConversationService"]
```

**逐行解释：**

| 行号 | 代码 | 解释 |
|------|------|------|
| 1-23 | 导入区 | 导入 `json`, `datetime`；SQLAlchemy 异步支持；`Conversation` + `ChatMessageRecord` 模型；`LlmChatMessage` 用于格式化 LLM 上下文 |
| 24-31 | `class ConversationService:` / 常量 | `MAX_MESSAGES_PER_CONVERSATION = 200`（单会话最大消息数），`MAX_CONVERSATIONS_PER_USER = 50`（每用户最大会话数） |
| 34-69 | `create_conversation(user_id, title, knowledge_base_id)` | **创建会话**：先检查用户会话数是否超限 → 超限则删除最旧会话（按 `updated_at` 升序取第一条）→ 级联删除其消息 → 创建新 Conversation（title 截断到 80 字符） |
| 71-93 | `list_conversations(user_id)` | 列出用户所有会话，按 `updated_at` 倒序。对每个会话额外查询 `message_count`，返回字典列表 |
| 95-105 | `get_conversation(conv_id, user_id)` | 获取单个会话：`user_id=None` 时跳过所有权校验（由外部调用者保证），否则校验 `conv.user_id == user_id` |
| 107-115 | `rename_conversation(conv_id, user_id, new_title)` | 重命名：截断 80 字符，更新 `updated_at` 时间戳 |
| 117-124 | `delete_conversation(conv_id, user_id)` | 删除会话：先删所有消息，再删会话本身 |
| 127-143 | `append_user_message(conv_id, content, user_id, extra)` | 追加用户消息：校验所有权 → 调用 `_append_message` → 更新 `updated_at` → **自动标题**：消息数 ≤ 2 且标题为默认值时，用前 30 字符作为标题 |
| 145-160 | `append_assistant_message(conv_id, content, user_id, extra)` | 追加助手消息：与用户消息类似，但不触发自动标题逻辑 |
| 162-191 | `_append_message(conv_id, role, content, extra)` | **核心消息追加**：创建 `Message` 记录（`retrieved_contexts` 用 `json.dumps` 序列化 extra）→ **超限清理**：如果消息总数超过 `MAX_MESSAGES_PER_CONVERSATION`，删除最早的超出部分 |
| 193-220 | `get_messages(conv_id, user_id, limit)` | 获取消息列表：按 `id` 升序（保证时间顺序），限制 `limit` 条。`retrieved_contexts` 反序列化为 JSON |
| 222-234 | `get_llm_context(conv_id, user_id, max_turns)` | **LLM 上下文构建**：取最近 `max_turns * 2` 条消息（每轮 = user + assistant），转换为 `LlmChatMessage` 对象，过滤只保留 `user/assistant/system` 角色 |

**关键设计决策：**

1. **自动标题**：`append_user_message` 中当消息数 ≤ 2 且标题为默认值时，自动用用户第一条消息的前 30 字符作为标题，类似于 ChatGPT 的体验。
2. **超限清理策略**：会话数超限时删除最旧会话（FIFO），消息数超限时删除最早的消息（FIFO）。这是一种简单的"滑动窗口"策略，避免数据无限增长。
3. **`get_llm_context`**：将对话历史转换为 LLM 可用的 `ChatMessage` 列表，是 RAG 多轮对话的核心桥梁。

---

#### 8.5.4 IntegrationService — 外部渠道集成

**文件：** `backend/app/services/integration_service.py`（326 行）

**完整代码：**

```python
from __future__ import annotations

"""外部渠道集成服务 —— 接入 Shopify / 微信 / Slack / 通用 Webhook 等客服场景

核心能力:
  1. 渠道(channel)抽象 —— 每个商家可以配置多个"接入渠道"
     - Shopify: 解析 Shopify Chat / Inbox / API 消息，调用 RAG 后回复
     - GENERIC_HTTP: 通用 HTTP Webhook（任意平台接入）
  2. 入站消息路由 —— 接收外部平台的消息 → 调用 RAG/Agent → 生成回复
  3. 出站消息适配 —— 把 RAG 的回答格式化为各平台需要的响应格式

典型接入流程(Shopify):
  ┌──────────────┐   HTTP POST   ┌──────────────────┐    RAG/Agent    ┌──────────┐
  │  Shopify     │ ─────────────▶│  /integration/   │ ──────────────▶ │知识库/LLM│
  │  客户消息     │   (Webhook)   │  webhook/{token} │                 └──────────┘
  └──────────────┘               └──────────────────┘                        │
                                        │                                     │
                                        ▼                                     │
                               解析 + 提取 query_text                         │
                                        │                                     │
                                        └─────────────────────────────────────┘
                                                                 返回回复
"""

import json
import time
import hashlib
import hmac
from typing import List, Optional, Dict, Any
from datetime import datetime
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger
from app.models.entities.knowledge_base import KnowledgeBase


# ============ 渠道类型枚举 ============

CHANNEL_SHOPIFY = "shopify"
CHANNEL_GENERIC = "generic_http"
CHANNEL_WECHAT = "wechat"
CHANNEL_SLACK = "slack"
CHANNEL_CUSTOM = "custom"

VALID_CHANNELS = {CHANNEL_SHOPIFY, CHANNEL_GENERIC, CHANNEL_WECHAT, CHANNEL_SLACK, CHANNEL_CUSTOM}


# ============ 数据结构 ============

@dataclass
class InboundMessage:
    """统一的入站消息结构（从任意渠道解析后产生）"""
    channel: str                        # 渠道类型
    channel_config_id: Optional[int]    # 渠道配置ID（DB里保存的）
    kb_id: int                          # 目标知识库 ID
    external_user_id: str               # 外部用户标识（Shopify customer_id / openid 等）
    external_conversation_id: Optional[str]  # 外部会话ID（用于多轮）
    query_text: str                     # 客户原始消息文本
    raw_payload: Dict[str, Any]         # 原始请求体（调试用）
    metadata: Dict[str, Any] = None     # 额外上下文

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}


@dataclass
class OutboundReply:
    """统一的回复结构 —— 各渠道 render 成自己的格式"""
    answer_text: str
    sources: List[Dict[str, Any]] = None
    agent_steps: List[Dict[str, Any]] = None
    latency_ms: float = 0.0
    raw_context: Dict[str, Any] = None

    def __post_init__(self):
        if self.sources is None:
            self.sources = []
        if self.agent_steps is None:
            self.agent_steps = []
        if self.raw_context is None:
            self.raw_context = {}


# ============ 主服务类 ============

class IntegrationService:
    """外部渠道集成主服务"""

    # 内置演示用的 secret（生产环境请配置在 settings 中）
    DEFAULT_GENERIC_SECRET = "rag-demo-generic-secret-change-me"

    def __init__(self, db: Optional[AsyncSession] = None):
        self.db = db

    # ---------- 1) 工具: 生成 Webhook Token ----------
    @staticmethod
    def generate_webhook_token(channel: str, kb_id: int, salt: Optional[str] = None) -> str:
        """生成一个不可猜测的 webhook 访问令牌
        格式: {channel}_{kb_id}_{hmac_signature}
        注意: channel 可能包含下划线 (如 generic_http)，所以解析时从右侧拆分
        """
        salt = salt or settings.SECRET_KEY or IntegrationService.DEFAULT_GENERIC_SECRET
        raw = f"{channel}|{kb_id}|{salt}|{int(time.time() / 86400)}"
        sig = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        return f"{channel}_{kb_id}_{sig}"

    @staticmethod
    def verify_webhook_token(token: str) -> Optional[tuple[str, int]]:
        """校验 token，并返回 (channel, kb_id)；失败返回 None"""
        try:
            if not token or "_" not in token:
                return None
            sig_len = 24
            if len(token) <= sig_len + 2:
                return None
            sig = token[-sig_len:]
            rest = token[:-(sig_len + 1)]
            parts = rest.rsplit("_", 1)
            if len(parts) != 2:
                return None
            channel, kb_id_str = parts
            if channel not in VALID_CHANNELS:
                return None
            kb_id = int(kb_id_str)
            # 容灾: 允许多个 salt（含默认 salt）与 today/yesterday 两个 day-key（防止深夜跨天）
            today = int(time.time() / 86400)
            salts = [settings.SECRET_KEY, IntegrationService.DEFAULT_GENERIC_SECRET]
            salts = [s for s in salts if s]
            for salt in salts:
                for day_key in (today, today - 1):
                    raw = f"{channel}|{kb_id}|{salt}|{day_key}"
                    candidate = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
                    if sig == candidate:
                        return channel, kb_id
            return None
        except Exception:
            return None

    # ---------- 2) 通用 HTTP Webhook 入站解析 ----------
    def parse_generic_http(self, payload: Dict[str, Any], kb_id: int) -> Optional[InboundMessage]:
        """解析通用 HTTP webhook。推荐请求体格式:
        {
            "query": "你们支持什么支付方式？",        # 必填
            "user_id": "shopify_customer_12345",      # 建议：外部用户标识
            "conversation_id": "conv_abc",            # 可选：用于多轮上下文
            "metadata": { "shop": "mystore.myshopify.com" }
        }
        为了兼容任意格式，也接受: {"message": "...", "text": "...", "content": "..."}
        """
        if not isinstance(payload, dict):
            return None

        # 宽容地找 query 字段
        query = (
            payload.get("query")
            or payload.get("message")
            or payload.get("text")
            or payload.get("content")
            or payload.get("msg")
            or ""
        )
        if not query or not isinstance(query, str) or not query.strip():
            return None

        return InboundMessage(
            channel=CHANNEL_GENERIC,
            channel_config_id=None,
            kb_id=kb_id,
            external_user_id=str(payload.get("user_id") or payload.get("userId") or "anon"),
            external_conversation_id=payload.get("conversation_id") or payload.get("session_id") or None,
            query_text=query.strip(),
            raw_payload=payload,
            metadata=payload.get("metadata") or {},
        )

    # ---------- 3) Shopify Webhook 入站解析（Chat / App Proxy / 自定义） ----------
    def parse_shopify_webhook(self, payload: Dict[str, Any], headers: Dict[str, str],
                              kb_id: int) -> Optional[InboundMessage]:
        """解析 Shopify 发来的消息。

        Shopify 常见的消息来源(任选其一接入):
          a) Shopify Inbox 自定义 App —— 消息格式随 App 定义
          b) Shopify Storefront App Proxy —— 前端 Liquid 把客户消息 POST 过来
          c) 自建前端使用 Shopify Storefront API

        此函数兼容常用的几种字段名。
        """
        if not isinstance(payload, dict):
            return None

        query = (
            payload.get("query")
            or payload.get("message")
            or payload.get("text")
            or payload.get("content")
            or ""
        )

        # Shopify App Proxy 常见: customer 字段
        customer = payload.get("customer") or {}
        if isinstance(customer, dict):
            user_id = str(customer.get("id") or customer.get("email") or customer.get("phone") or "")
        else:
            user_id = str(payload.get("customer_id") or payload.get("userId") or "")
        if not user_id:
            user_id = headers.get("X-Shopify-Customer-Id") or headers.get("x-shopify-customer-id") or "shopify_anon"

        conv_id = payload.get("conversation_id") or payload.get("session_id") or payload.get("cart_token")

        if not query or not str(query).strip():
            return None

        # 可选: 校验 HMAC（Shopify 官方 Webhook 带 X-Shopify-Hmac-Sha256）
        # 这里只记录 log，不强制失败
        hmac_sig = headers.get("X-Shopify-Hmac-Sha256") or headers.get("x-shopify-hmac-sha256")
        if hmac_sig:
            logger.info("[Integration] Shopify webhook 携带 HMAC=%s (若需严格校验请配置 SHOPIFY_WEBHOOK_SECRET)",
                         hmac_sig[:8] + "...")

        shop_domain = (
            headers.get("X-Shopify-Shop-Domain")
            or headers.get("x-shopify-shop-domain")
            or payload.get("shop_domain")
            or payload.get("shop")
            or ""
        )

        return InboundMessage(
            channel=CHANNEL_SHOPIFY,
            channel_config_id=None,
            kb_id=kb_id,
            external_user_id=user_id,
            external_conversation_id=conv_id,
            query_text=str(query).strip(),
            raw_payload=payload,
            metadata={
                "shop": shop_domain,
                "theme": payload.get("theme") or "",
                "locale": payload.get("locale") or "zh-CN",
            },
        )

    # ---------- 4) 回复格式适配 ----------
    def render_reply_for_channel(self, channel: str, reply: OutboundReply,
                                 compact: bool = False) -> Dict[str, Any]:
        """把统一的 OutboundReply 渲染为不同渠道所需的响应格式"""
        if channel == CHANNEL_GENERIC:
            return self._render_generic(reply, compact)
        elif channel == CHANNEL_SHOPIFY:
            return self._render_shopify(reply, compact)
        else:
            return self._render_generic(reply, compact)

    @staticmethod
    def _render_generic(reply: OutboundReply, compact: bool = False) -> Dict[str, Any]:
        """通用 HTTP 响应"""
        data: Dict[str, Any] = {
            "ok": True,
            "answer": reply.answer_text,
            "latency_ms": round(reply.latency_ms, 1),
        }
        if not compact:
            data["sources"] = reply.sources
            if reply.agent_steps:
                data["agent_steps"] = reply.agent_steps
            if reply.raw_context:
                data["debug"] = {k: v for k, v in list(reply.raw_context.items())[:10]}
        return data

    @staticmethod
    def _render_shopify(reply: OutboundReply, compact: bool = False) -> Dict[str, Any]:
        """Shopify 友好格式 —— 可以直接在 Liquid 模板里渲染

        返回:
          - message_html: 可直接插入 Shopify 主题的 HTML
          - plain: 纯文本版本（fallback）
          - sources_html: 引用来源 HTML 列表
        """
        answer_text = reply.answer_text or "(暂时无法回答您的问题，请稍后再试)"
        # 做最小化 HTML 转义
        import html as _html
        safe_text = _html.escape(answer_text).replace("\n", "<br>")

        sources_html = ""
        if reply.sources and not compact:
            items = []
            seen = set()
            for s in reply.sources:
                name = s.get("document_filename") or s.get("source") or "商家文档"
                if name in seen:
                    continue
                seen.add(name)
                items.append(f"<li>{_html.escape(str(name))}</li>")
            if items:
                sources_html = "<p style='font-size:12px;color:#666;margin-top:12px'><b>参考来源：</b></p><ul style='font-size:12px;color:#666'>" + "".join(items) + "</ul>"

        html_out = f"<div class='rag-customer-service-reply'>{safe_text}{sources_html}</div>"

        data: Dict[str, Any] = {
            "ok": True,
            "plain": answer_text,
            "message_html": html_out,
            "latency_ms": round(reply.latency_ms, 1),
        }
        if not compact:
            data["sources"] = reply.sources
        return data


__all__ = [
    "IntegrationService",
    "InboundMessage",
    "OutboundReply",
    "CHANNEL_SHOPIFY",
    "CHANNEL_GENERIC",
    "CHANNEL_WECHAT",
    "CHANNEL_SLACK",
    "CHANNEL_CUSTOM",
]
```

**逐行解释：**

| 行号 | 代码 | 解释 |
|------|------|------|
| 1-42 | 模块文档字符串 | 用 ASCII 图描述典型接入流程：Shopify → Webhook → 解析 query_text → RAG/Agent → 返回回复 |
| 44-51 | 渠道类型枚举 | 定义 5 种渠道：`shopify`, `generic_http`, `wechat`, `slack`, `custom`，`VALID_CHANNELS` 集合用于校验 |
| 56-71 | `@dataclass InboundMessage` | 统一入站消息结构：`channel`（渠道类型）、`kb_id`（目标知识库）、`external_user_id`（外部用户标识）、`query_text`（客户消息）、`raw_payload`（原始请求体）。`__post_init__` 确保 `metadata` 不为 None |
| 73-89 | `@dataclass OutboundReply` | 统一回复结构：`answer_text`（回答文本）、`sources`（引用来源）、`agent_steps`（Agent 步骤）、`latency_ms`（延迟）。`__post_init__` 初始化默认空列表 |
| 93-100 | `class IntegrationService:` / `__init__` | 构造函数，`db` 可选（`Optional[AsyncSession] = None`），因为 token 生成/校验是静态方法不依赖 DB |
| 103-112 | `generate_webhook_token(channel, kb_id, salt)` | 生成 Webhook 令牌：格式 `{channel}_{kb_id}_{hmac_signature}`。使用 `sha256(channel|kb_id|salt|day_key)` 的 hex 前 24 位作为签名，`day_key` 按天轮换（`int(time.time() / 86400)`） |
| 114-144 | `verify_webhook_token(token)` | 令牌校验：从右侧拆分 24 位签名 → `rsplit("_", 1)` 解析 channel 和 kb_id → 验证 channel 合法性 → **容灾设计**：遍历多个 salt（`SECRET_KEY` + `DEFAULT_GENERIC_SECRET`）和两个 day_key（today/yesterday），防止深夜跨天和配置变更导致校验失败 |
| 147-181 | `parse_generic_http(payload, kb_id)` | 通用 HTTP 解析：**宽容匹配** `query` → `message` → `text` → `content` → `msg` 字段，`external_user_id` 兼容 `user_id`/`userId`，`external_conversation_id` 兼容 `conversation_id`/`session_id`。校验失败返回 None |
| 184-248 | `parse_shopify_webhook(payload, headers, kb_id)` | Shopify 解析：兼容 Inbox/App Proxy/Storefront API 三种消息来源。用户标识从 `customer` 对象（`id`/`email`/`phone`）或 `X-Shopify-Customer-Id` header 提取。`conv_id` 兼容 `cart_token`。可选 HMAC 校验（仅记录日志） |
| 251-259 | `render_reply_for_channel(channel, reply, compact)` | 路由分发：根据 channel 类型调用对应的 `_render_*` 方法 |
| 261-275 | `_render_generic(reply, compact)` | 通用 HTTP 响应：`{"ok": True, "answer": ..., "latency_ms": ...}`。`compact=True` 时省略 sources 和 agent_steps |
| 277-314 | `_render_shopify(reply, compact)` | Shopify 友好格式：HTML 转义 → 换行转 `<br>` → 去重后生成 `<li>` 引用来源 → 包装为 `<div class='rag-customer-service-reply'>`。返回 `plain`（纯文本）和 `message_html`（可直接插入 Liquid 模板） |

**关键设计决策：**

1. **渠道抽象**：`InboundMessage` → `OutboundReply` 是统一的消息模型，新增渠道只需实现 `parse_*` 和 `render_*` 方法。
2. **Token 容灾**：`verify_webhook_token` 同时校验 today 和 yesterday 两个 day_key，防止用户在 23:59 生成的 token 在 00:01 失效。
3. **宽容解析**：`parse_generic_http` 兼容 5 种不同的 query 字段名，降低接入方的适配成本。

---

#### 8.5.5 RAGEvaluator — RAG 评估

**文件：** `backend/app/services/evaluation_service.py`（323 行）

**完整代码：**

```python
"""RAG 评估模块 — RAGEvaluator

设计:
1. 评估 RAG 检索质量: 召回率、准确率、MRR、延迟
2. 评估生成质量: 关键词命中率、答案相关性
3. 支持批量评估, 输出结构化报告
4. 与 RetrievalService 和 LLMService 集成

评估指标:
  - Recall@K:    前 K 个结果中包含正确文档的比例
  - Precision@K: 前 K 个结果中正确文档的占比
  - MRR:         平均倒数排名 (Mean Reciprocal Rank)
  - Latency:     检索/生成延迟 (ms)
  - Keyword Hit: LLM 答案中包含预期关键词的比例

使用:
    evaluator = RAGEvaluator(db)
    report = await evaluator.evaluate(
        kb_id=1,
        test_cases=[
            {"query": "什么是RAG", "expected_keywords": ["检索", "生成"], "expected_doc_ids": [1]},
        ],
    )
"""

from __future__ import annotations

import time
import asyncio
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, field

from app.core.logging import logger
from app.services.retrieval_service import RetrievalService


@dataclass
class TestCase:
    """评估测试用例"""
    query: str
    expected_keywords: List[str] = field(default_factory=list)
    expected_doc_ids: List[int] = field(default_factory=list)
    expected_source: str = ""  # 预期文件名
    description: str = ""


@dataclass
class QueryResult:
    """单条查询评估结果"""
    query: str
    retrieved_chunks: List[Dict[str, Any]] = field(default_factory=list)
    retrieved_doc_ids: List[int] = field(default_factory=list)
    llm_answer: str = ""
    keyword_hits: List[str] = field(default_factory=list)
    keyword_hit_rate: float = 0.0
    recall_at_k: float = 0.0
    precision_at_k: float = 0.0
    mrr: float = 0.0  # Mean Reciprocal Rank
    retrieval_latency_ms: int = 0
    llm_latency_ms: int = 0
    total_latency_ms: int = 0


@dataclass
class EvaluationReport:
    """评估报告"""
    total_queries: int = 0
    successful_queries: int = 0
    failed_queries: int = 0

    # 检索质量
    avg_recall_at_k: float = 0.0
    avg_precision_at_k: float = 0.0
    avg_mrr: float = 0.0
    avg_retrieval_latency_ms: float = 0.0

    # 生成质量
    avg_keyword_hit_rate: float = 0.0
    avg_llm_latency_ms: float = 0.0

    # 总延迟
    avg_total_latency_ms: float = 0.0

    # 详情
    details: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_queries": self.total_queries,
            "successful_queries": self.successful_queries,
            "failed_queries": self.failed_queries,
            "avg_recall_at_k": round(self.avg_recall_at_k, 4),
            "avg_precision_at_k": round(self.avg_precision_at_k, 4),
            "avg_mrr": round(self.avg_mrr, 4),
            "avg_retrieval_latency_ms": round(self.avg_retrieval_latency_ms, 1),
            "avg_keyword_hit_rate": round(self.avg_keyword_hit_rate, 4),
            "avg_llm_latency_ms": round(self.avg_llm_latency_ms, 1),
            "avg_total_latency_ms": round(self.avg_total_latency_ms, 1),
            "details": self.details,
        }

    def summary(self) -> str:
        """生成可读的摘要"""
        lines = [
            f"RAG Evaluation Report",
            f"  Queries: {self.successful_queries}/{self.total_queries} succeeded",
            f"  --- Retrieval Quality ---",
            f"  Recall@K:    {self.avg_recall_at_k:.4f}",
            f"  Precision@K:  {self.avg_precision_at_k:.4f}",
            f"  MRR:          {self.avg_mrr:.4f}",
            f"  Retrieval Latency: {self.avg_retrieval_latency_ms:.1f}ms",
            f"  --- Generation Quality ---",
            f"  Keyword Hit Rate: {self.avg_keyword_hit_rate:.4f}",
            f"  LLM Latency:       {self.avg_llm_latency_ms:.1f}ms",
            f"  Total Latency:     {self.avg_total_latency_ms:.1f}ms",
        ]
        return "\n".join(lines)


class RAGEvaluator:
    """RAG 质量评估器

    评估流程:
    1. 对每个测试用例执行检索
    2. 计算检索质量指标 (Recall, Precision, MRR)
    3. (可选) 调用 LLM 生成回答, 评估关键词命中率
    4. 汇总输出评估报告
    """

    def __init__(self, db, use_llm: bool = False):
        """
        Args:
            db: 异步数据库会话
            use_llm: 是否调用 LLM 生成回答 (默认 False, 仅评估检索)
        """
        self.db = db
        self.use_llm = use_llm
        self.retrieval_service = RetrievalService(db)

    async def evaluate(
        self,
        kb_id: int,
        test_cases: List[TestCase],
        top_k: int = 5,
        user_id: Optional[int] = None,
    ) -> EvaluationReport:
        """执行批量评估

        Args:
            kb_id: 知识库 ID
            test_cases: 测试用例列表
            top_k: 检索返回数量
            user_id: 用户 ID (权限检查)

        Returns:
            评估报告
        """
        report = EvaluationReport(total_queries=len(test_cases))
        all_results: List[QueryResult] = []

        for i, tc in enumerate(test_cases, 1):
            logger.info("Evaluating query %d/%d: %s", i, len(test_cases), tc.query[:50])

            result = await self._evaluate_single(
                kb_id=kb_id,
                test_case=tc,
                top_k=top_k,
                user_id=user_id,
            )
            all_results.append(result)

            if result.retrieved_chunks:
                report.successful_queries += 1
            else:
                report.failed_queries += 1

        # 汇总指标
        successful = [r for r in all_results if r.retrieved_chunks]
        if successful:
            report.avg_recall_at_k = sum(r.recall_at_k for r in successful) / len(successful)
            report.avg_precision_at_k = sum(r.precision_at_k for r in successful) / len(successful)
            report.avg_mrr = sum(r.mrr for r in successful) / len(successful)
            report.avg_retrieval_latency_ms = sum(r.retrieval_latency_ms for r in successful) / len(successful)
            report.avg_keyword_hit_rate = sum(r.keyword_hit_rate for r in successful) / len(successful)
            report.avg_llm_latency_ms = sum(r.llm_latency_ms for r in successful) / len(successful)
            report.avg_total_latency_ms = sum(r.total_latency_ms for r in successful) / len(successful)

        # 详情
        for r in all_results:
            report.details.append({
                "query": r.query,
                "retrieved_count": len(r.retrieved_chunks),
                "retrieved_doc_ids": r.retrieved_doc_ids,
                "keyword_hits": r.keyword_hits,
                "keyword_hit_rate": round(r.keyword_hit_rate, 4),
                "recall_at_k": round(r.recall_at_k, 4),
                "precision_at_k": round(r.precision_at_k, 4),
                "mrr": round(r.mrr, 4),
                "retrieval_latency_ms": r.retrieval_latency_ms,
                "llm_latency_ms": r.llm_latency_ms,
                "total_latency_ms": r.total_latency_ms,
            })

        return report

    async def _evaluate_single(
        self,
        kb_id: int,
        test_case: TestCase,
        top_k: int,
        user_id: Optional[int],
    ) -> QueryResult:
        """评估单个查询"""
        result = QueryResult(query=test_case.query)
        total_start = time.time()

        # 1. 检索
        retrieval_start = time.time()
        try:
            hits = await self.retrieval_service.search(
                kb_id=kb_id,
                query_text=test_case.query,
                user_id=user_id,
                top_k=top_k,
                enable_rerank=True,
            )
        except Exception as e:
            logger.error("Retrieval failed for query '%s': %s", test_case.query[:50], str(e))
            hits = []

        result.retrieval_latency_ms = int((time.time() - retrieval_start) * 1000)

        # 转换结果
        for hit in hits:
            chunk_data = {
                "chunk_id": hit.chunk_id,
                "document_id": hit.document_id,
                "content": hit.content[:200],
                "final_score": hit.final_score,
                "document_filename": hit.document_filename,
            }
            result.retrieved_chunks.append(chunk_data)
            if hit.document_id not in result.retrieved_doc_ids:
                result.retrieved_doc_ids.append(hit.document_id)

        # 2. 计算检索质量指标
        if test_case.expected_doc_ids:
            expected_set = set(test_case.expected_doc_ids)
            retrieved_set = set(result.retrieved_doc_ids)

            # Recall@K: 正确文档被检索到的比例
            if expected_set:
                hits_count = len(expected_set & retrieved_set)
                result.recall_at_k = hits_count / len(expected_set)

            # Precision@K: 检索结果中正确文档的占比
            if retrieved_set:
                result.precision_at_k = len(expected_set & retrieved_set) / len(retrieved_set)

            # MRR: 第一个正确文档的倒数排名
            for rank, doc_id in enumerate(result.retrieved_doc_ids, 1):
                if doc_id in expected_set:
                    result.mrr = 1.0 / rank
                    break

        # 也检查文件名匹配
        if test_case.expected_source:
            for rank, hit in enumerate(hits, 1):
                if test_case.expected_source.lower() in (hit.document_filename or "").lower():
                    if result.mrr == 0:
                        result.mrr = 1.0 / rank
                    result.recall_at_k = max(result.recall_at_k, 1.0)
                    break

        # 3. (可选) LLM 生成 + 关键词命中率
        if self.use_llm and hits:
            llm_start = time.time()
            try:
                from app.processors import LLMService
                from app.processors.llm.llm_service import ChatMessage

                llm = LLMService()
                context = "\n\n".join([hit.content[:500] for hit in hits[:3]])

                messages = [
                    ChatMessage(role="system", content="你是一个知识库问答助手。根据以下检索到的上下文回答用户问题。"),
                    ChatMessage(role="user", content=f"上下文:\n{context}\n\n问题: {test_case.query}"),
                ]

                chat_result = await asyncio.to_thread(llm.chat, messages)
                result.llm_answer = chat_result.content
                result.llm_latency_ms = int((time.time() - llm_start) * 1000)

                # 关键词命中率
                if test_case.expected_keywords:
                    answer_lower = result.llm_answer.lower()
                    hits_kw = [
                        kw for kw in test_case.expected_keywords
                        if kw.lower() in answer_lower
                    ]
                    result.keyword_hits = hits_kw
                    result.keyword_hit_rate = len(hits_kw) / len(test_case.expected_keywords)

            except Exception as e:
                logger.warning("LLM evaluation failed: %s", str(e))
                result.llm_latency_ms = int((time.time() - llm_start) * 1000)

        # 如果不使用 LLM, 仍然评估关键词在检索内容中的命中率
        elif test_case.expected_keywords and hits:
            all_content = " ".join([hit.content for hit in hits]).lower()
            hits_kw = [
                kw for kw in test_case.expected_keywords
                if kw.lower() in all_content
            ]
            result.keyword_hits = hits_kw
            result.keyword_hit_rate = len(hits_kw) / len(test_case.expected_keywords)

        result.total_latency_ms = int((time.time() - total_start) * 1000)

        return result


__all__ = [
    "TestCase",
    "QueryResult",
    "EvaluationReport",
    "RAGEvaluator",
]
```

**逐行解释：**

| 行号 | 代码 | 解释 |
|------|------|------|
| 1-24 | 模块文档字符串 | 描述评估模块的 5 个核心指标：Recall@K、Precision@K、MRR、Latency、Keyword Hit |
| 37-44 | `@dataclass TestCase` | 测试用例数据类：`query`（查询文本）、`expected_keywords`（预期关键词）、`expected_doc_ids`（预期文档 ID）、`expected_source`（预期文件名） |
| 47-62 | `@dataclass QueryResult` | 单条查询评估结果：`retrieved_chunks`（检索结果）、`retrieved_doc_ids`（检索到的文档 ID）、`recall_at_k`、`precision_at_k`、`mrr`、`keyword_hit_rate` 及各级延迟 |
| 64-117 | `@dataclass EvaluationReport` | 评估报告：汇总所有 `QueryResult` 的平均值。`to_dict()` 序列化为字典，`summary()` 生成可读文本摘要 |
| 120-138 | `class RAGEvaluator:` / `__init__` | 构造函数：接收 `db` 和 `use_llm`（默认 False，仅评估检索质量）。内部创建 `RetrievalService` 实例 |
| 140-204 | `evaluate(kb_id, test_cases, top_k, user_id)` | **批量评估主方法**：遍历所有 test_cases → 调用 `_evaluate_single` → 统计 successful/failed → 对 successful 结果求各指标平均值 → 返回 `EvaluationReport` |
| 206-320 | `_evaluate_single(kb_id, test_case, top_k, user_id)` | **单条查询评估（核心）**：1) 调用 `RetrievalService.search()` 执行检索并计时；2) 计算 Recall@K = `|expected ∩ retrieved| / |expected|`；3) 计算 Precision@K = `|expected ∩ retrieved| / |retrieved|`；4) 计算 MRR = `1/rank`（第一个正确文档的排名倒数）；5) 可选：调用 LLM 生成回答，计算关键词命中率；6) 如果不使用 LLM，在检索内容中评估关键词命中率 |

**关键设计决策：**

1. **双模式评估**：`use_llm=False` 时仅评估检索质量（快速），`use_llm=True` 时额外评估生成质量（完整但有延迟）。
2. **MRR 计算**：`1.0 / rank`，rank 从 1 开始。如果第一个结果就是正确文档，MRR = 1.0；如果第 5 个才是，MRR = 0.2。
3. **文件名匹配**：当 `expected_source` 设置时，也检查文件名模糊匹配，命中则 MRR 和 Recall 均为 1.0。
4. **关键词降级**：不调用 LLM 时，在检索内容的拼接文本中评估关键词命中率，作为 LLM 生成的替代方案。

---

#### 8.5.6 PgVectorStore — pgvector 向量存储

**文件：** `backend/app/services/pg_vector_store.py`（658 行）

**完整代码：**

```python
"""PgVectorStore - 基于 PostgreSQL pgvector 扩展的向量存储

替代 FAISS 实现，提供:
1. 向量存储到数据库 (embedding 列)
2. 向量相似度搜索 (pgvector <=> 操作符)
3. 索引管理 (IVF 索引创建和重建)
4. 与 DocumentChunk 模型深度集成

优势:
- 数据一致性: 向量与元数据在同一事务中
- 持久化: 数据库持久化，无文件丢失风险
- 分布式: 支持多实例并发访问
- 扩展性: 支持百万级向量 (IVF 索引)
"""

from __future__ import annotations

import math
import time
from typing import List, Dict, Optional, Any, Tuple

from sqlalchemy import select, update, delete, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.models.entities.document import DocumentChunk


class PgVectorStore:
    """基于 PostgreSQL pgvector 的向量存储"""

    def __init__(self, db: AsyncSession, dim: int = 384):
        """
        初始化 pgvector 存储

        Args:
            db: 数据库会话
            dim: 向量维度 (默认 384，与 EmbeddingService 一致)
        """
        self.db = db
        self.dim = dim
        self._cache: Dict[int, int] = {}  # kb_id -> vector_count
        self._last_refresh: Dict[int, float] = {}

    # ---------- 添加向量 ----------
    async def add_vectors(
        self,
        chunks: List[DocumentChunk],
        embeddings: List[List[float]],
    ) -> bool:
        """
        为文档块添加向量

        Args:
            chunks: 文档块列表
            embeddings: 对应的嵌入向量列表

        Returns:
            是否成功
        """
        if len(chunks) != len(embeddings):
            raise ValueError(f"chunks 数量 ({len(chunks)}) 与 embeddings 数量 ({len(embeddings)}) 不匹配")

        for chunk, embedding in zip(chunks, embeddings):
            if len(embedding) != self.dim:
                raise ValueError(
                    f"向量维度错误: 期望 {self.dim}, 实际 {len(embedding)}"
                )
            
            vector_str = f"[{','.join(str(v) for v in embedding)}]"
            
            await self.db.execute(
                update(DocumentChunk)
                .where(DocumentChunk.id == chunk.id)
                .values(embedding=vector_str)
            )

        await self.db.commit()
        self._invalidate_cache()
        
        logger.info(f"成功为 {len(chunks)} 个文档块添加向量")
        return True

    async def add_vector(
        self,
        chunk_id: int,
        embedding: List[float],
    ) -> bool:
        """
        为单个文档块添加向量

        Args:
            chunk_id: 文档块 ID
            embedding: 嵌入向量

        Returns:
            是否成功
        """
        if len(embedding) != self.dim:
            raise ValueError(
                f"向量维度错误: 期望 {self.dim}, 实际 {len(embedding)}"
            )

        vector_str = f"[{','.join(str(v) for v in embedding)}]"
        
        result = await self.db.execute(
            update(DocumentChunk)
            .where(DocumentChunk.id == chunk_id)
            .values(embedding=vector_str)
        )
        await self.db.commit()
        
        self._invalidate_cache()
        return result.rowcount > 0

    # ---------- 搜索 ----------
    async def search(
        self,
        kb_id: int,
        query_vector: List[float],
        top_k: int = 5,
        min_score: float = 0.0,
        exclude_chunk_ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """
        向量相似度搜索 (余弦距离)

        Args:
            kb_id: 知识库 ID
            query_vector: 查询向量
            top_k: 返回前 K 个结果
            min_score: 最低相似度阈值 (0-1)
            exclude_chunk_ids: 要排除的 chunk ID 列表

        Returns:
            List of dicts: [
                {
                    "chunk_id": int,
                    "document_id": int,
                    "content": str,
                    "metadata": dict,
                    "score": float (0-1, 越大越相似),
                    "distance": float,
                }
            ]
        """
        if len(query_vector) != self.dim:
            raise ValueError(
                f"查询向量维度错误: 期望 {self.dim}, 实际 {len(query_vector)}"
            )

        vector_str = f"[{','.join(str(v) for v in query_vector)}]"
        
        # 构建查询
        distance_expr = DocumentChunk.embedding.cosine_distance(vector_str)
        
        query = select(
            DocumentChunk.id.label("chunk_id"),
            DocumentChunk.document_id,
            DocumentChunk.content,
            DocumentChunk.metadata_,
            distance_expr.label("distance"),
        ).where(
            DocumentChunk.knowledge_base_id == kb_id
        ).where(
            DocumentChunk.embedding.isnot(None)
        )

        # 排除指定 chunk
        if exclude_chunk_ids:
            query = query.where(
                DocumentChunk.id.notin_(exclude_chunk_ids)
            )

        # 排序和限制
        query = query.order_by(distance_expr).limit(top_k * 5)

        result = await self.db.execute(query)
        rows = result.fetchall()

        results = []
        for row in rows:
            distance = float(row.distance) if row.distance else 2.0
            # 余弦距离转换为相似度分数: [0, 2] -> [1, 0]
            score = 1.0 - distance / 2.0
            score = max(0.0, min(1.0, score))
            
            if score < min_score:
                continue

            results.append({
                "chunk_id": row.chunk_id,
                "document_id": row.document_id,
                "content": row.content,
                "metadata": self._parse_metadata(row.metadata_),
                "score": score,
                "distance": distance,
            })

        return results

    async def search_by_l2_distance(
        self,
        kb_id: int,
        query_vector: List[float],
        top_k: int = 5,
        max_distance: float = float("inf"),
    ) -> List[Dict[str, Any]]:
        """
        向量搜索 (L2 距离)

        Args:
            kb_id: 知识库 ID
            query_vector: 查询向量
            top_k: 返回前 K 个结果
            max_distance: 最大 L2 距离

        Returns:
            按 L2 距离排序的结果
        """
        vector_str = f"[{','.join(str(v) for v in query_vector)}]"
        
        distance_expr = DocumentChunk.embedding.l2_distance(vector_str)
        
        query = select(
            DocumentChunk.id.label("chunk_id"),
            DocumentChunk.document_id,
            DocumentChunk.content,
            DocumentChunk.metadata_,
            distance_expr.label("distance"),
        ).where(
            DocumentChunk.knowledge_base_id == kb_id
        ).where(
            DocumentChunk.embedding.isnot(None)
        )

        if max_distance < float("inf"):
            query = query.where(distance_expr <= max_distance)

        query = query.order_by(distance_expr).limit(top_k)

        result = await self.db.execute(query)
        rows = result.fetchall()

        results = []
        for row in rows:
            distance = float(row.distance) if row.distance else float("inf")
            score = 1.0 / (1.0 + distance)
            
            results.append({
                "chunk_id": row.chunk_id,
                "document_id": row.document_id,
                "content": row.content,
                "metadata": self._parse_metadata(row.metadata_),
                "score": score,
                "distance": distance,
            })

        return results

    async def search_by_inner_product(
        self,
        kb_id: int,
        query_vector: List[float],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """
        向量搜索 (内积)
        适用于归一化后的向量 (与余弦距离等价)

        Args:
            kb_id: 知识库 ID
            query_vector: 查询向量
            top_k: 返回前 K 个结果

        Returns:
            按内积排序的结果
        """
        vector_str = f"[{','.join(str(v) for v in query_vector)}]"
        
        inner_expr = DocumentChunk.embedding.max_inner_product(vector_str)
        
        query = select(
            DocumentChunk.id.label("chunk_id"),
            DocumentChunk.document_id,
            DocumentChunk.content,
            DocumentChunk.metadata_,
            inner_expr.label("inner_product"),
        ).where(
            DocumentChunk.knowledge_base_id == kb_id
        ).where(
            DocumentChunk.embedding.isnot(None)
        ).order_by(inner_expr.desc()).limit(top_k)

        result = await self.db.execute(query)
        rows = result.fetchall()

        results = []
        for row in rows:
            ip = float(row.inner_product) if row.inner_product else 0.0
            # 归一化到 [0, 1]
            score = (ip + 1.0) / 2.0
            
            results.append({
                "chunk_id": row.chunk_id,
                "document_id": row.document_id,
                "content": row.content,
                "metadata": self._parse_metadata(row.metadata_),
                "score": score,
                "inner_product": ip,
            })

        return results

    # ---------- 批量操作 ----------
    async def batch_add_vectors(
        self,
        items: List[Tuple[int, List[float]]],
    ) -> int:
        """
        批量添加向量

        Args:
            items: [(chunk_id, embedding), ...]

        Returns:
            成功添加的数量
        """
        count = 0
        for chunk_id, embedding in items:
            try:
                await self.add_vector(chunk_id, embedding)
                count += 1
            except Exception as e:
                logger.error(f"添加向量失败 chunk_id={chunk_id}: {e}")
                continue

        return count

    async def batch_search(
        self,
        kb_id: int,
        query_vectors: List[List[float]],
        top_k: int = 5,
    ) -> List[List[Dict[str, Any]]]:
        """批量向量搜索"""
        return [
            await self.search(kb_id, qv, top_k)
            for qv in query_vectors
        ]

    # ---------- 删除 ----------
    async def remove_vector(self, chunk_id: int) -> bool:
        """
        删除文档块的向量

        Args:
            chunk_id: 文档块 ID

        Returns:
            是否成功
        """
        result = await self.db.execute(
            update(DocumentChunk)
            .where(DocumentChunk.id == chunk_id)
            .values(embedding=None)
        )
        await self.db.commit()
        self._invalidate_cache()
        return result.rowcount > 0

    async def remove_vectors_by_document(
        self, document_id: int
    ) -> int:
        """
        删除文档的所有向量

        Args:
            document_id: 文档 ID

        Returns:
            删除的数量
        """
        result = await self.db.execute(
            update(DocumentChunk)
            .where(DocumentChunk.document_id == document_id)
            .values(embedding=None)
        )
        await self.db.commit()
        self._invalidate_cache()
        return result.rowcount

    # ---------- 查询 ----------
    async def get_vector(self, chunk_id: int) -> Optional[List[float]]:
        """
        获取单个文档块的向量

        Args:
            chunk_id: 文档块 ID

        Returns:
            向量列表或 None
        """
        result = await self.db.execute(
            select(DocumentChunk.embedding)
            .where(DocumentChunk.id == chunk_id)
            .where(DocumentChunk.embedding.isnot(None))
        )
        row = result.first()
        if row and row[0]:
            return self._parse_vector(row[0])
        return None

    async def get_vectors_by_kb(
        self, kb_id: int
    ) -> List[Dict[str, Any]]:
        """
        获取知识库的所有向量

        Args:
            kb_id: 知识库 ID

        Returns:
            List of dicts with chunk_id and embedding
        """
        result = await self.db.execute(
            select(DocumentChunk.id, DocumentChunk.embedding)
            .where(DocumentChunk.knowledge_base_id == kb_id)
            .where(DocumentChunk.embedding.isnot(None))
        )
        rows = result.fetchall()
        
        return [
            {
                "chunk_id": row[0],
                "embedding": self._parse_vector(row[1]),
            }
            for row in rows
        ]

    async def count_vectors(self, kb_id: int) -> int:
        """
        统计知识库中的向量数量

        Args:
            kb_id: 知识库 ID

        Returns:
            向量数量
        """
        # 检查缓存
        if kb_id in self._cache:
            return self._cache[kb_id]

        result = await self.db.execute(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.knowledge_base_id == kb_id)
            .where(DocumentChunk.embedding.isnot(None))
        )
        count = result.scalar() or 0
        
        self._cache[kb_id] = count
        self._last_refresh[kb_id] = time.time()
        
        return count

    async def has_vectors(self, kb_id: int) -> bool:
        """检查知识库是否有向量"""
        return await self.count_vectors(kb_id) > 0

    # ---------- 索引管理 ----------
    async def create_index(
        self,
        kb_id: Optional[int] = None,
        index_type: str = "ivfflat",
        lists: int = 100,
    ) -> Dict[str, Any]:
        """
        为向量列创建索引

        Args:
            kb_id: 知识库 ID (可选，为整个表创建)
            index_type: 索引类型 ('ivfflat', 'hnsw')
            lists: IVF 索引的列表数 (通常设为 sqrt(总向量数))

        Returns:
            操作结果
        """
        try:
            if index_type == "ivfflat":
                # 创建 IVF 索引
                index_name = f"ix_chunks_embedding_ivfflat_{kb_id or 'all'}"
                
                sql = text(f"""
                    CREATE INDEX IF NOT EXISTS {index_name}
                    ON chunks
                    USING ivfflat (embedding vector_cosine_ops)
                    WITH (lists = :lists)
                """)
                await self.db.execute(sql, {"lists": lists})
                
            elif index_type == "hnsw":
                # 创建 HNSW 索引 (pgvector 0.5+)
                index_name = f"ix_chunks_embedding_hnsw_{kb_id or 'all'}"
                
                sql = text(f"""
                    CREATE INDEX IF NOT EXISTS {index_name}
                    ON chunks
                    USING hnsw (embedding vector_cosine_ops)
                """)
                await self.db.execute(sql)
                
            else:
                raise ValueError(f"不支持的索引类型: {index_type}")

            await self.db.commit()
            
            logger.info(f"成功创建 {index_type} 索引: {index_name}")
            return {
                "success": True,
                "index_name": index_name,
                "index_type": index_type,
            }
            
        except Exception as e:
            logger.error(f"创建索引失败: {e}")
            return {
                "success": False,
                "error": str(e),
            }

    async def rebuild_indexes(self) -> Dict[str, Any]:
        """重建所有向量索引"""
        try:
            # 获取现有索引
            sql = text("""
                SELECT indexname FROM pg_indexes
                WHERE tablename = 'chunks'
                AND indexname LIKE 'ix_chunks_embedding%'
            """)
            result = await self.db.execute(sql)
            indexes = [row[0] for row in result.fetchall()]
            
            # 重建索引
            for index_name in indexes:
                await self.db.execute(text(f"REINDEX INDEX {index_name}"))
            
            await self.db.commit()
            
            logger.info(f"成功重建 {len(indexes)} 个索引")
            return {
                "success": True,
                "rebuilt_indexes": indexes,
                "count": len(indexes),
            }
            
        except Exception as e:
            logger.error(f"重建索引失败: {e}")
            return {
                "success": False,
                "error": str(e),
            }

    # ---------- 统计信息 ----------
    async def stats(self, kb_id: Optional[int] = None) -> Dict[str, Any]:
        """
        获取向量存储统计信息

        Args:
            kb_id: 知识库 ID (可选)

        Returns:
            统计信息字典
        """
        query = select(
            func.count(DocumentChunk.id),
            func.sum(
                func.case(
                    (DocumentChunk.embedding.isnot(None), 1),
                    else_=0
                )
            ),
        )
        
        if kb_id is not None:
            query = query.where(DocumentChunk.knowledge_base_id == kb_id)

        result = await self.db.execute(query)
        row = result.first()
        
        total_chunks = int(row[0]) if row[0] else 0
        chunks_with_vectors = int(row[1]) if row[1] else 0
        
        return {
            "total_chunks": total_chunks,
            "chunks_with_vectors": chunks_with_vectors,
            "vector_dimension": self.dim,
            "kb_id": kb_id,
        }

    # ---------- 工具方法 ----------
    def _parse_vector(self, raw: Any) -> Optional[List[float]]:
        """解析数据库中的向量表示"""
        if raw is None:
            return None
        
        if isinstance(raw, str):
            # pgvector 返回的格式: "[0.1,0.2,...]"
            clean = raw.strip("[]")
            values = [float(v.strip()) for v in clean.split(",") if v.strip()]
            return values if values else None
        
        if isinstance(raw, list):
            return [float(v) for v in raw]
        
        return None

    def _parse_metadata(self, raw: Any) -> Dict[str, Any]:
        """解析元数据"""
        if raw is None:
            return {}
        
        import json
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"raw": raw}
        
        return dict(raw) if raw else {}

    def _invalidate_cache(self) -> None:
        """使缓存失效"""
        self._cache.clear()
        self._last_refresh.clear()


# 辅助函数
async def init_pgvector_extension(db: AsyncSession) -> None:
    """
    初始化 pgvector 扩展

    必须在使用 pgvector 之前调用一次。
    通常在应用启动时调用。
    """
    try:
        await db.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await db.commit()
        logger.info("pgvector 扩展已初始化")
    except Exception as e:
        logger.error(f"初始化 pgvector 扩展失败: {e}")
        raise


def create_pg_vector_store(db: AsyncSession, dim: int = 384) -> PgVectorStore:
    """创建 PgVectorStore 实例"""
    return PgVectorStore(db, dim)
```

**逐行解释：**

| 行号 | 代码 | 解释 |
|------|------|------|
| 1-14 | 模块文档字符串 | 描述 pgvector 替代 FAISS 的四大优势：事务一致性、持久化、分布式、扩展性（IVF 索引支持百万级向量） |
| 29-44 | `class PgVectorStore:` / `__init__` | 构造函数：`dim=384`（与 EmbeddingService 一致），`_cache` 字典缓存 kb_id → vector_count，`_last_refresh` 记录缓存时间 |
| 46-82 | `add_vectors(chunks, embeddings)` | 批量添加向量：校验 chunks 与 embeddings 数量一致 → 校验每个向量维度 → 将向量序列化为 `"[0.1,0.2,...]"` 格式 → `UPDATE DocumentChunk SET embedding=...` → 提交 → 失效缓存 |
| 84-114 | `add_vector(chunk_id, embedding)` | 单个添加向量：与 `add_vectors` 逻辑相同，但只处理一个 chunk。返回 `rowcount > 0` 表示是否成功 |
| 117-200 | `search(kb_id, query_vector, top_k, min_score, exclude_chunk_ids)` | **余弦距离搜索（核心）**：序列化查询向量 → 使用 `DocumentChunk.embedding.cosine_distance()` 构建 SQL 表达式 → 过滤 `knowledge_base_id` + 非空 embedding → 可选排除指定 chunk_ids → 按距离升序 → `limit(top_k * 5)`（取 5 倍候选）→ 距离转相似度 `score = 1.0 - distance/2.0` → 过滤 `min_score` |
| 202-259 | `search_by_l2_distance(kb_id, query_vector, top_k, max_distance)` | L2 距离搜索：使用 `embedding.l2_distance()` 操作符，分数计算 `score = 1.0/(1.0+distance)` |
| 261-313 | `search_by_inner_product(kb_id, query_vector, top_k)` | 内积搜索：使用 `embedding.max_inner_product()` 操作符，分数归一化 `score = (ip+1.0)/2.0` |
| 316-350 | `batch_add_vectors` / `batch_search` | 批量操作封装：`batch_add_vectors` 逐个调用 `add_vector` 并计数成功数；`batch_search` 对多个查询向量并行搜索 |
| 353-391 | `remove_vector` / `remove_vectors_by_document` | 删除向量：将 `embedding` 字段设为 `None`（软删除），失效缓存 |
| 394-439 | `get_vector` / `get_vectors_by_kb` | 查询向量：`get_vector` 查单个 chunk 的 embedding 并解析；`get_vectors_by_kb` 查知识库所有向量 |
| 441-470 | `count_vectors` / `has_vectors` | 向量计数：带内存缓存（`_cache`），避免频繁 count 查询 |
| 473-531 | `create_index(kb_id, index_type, lists)` | **索引创建**：支持 IVF（`ivfflat`）和 HNSW 两种索引类型。IVF 使用 `CREATE INDEX ... USING ivfflat (embedding vector_cosine_ops) WITH (lists = ...)`；HNSW 使用 `USING hnsw` |
| 533-563 | `rebuild_indexes()` | 索引重建：从 `pg_indexes` 查询所有 `ix_chunks_embedding%` 索引 → 逐个 `REINDEX INDEX` |
| 566-600 | `stats(kb_id)` | 统计信息：按知识库统计 `total_chunks`（总块数）和 `chunks_with_vectors`（有向量的块数） |
| 603-637 | `_parse_vector` / `_parse_metadata` / `_invalidate_cache` | 工具方法：`_parse_vector` 解析 pgvector 返回的字符串格式 `"[0.1,0.2,...]"` → Python list；`_parse_metadata` 尝试 JSON 解析；`_invalidate_cache` 清空 `_cache` 和 `_last_refresh` |
| 640-658 | `init_pgvector_extension` / `create_pg_vector_store` | 辅助函数：`init_pgvector_extension` 执行 `CREATE EXTENSION IF NOT EXISTS vector`（应用启动时调用）；`create_pg_vector_store` 工厂函数 |

**关键设计决策：**

1. **三种搜索算法**：`search`（余弦距离，默认）、`search_by_l2_distance`（L2 距离）、`search_by_inner_product`（内积，归一化后等价于余弦距离）。三种算法对应 pgvector 的三种操作符：`<=>`（余弦）、`<->`（L2）、`<#>`（内积）。
2. **距离 → 相似度转换**：余弦距离范围 [0, 2]，转换为相似度 `1.0 - distance/2.0`（范围 [0, 1]）；L2 距离范围 [0, ∞)，转换为 `1.0/(1.0+distance)`。
3. **候选扩大**：`search` 方法使用 `limit(top_k * 5)` 取 5 倍候选，在应用层做 `min_score` 过滤后再截断到 top_k，提高召回质量。
4. **向量存储格式**：向量以 pgvector 的字符串格式 `"[0.1,0.2,...]"` 存储在 `DocumentChunk.embedding` 列中，`_parse_vector` 负责解析。

---

## 9. Processors 层

### 9.1 处理器总览

Processors 层是 RAG 的核心引擎，提供文档处理、向量化、LLM 调用、检索存储等底层能力。

| 模块 | 文件 | 核心类/函数 | 职责 |
|------|------|------------|------|
| `__init__.py` | 延迟导入工厂 | `get_llm_service()`、`EmbeddingService`、`VectorStoreManager` | 统一入口，按需导入 |
| document | `document_processor.py` | `DocumentProcessor` | 提取文本 + 调用分块器 |
| document | `document_pipeline.py` | 流水线 | 编排文档处理流程 |
| document | `chunker_factory.py` | `ChunkerFactory` | 按文件类型选择分块策略 |
| document | `markdown_parser.py` | `MarkdownParser` | Markdown 结构化解析 |
| document | `semantic_chunker.py` | `SemanticChunker` | 基于语义相似度的分块 |
| embedding | `embedding_service.py` | `EmbeddingService` | 文本向量化（sentence-transformers + 缓存） |
| llm | `llm_service.py` | `LLMService` | LLM 调用（OpenAI / 本地 / 模拟降级） |
| retrieval | `vector_store.py` | `VectorStoreManager`、`FAISSStore` | FAISS 向量存储 + 内存降级 |
| retrieval | `reranker.py` | `Reranker` | 重排序（Cross-Encoder 或规则） |

### 9.2 延迟导入工厂

```python
# backend/app/processors/__init__.py

# 延迟导入 — 避免在不需要时加载重依赖（如 torch、sentence_transformers）
_llm_service = None
_embedding_service = None

def get_llm_service():
    global _llm_service
    if _llm_service is None:
        from app.processors.llm.llm_service import LLMService
        _llm_service = LLMService()
    return _llm_service

def get_embedding_service():
    global _embedding_service
    if _embedding_service is None:
        from app.processors.embedding.embedding_service import EmbeddingService
        _embedding_service = EmbeddingService()
    return _embedding_service
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| 延迟导入 | `sentence-transformers` 等依赖加载很慢（首次加载模型需要几秒），延迟导入确保只在真正需要时才加载。 |
| 全局单例 | 与 `get_redis()` 相同的懒初始化单例模式。 |

### 9.3 EmbeddingService — 向量化 + 缓存

```python
# backend/app/processors/embedding/embedding_service.py

class EmbeddingService:
    def __init__(self, model_name: str = None, device: str = None):
        self.model_name = model_name or settings.EMBEDDING_MODEL
        self.device = device or settings.EMBEDDING_DEVICE
        self._model = None
        self._cache: Dict[str, List[float]] = {}  # 简单内存缓存

    @property
    def model(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(self.model_name, device=self.device)
        return self._model

    @property
    def dim(self) -> int:
        return self.model.get_sentence_embedding_dimension()

    def encode_single(self, text: str) -> List[float]:
        """编码单个文本，带缓存。"""
        cache_key = hashlib.md5(text.encode()).hexdigest()
        if cache_key in self._cache:
            return self._cache[cache_key]
        vec = self.model.encode(text, normalize_embeddings=True).tolist()
        self._cache[cache_key] = vec
        return vec

    def encode_batch(self, texts: List[str]) -> List[List[float]]:
        """批量编码（更高效），带缓存。"""
        # 先检查缓存，未命中的批量编码
        ...
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `SentenceTransformer` | 使用 `sentence-transformers` 库，支持 100+ 预训练模型。 |
| `normalize_embeddings=True` | 归一化向量，使余弦相似度计算等价于点积，提升检索效率。 |
| `dim` 属性 | 返回向量维度（如 384），供 FAISS 索引创建时使用。 |
| 内存缓存 | 使用 `md5(text)` 作为 key，避免重复编码相同文本。 |

### 9.4 LLMService — 多 Provider 支持

**关键设计：** 支持 OpenAI 兼容 API、本地模型、模拟降级三种模式，通过 `provider_name()` 方法标识当前使用的 Provider。

**模拟降级：** 当 LLM API 不可用时，返回固定的 mock 回答，保证系统可用性。

**流式支持：** `chat_stream()` 方法返回生成器，`yield` 每个 token。

### 9.5 其余 Processor

以下是剩余 Processor 的完整代码与逐行解析。所有模块均遵循**延迟初始化 + 策略模式**的设计原则。

---

#### 9.5.1 DocumentProcessor — 多格式文本提取

**职责：** 统一多格式文件（PDF/TXT/MD/DOCX/HTML/JSON/CSV）的文本提取与智能分块。

**关键设计：**
- 按文件扩展名路由到不同的提取器（`_extract_text_*` 系列方法）
- 每种提取器都有多层降级策略（如 PDF 先试 pypdf → 再试 pdfplumber → 最后回退二进制解析）
- 分块核心逻辑：段落分割 → 句子切分 → 重叠窗口合并

```python
"""Document Processor - 文本提取与智能分块

不依赖大型外部库（如 pdfplumber/python-docx 等），实现基础可用的版本：
- .txt / .md: 直接读取
- .pdf: 使用基本的文本提取（若有库可用则尝试，否则读原始字节）
- 其他格式: 尝试作为纯文本处理
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple


SUPPORTED_EXTENSIONS = {
    ".txt", ".text", ".md", ".markdown",
    ".pdf", ".doc", ".docx", ".rtf",
    ".html", ".htm", ".json", ".csv",
    ".log",
}


class DocumentProcessor:
    """文档处理器 - 负责文本提取和分块"""

    def __init__(self, chunk_size: int = 500, chunk_overlap: int = 50):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    # ============================================================
    # 文件类型检测
    # ============================================================
    @staticmethod
    def detect_file_type(filepath: str) -> str:
        """根据扩展名检测文件类型"""
        ext = Path(filepath).suffix.lower()
        type_map = {
            ".txt": "text",
            ".text": "text",
            ".md": "markdown",
            ".markdown": "markdown",
            ".pdf": "pdf",
            ".doc": "word",
            ".docx": "word",
            ".rtf": "rich_text",
            ".html": "html",
            ".htm": "html",
            ".json": "json",
            ".csv": "csv",
            ".log": "log",
        }
        return type_map.get(ext, "unknown")

    @staticmethod
    def is_supported(filepath: str) -> bool:
        """检查文件是否支持处理"""
        return Path(filepath).suffix.lower() in SUPPORTED_EXTENSIONS

    # ============================================================
    # 文本提取
    # ============================================================
    def extract_text(self, filepath: str, file_type: Optional[str] = None) -> str:
        """从文件中提取纯文本内容"""
        if not os.path.isfile(filepath):
            raise FileNotFoundError("文件不存在: %s" % filepath)

        if file_type is None:
            file_type = self.detect_file_type(filepath)

        if file_type in ("text", "markdown", "log"):
            return self._extract_text_plain(filepath)
        elif file_type == "pdf":
            return self._extract_text_pdf(filepath)
        elif file_type == "word":
            return self._extract_text_word(filepath)
        elif file_type == "html":
            return self._extract_text_html(filepath)
        elif file_type == "json":
            return self._extract_text_json(filepath)
        elif file_type == "csv":
            return self._extract_text_csv(filepath)
        else:
            return self._extract_text_plain(filepath)

    def _extract_text_plain(self, filepath: str) -> str:
        """处理纯文本文件"""
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
        except UnicodeDecodeError:
            with open(filepath, "r", encoding="gbk", errors="ignore") as f:
                content = f.read()
        return self._clean_text(content)

    def _extract_text_pdf(self, filepath: str) -> str:
        """处理 PDF —— 先尝试 pypdf/pdfplumber，否则回退"""
        # 尝试用 pypdf 读取
        try:
            from pypdf import PdfReader
            reader = PdfReader(filepath)
            text_parts = []
            for page in reader.pages:
                try:
                    text = page.extract_text()
                    if text:
                        text_parts.append(text)
                except Exception:
                    continue
            if text_parts:
                return self._clean_text("\n".join(text_parts))
        except Exception:
            pass

        # 尝试 pdfplumber
        try:
            import pdfplumber
            text_parts = []
            with pdfplumber.open(filepath) as pdf:
                for page in pdf.pages:
                    try:
                        text = page.extract_text()
                        if text:
                            text_parts.append(text)
                    except Exception:
                        continue
            if text_parts:
                return self._clean_text("\n".join(text_parts))
        except Exception:
            pass

        # 回退: 从 PDF 中提取可读文本（去除 PDF 二进制标记）
        try:
            with open(filepath, "rb") as f:
                raw = f.read()
            text = raw.decode("utf-8", errors="ignore")
            # 去除 PDF 操作符和二进制标记
            text = re.sub(r"[A-Za-z]+\s*\[.*?\]\s*TJ?", "", text)
            text = re.sub(r"<<.*?>>", "", text, flags=re.DOTALL)
            text = re.sub(r"/[A-Za-z0-9_]+", "", text)
            return self._clean_text(text)
        except Exception:
            return "[PDF 文件 - 无法自动提取文本，请先转换为纯文本格式]"

    def _extract_text_word(self, filepath: str) -> str:
        """处理 Word 文档 —— 先尝试 python-docx，否则回退"""
        try:
            import docx
            doc = docx.Document(filepath)
            text_parts = [paragraph.text for paragraph in doc.paragraphs if paragraph.text.strip()]

            # 读取表格
            for table in doc.tables:
                for row in table.rows:
                    row_text = [cell.text for cell in row.cells if cell.text.strip()]
                    if row_text:
                        text_parts.append(" | ".join(row_text))

            if text_parts:
                return self._clean_text("\n".join(text_parts))
        except Exception:
            pass

        return "[Word 文档 - 请先转换为纯文本格式后再上传]"

    def _extract_text_html(self, filepath: str) -> str:
        """处理 HTML —— 先尝试 BeautifulSoup，否则用正则"""
        try:
            from bs4 import BeautifulSoup
            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                soup = BeautifulSoup(f.read(), "html.parser")
            for script in soup(["script", "style"]):
                script.decompose()
            text = soup.get_text(separator="\n")
            return self._clean_text(text)
        except Exception:
            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            text = re.sub(r"<[^>]+>", " ", content)
            return self._clean_text(text)

    def _extract_text_json(self, filepath: str) -> str:
        """处理 JSON —— 格式化后作为文本"""
        import json
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            return self._clean_text(json.dumps(data, ensure_ascii=False, indent=2))
        except Exception:
            return self._extract_text_plain(filepath)

    def _extract_text_csv(self, filepath: str) -> str:
        """处理 CSV —— 格式化后作为文本"""
        import csv
        try:
            rows = []
            with open(filepath, "r", encoding="utf-8", newline="") as f:
                reader = csv.reader(f)
                for row in reader:
                    if any(cell.strip() for cell in row):
                        rows.append(" | ".join(row))
            return self._clean_text("\n".join(rows))
        except Exception:
            return self._extract_text_plain(filepath)

    def _clean_text(self, text: str) -> str:
        """清理文本 - 去除多余空白、特殊字符等"""
        if not text:
            return ""

        # 统一换行符
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        # 去除控制字符（保留换行、制表符）
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)

        # 合并过多空行（保留段落分隔）
        text = re.sub(r"\n{3,}", "\n\n", text)

        # 去除行尾空格
        text = re.sub(r"[ \t]+\n", "\n", text)

        # 合并空格
        text = re.sub(r" {2,}", " ", text)

        return text.strip()

    # ============================================================
    # 智能分块
    # ============================================================
    def split_chunks(
        self,
        text: str,
        chunk_size: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """智能分块

        策略:
        1. 先按段落分割
        2. 短段落合并，长段落按句子切分
        3. 保留 chunk_overlap 重叠

        返回: [{"index": 0, "content": "...", "char_count": N}, ...]
        """
        size = chunk_size if chunk_size is not None else self.chunk_size
        overlap = chunk_overlap if chunk_overlap is not None else self.chunk_overlap

        if overlap >= size:
            overlap = size // 4

        text = text.strip()
        if not text:
            return []

        paragraphs = self._split_paragraphs(text)
        segments = []

        for para in paragraphs:
            if len(para) <= size:
                segments.append(para)
            else:
                # 长段落按句子切分
                sentences = self._split_sentences(para)
                segments.extend(sentences)

        # 合并为 chunk
        chunks = []
        current_chunk_parts: List[str] = []
        current_length = 0

        for seg in segments:
            seg_len = len(seg)

            if current_length + seg_len + 1 <= size:
                current_chunk_parts.append(seg)
                current_length += seg_len + 1
            else:
                # 保存当前 chunk
                if current_chunk_parts:
                    chunk_text = " ".join(current_chunk_parts).strip()
                    if chunk_text:
                        chunks.append(chunk_text)

                # 处理重叠
                overlap_parts: List[str] = []
                overlap_length = 0
                for p in reversed(current_chunk_parts):
                    if overlap_length + len(p) + 1 <= overlap:
                        overlap_parts.insert(0, p)
                        overlap_length += len(p) + 1
                    else:
                        break

                current_chunk_parts = list(overlap_parts)
                current_length = overlap_length

                if seg_len <= size:
                    current_chunk_parts.append(seg)
                    current_length += seg_len + 1
                else:
                    # 超长句子直接切块
                    sub_parts = self._split_long_text(seg, size, overlap)
                    for sp in sub_parts:
                        chunks.append(sp)
                    current_chunk_parts = []
                    current_length = 0

        # 最后一个 chunk
        if current_chunk_parts:
            chunk_text = " ".join(current_chunk_parts).strip()
            if chunk_text:
                chunks.append(chunk_text)

        result = []
        for idx, content in enumerate(chunks):
            result.append({
                "index": idx,
                "content": content,
                "char_count": len(content),
            })

        return result

    def _split_paragraphs(self, text: str) -> List[str]:
        """按段落分割"""
        raw_paragraphs = re.split(r"\n\s*\n", text)
        paragraphs = []
        for p in raw_paragraphs:
            p = p.strip()
            if p:
                paragraphs.append(p)
        return paragraphs

    def _split_sentences(self, text: str) -> List[str]:
        """按句子分割（中英文混合）"""
        # 按中英文句号/问号/感叹号/分号切分
        parts = re.split(r"(?<=[。！？.!?;；])\s*", text)
        sentences = []
        for p in parts:
            p = p.strip()
            if p:
                sentences.append(p)
        return sentences

    def _split_long_text(self, text: str, size: int, overlap: int) -> List[str]:
        """暴力切分超长文本（备用）"""
        chunks = []
        start = 0
        n = len(text)
        while start < n:
            end = min(start + size, n)
            chunk = text[start:end].strip()
            if chunk:
                chunks.append(chunk)
            start += size - overlap
        return chunks


__all__ = ["DocumentProcessor", "SUPPORTED_EXTENSIONS"]
```

**逐行解释：**

| 行号 | 说明 |
|------|------|
| 1-15 | 模块文档字符串与导入。`__future__` 确保类型注解向前兼容。 |
| 16-21 | `SUPPORTED_EXTENSIONS` 集合，定义项目支持处理的文件扩展名。 |
| 27-29 | `__init__`：设置 `chunk_size`（分块大小）和 `chunk_overlap`（重叠字符数），默认为 500/50。 |
| 34-53 | `detect_file_type()`：静态方法，通过 `Path.suffix` 提取扩展名，映射到类型字符串。如 `.pdf` → `"pdf"`，未知扩展名返回 `"unknown"`。 |
| 55-58 | `is_supported()`：检查扩展名是否在 `SUPPORTED_EXTENSIONS` 中。 |
| 63-84 | `extract_text()`：核心路由方法。先检查文件是否存在，再根据 `file_type` 分发到不同的提取器。`text`/`markdown`/`log` 都走纯文本通道。 |
| 86-94 | `_extract_text_plain()`：纯文本读取。先用 `utf-8` 尝试，失败则回退到 `gbk`（常见中文编码），然后调用 `_clean_text()` 清理。 |
| 96-143 | `_extract_text_pdf()`：**三层降级**。① 尝试 `pypdf.PdfReader` 逐页提取；② 若失败，尝试 `pdfplumber`；③ 都不行则回退到二进制读取 + 正则去噪（去除 PDF 操作符如 `TJ`、`<<...>>` 等）。最后兜底返回提示信息。 |
| 145-164 | `_extract_text_word()`：先尝试 `python-docx` 读取段落和表格，表格用 `|` 拼接。失败则返回提示信息。 |
| 166-180 | `_extract_text_html()`：先尝试 `BeautifulSoup` 解析并移除 `<script>`/`<style>` 标签，失败则用正则 `<[^>]+>` 去除标签。 |
| 182-190 | `_extract_text_json()`：用 `json.load` 解析后 `json.dumps` 格式化输出，失败则回退纯文本。 |
| 192-204 | `_extract_text_csv()`：用 `csv.reader` 逐行读取，单元格用 `|` 拼接，失败回退纯文本。 |
| 206-226 | `_clean_text()`：统一换行符为 `\n`，去除控制字符，合并多余空行（保留最多 2 个连续换行），去除行尾空格，合并多空格，最后 `strip()`。 |
| 231-323 | `split_chunks()`：**分块核心算法**。① 先按段落分割；② 短段落直接保留，长段落按句子切分；③ 逐段累加，当累计长度超过 `size` 时输出一个 chunk；④ 从上一个 chunk 的末尾取 `overlap` 个字符作为下一个 chunk 的开头；⑤ 超长句子调用 `_split_long_text()` 暴力切分。 |
| 325-333 | `_split_paragraphs()`：用 `\n\s*\n`（空行）分割段落，过滤空段落。 |
| 335-344 | `_split_sentences()`：用正则 `(?<=[。！？.!?;；])` 在中英文标点后切分，保留标点符号。 |
| 346-357 | `_split_long_text()`：暴力定长切分，每 `size` 个字符一块，相邻块有 `overlap` 重叠。作为最后兜底。 |

---

#### 9.5.2 DocumentPipeline — 纯逻辑文档处理流水线

**职责：** 将「文件 → 文本提取 → 分块 → 向量化 → 入库」整合成一条纯逻辑链，不依赖数据库/SQLAlchemy。

**关键设计：**
- 支持三种入口：`process_file()`（磁盘文件）、`process_text()`（内存文本）、`process_bytes()`（API 上传字节）
- 分块失败时自动回退到字符级切分
- 空文本/过短文本直接跳过，返回 `status="skipped"`
- 向量化失败时返回 `status="error"` 并保留 chunks 供调试

```python
"""纯逻辑层文档处理 Pipeline

不依赖数据库 / SQLAlchemy，将"文件 → 文本 → chunks → 向量存储"整合成一条纯逻辑链，
便于单元测试与独立部署。

**pipeline 流程:**
 1. FileInput    → extract_text() → 纯文本
 2. 纯文本 → split_chunks() → List[chunk_dict]
 3. List[chunk_dict] → encode_chunks() → List[vector]
 4. List[vector] → store.add() → 向量索引

**返回的 ProcessedDocument 对象:**
  - 包含原始文件名、文件类型、字符数、chunks 列表
  - chunks 中包含: index/content/char_count/vector_index 等信息
  - 可直接作为"知识库文档"的处理结果

**使用场景:**
  1. 单元测试: 直接调用 pipeline 验证"文件→向量"全链路
  2. 轻量部署: 不使用数据库的场景（纯文件系统 + 向量存储）
  3. 调试: 查看某个文件被如何分块、向量索引建立情况
"""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple, Union

from .document_processor import DocumentProcessor
from .semantic_chunker import SemanticChunker
from ..embedding.embedding_service import EmbeddingService
from ..retrieval.vector_store import VectorStoreManager


# ============================================================
# 数据结构
# ============================================================

@dataclass
class DocumentChunk:
    """单个分块的处理结果"""
    index: int
    content: str
    char_count: int
    vector_index: int = -1  # 在向量存储中的索引（add 成功后更新）
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "content": self.content,
            "char_count": self.char_count,
            "vector_index": self.vector_index,
            "meta": self.meta,
        }


@dataclass
class ProcessedDocument:
    """完整文档的处理结果"""
    document_id: str                    # 处理时生成的唯一 ID
    filename: str
    file_type: str
    file_size: int
    total_chars: int
    total_chunks: int
    chunks: List[DocumentChunk] = field(default_factory=list)
    processing_time_ms: float = 0.0
    status: str = "processed"          # processed / skipped / error
    error_message: str = ""

    @property
    def success(self) -> bool:
        return self.status == "processed"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "document_id": self.document_id,
            "filename": self.filename,
            "file_type": self.file_type,
            "file_size": self.file_size,
            "total_chars": self.total_chars,
            "total_chunks": self.total_chunks,
            "chunks": [c.to_dict() for c in self.chunks],
            "processing_time_ms": round(self.processing_time_ms, 2),
            "status": self.status,
            "success": self.success,
            "error_message": self.error_message,
        }


# ============================================================
# 主 Pipeline
# ============================================================

class DocumentPipeline:
    """纯逻辑层的文档处理 pipeline

    示例:
        from app.processors import DocumentPipeline, EmbeddingService, VectorStoreManager

        # 最简用法
        pipeline = DocumentPipeline(vector_store_dir="./data/vector_stores")
        result = pipeline.process_file(
            kb_id=1,
            file_path="./docs/readme.md",
        )
        print("处理完成: %d chunks, 耗时 %.1fms" % (
            result.total_chunks, result.processing_time_ms
        ))

        # 自定义参数
        pipeline = DocumentPipeline(
            vector_store_dir="./data/vector_stores",
            chunk_size=600,
            chunk_overlap=80,
            embedding=EmbeddingService(),
        )

        # 直接处理内存中的文本（不需要文件）
        result = pipeline.process_text(
            kb_id=1,
            text="..." ,
            filename="in-memory.txt",
        )
    """

    def __init__(
        self,
        vector_store_dir: Optional[str] = None,
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        min_chunk_chars: int = 100,
        embedding: Optional[EmbeddingService] = None,
        processor: Optional[DocumentProcessor] = None,
        chunker: Optional[SemanticChunker] = None,
    ):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.min_chunk_chars = min_chunk_chars

        self.processor = processor or DocumentProcessor(
            chunk_size=chunk_size, chunk_overlap=chunk_overlap
        )
        self.chunker = chunker or SemanticChunker(
            max_chars=chunk_size, min_chars=min_chunk_chars, overlap=chunk_overlap
        )
        self.embedding = embedding or EmbeddingService()
        if vector_store_dir is None:
            from app.core.config import settings
            vector_store_dir = settings.VECTOR_STORE_DIR
        self.vector_store_dir = vector_store_dir
        self.vector_manager = VectorStoreManager(vector_store_dir)

    # ---------- 便捷入口: process(filename, text) —— 最简化用法 ----------

    def process(self, filename: str, text: str, kb_id: int = 0) -> ProcessedDocument:
        """最简便捷入口：给定文件名和文本内容，处理后返回 ProcessedDocument。"""
        return self.process_text(
            kb_id=kb_id,
            text=text,
            filename=filename,
        )

    # ---------- 文件路径入口 ----------

    def process_file(
        self,
        kb_id: int,
        file_path: Union[str, Path],
        file_type: Optional[str] = None,
        *,
        skip_vectorize: bool = False,
    ) -> ProcessedDocument:
        """处理单个文件（从磁盘读取）

        Args:
            kb_id: 知识库 ID（用于向量存储的命名空间）
            file_path: 文件路径
            file_type: 可选，强制指定文件类型（如 "markdown"）
            skip_vectorize: 是否跳过向量化（仅做解析+分块，调试用）
        """
        t0 = time.perf_counter()

        fpath = str(file_path)
        filename = os.path.basename(fpath)

        if not os.path.isfile(fpath):
            return self._make_error(
                filename, "unknown", 0, "文件不存在: %s" % fpath, t0
            )

        try:
            file_size = os.path.getsize(fpath)
            ft = file_type or self.processor.detect_file_type(fpath)
            text = self.processor.extract_text(fpath, ft)
        except Exception as e:
            return self._make_error(
                filename, "unknown", 0, "文本提取失败: %s" % str(e), t0
            )

        return self._process_text_core(
            kb_id=kb_id,
            text=text,
            filename=filename,
            file_type=ft,
            file_size=file_size,
            skip_vectorize=skip_vectorize,
            start_time=t0,
        )

    # ---------- 内存文本入口 ----------

    def process_text(
        self,
        kb_id: int,
        text: str,
        filename: str = "in-memory.txt",
        file_type: str = "text",
        *,
        skip_vectorize: bool = False,
    ) -> ProcessedDocument:
        """处理内存中的文本（无需磁盘文件）"""
        return self._process_text_core(
            kb_id=kb_id,
            text=text,
            filename=filename,
            file_type=file_type,
            file_size=len(text.encode("utf-8", errors="ignore")),
            skip_vectorize=skip_vectorize,
            start_time=time.perf_counter(),
        )

    # ---------- 字节内容入口 ----------

    def process_bytes(
        self,
        kb_id: int,
        content: bytes,
        filename: str,
        file_type: Optional[str] = None,
        *,
        skip_vectorize: bool = False,
        tmp_dir: Optional[str] = None,
    ) -> ProcessedDocument:
        """处理文件字节内容（API 上传场景）

        会写入临时文件后交给 extract_text，再删除临时文件。
        """
        tmp_path = None
        try:
            tmp = tmp_dir or "./tmp_uploads"
            os.makedirs(tmp, exist_ok=True)
            tmp_path = os.path.join(tmp, "%s_%s" % (uuid.uuid4().hex[:8], filename))
            with open(tmp_path, "wb") as f:
                f.write(content)

            result = self.process_file(
                kb_id=kb_id,
                file_path=tmp_path,
                file_type=file_type,
                skip_vectorize=skip_vectorize,
            )
            # 修正文件名（去掉 uuid 前缀）
            result.filename = filename
            return result
        finally:
            if tmp_path and os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    # ---------- 核心处理逻辑 ----------

    def _process_text_core(
        self,
        kb_id: int,
        text: str,
        filename: str,
        file_type: str,
        file_size: int,
        skip_vectorize: bool,
        start_time: float,
    ) -> ProcessedDocument:
        """核心: 文本 → 分块 → 向量化 → 入库"""
        doc_id = "doc_%s" % uuid.uuid4().hex[:12]

        # 空文本 → 跳过
        if not text or len(text.strip()) < 10:
            return ProcessedDocument(
                document_id=doc_id,
                filename=filename,
                file_type=file_type,
                file_size=file_size,
                total_chars=len(text),
                total_chunks=0,
                chunks=[],
                processing_time_ms=(time.perf_counter() - start_time) * 1000,
                status="skipped",
                error_message="文本过短或为空",
            )

        # --- 分块（语义感知）---
        try:
            raw_chunks = self.chunker.split_text(text)
        except Exception as e:
            # 语义分块失败 → 回退到字符级切分
            raw_chunks = self._fallback_split(text)

        # 过滤太短的 chunk
        filtered_chunks = [
            c for c in raw_chunks
            if c.get("char_count", 0) >= self.min_chunk_chars
        ]
        if not filtered_chunks and raw_chunks:
            # 如果所有 chunk 都太小，但整体又有内容，直接取第一块
            filtered_chunks = raw_chunks[:1]

        chunks: List[DocumentChunk] = []
        for i, c in enumerate(filtered_chunks):
            dc = DocumentChunk(
                index=i,
                content=c["content"],
                char_count=c.get("char_count", len(c["content"])),
                meta={"language": c.get("language"), "is_code": c.get("is_code", False)},
            )
            chunks.append(dc)

        # --- 向量化 + 入库 ---
        if not skip_vectorize and chunks:
            try:
                store = self.vector_manager.get_store(kb_id, dim=self.embedding.dim)
                texts = [c.content for c in chunks]
                vectors = self.embedding.encode(texts)

                metas = [
                    {
                        "document_id": doc_id,
                        "chunk_index": c.index,
                        "filename": filename,
                        "file_type": file_type,
                    }
                    for c in chunks
                ]
                vector_indices = store.add(vectors, metas)
                for c, vi in zip(chunks, vector_indices):
                    c.vector_index = vi
                self.vector_manager.save(kb_id)
            except Exception as e:
                return ProcessedDocument(
                    document_id=doc_id,
                    filename=filename,
                    file_type=file_type,
                    file_size=file_size,
                    total_chars=len(text),
                    total_chunks=0,
                    chunks=chunks,
                    processing_time_ms=(time.perf_counter() - start_time) * 1000,
                    status="error",
                    error_message="向量化/入库失败: %s" % str(e),
                )

        return ProcessedDocument(
            document_id=doc_id,
            filename=filename,
            file_type=file_type,
            file_size=file_size,
            total_chars=len(text),
            total_chunks=len(chunks),
            chunks=chunks,
            processing_time_ms=(time.perf_counter() - start_time) * 1000,
            status="processed",
        )

    # ---------- 回退: 字符级切分 ----------

    def _fallback_split(self, text: str) -> List[Dict[str, Any]]:
        """字符级切分（SemanticChunker 失败时的回退）"""
        chunks: List[Dict[str, Any]] = []
        start = 0
        n = len(text)
        idx = 0
        while start < n:
            end = min(start + self.chunk_size, n)
            # 尝试在空格/换行处对齐
            if end < n and text[end] not in " \n。！？.!?":
                # 向前 50 字符内找一个标点
                align_end = min(n, end + 50)
                for pos in range(end, align_end):
                    if text[pos] in " \n。！？.!?;；":
                        end = pos + 1
                        break
            content = text[start:end].strip()
            if content:
                chunks.append({"index": idx, "content": content, "char_count": len(content)})
                idx += 1
            start = end - self.chunk_overlap
        return chunks

    # ---------- 错误构造 ----------

    @staticmethod
    def _make_error(
        filename: str, file_type: str, file_size: int, error: str, start_time: float,
    ) -> ProcessedDocument:
        return ProcessedDocument(
            document_id="doc_error_%s" % uuid.uuid4().hex[:8],
            filename=filename,
            file_type=file_type,
            file_size=file_size,
            total_chars=0,
            total_chunks=0,
            chunks=[],
            processing_time_ms=(time.perf_counter() - start_time) * 1000,
            status="error",
            error_message=error,
        )

    # ---------- 便捷: 批量处理 ----------

    def process_batch(
        self,
        kb_id: int,
        file_paths: List[Union[str, Path]],
    ) -> List[ProcessedDocument]:
        """批量处理多个文件"""
        return [self.process_file(kb_id, p) for p in file_paths]


# ============================================================
# 导出
# ============================================================

__all__ = [
    "DocumentChunk",
    "ProcessedDocument",
    "DocumentPipeline",
]
```

**逐行解释：**

| 行号 | 说明 |
|------|------|
| 1-21 | 模块文档：明确 pipeline 的四步流程（提取→分块→编码→入库），说明三种使用场景（单元测试/轻量部署/调试）。 |
| 22-34 | 导入依赖：`DocumentProcessor`、`SemanticChunker`、`EmbeddingService`、`VectorStoreManager`。全部使用相对导入。 |
| 41-57 | `DocumentChunk` 数据类：单个分块的结果。`vector_index=-1` 表示尚未入库，入库成功后由 `store.add()` 返回值更新。 |
| 60-91 | `ProcessedDocument` 数据类：完整文档处理结果。包含 `success` 属性（`status == "processed"`）、`to_dict()` 序列化方法。 |
| 98-155 | `DocumentPipeline.__init__()`：注入/创建默认的 processor、chunker、embedding、vector_manager。`vector_store_dir` 若未指定则从 `settings` 读取。 |
| 159-165 | `process()`：最简便捷入口，直接接受 `(filename, text, kb_id)` 三参数。 |
| 169-212 | `process_file()`：从磁盘读取文件。检查文件存在性 → 获取文件大小 → 提取文本 → 调用 `_process_text_core()`。异常时返回 `_make_error()`。 |
| 216-234 | `process_text()`：处理内存中的文本，文件大小通过 `len(text.encode("utf-8"))` 估算。 |
| 238-274 | `process_bytes()`：API 上传场景。将字节写入临时文件 → 调用 `process_file()` → 删除临时文件 → 修正文件名。`finally` 确保临时文件一定被清理。 |
| 278-376 | `_process_text_core()`：**核心流程**。① 生成 `doc_id`；② 文本过短（<10 字符）→ 返回 `skipped`；③ 调用 `SemanticChunker.split_text()` 分块，失败则回退 `_fallback_split()`；④ 过滤过短 chunk；⑤ 调用 `embedding.encode()` 批量向量化；⑥ `store.add()` 入库并更新 `vector_index`；⑦ `save()` 持久化；⑧ 向量化失败返回 `error` 状态。 |
| 380-401 | `_fallback_split()`：字符级回退切分。按 `chunk_size` 定长切分，但尝试在标点/空格处对齐（向前搜索 50 字符），并保留 `chunk_overlap`。 |
| 405-420 | `_make_error()`：构造错误状态的 `ProcessedDocument`，`document_id` 前缀为 `doc_error_`。 |
| 424-430 | `process_batch()`：批量处理，对每个文件路径循环调用 `process_file()`。 |

---

#### 9.5.3 ChunkerFactory — 多策略分块器工厂

**职责：** 提供三种分块策略（递归字符分块、语义感知分块、Markdown 结构分块）的统一工厂接口，并支持自动检测文本特征推荐最佳策略。

**关键设计：**
- `RecursiveCharacterChunker`：按分隔符优先级递归切分（`\n\n` → `\n` → `。` → `.` → `;` → 空格）
- `MarkdownStructureChunker`：按标题层级分组，保留代码块/表格完整性，非 MD 文本自动降级到语义分块
- `SemanticChunkerAdapter`：包装现有 `SemanticChunker`，统一 `ChunkResult` 接口
- `ChunkerFactory.create()`：工厂方法，根据 `strategy` 参数创建对应分块器
- `ChunkerFactory.detect_strategy()`：自动检测，≥2 个 MD 特征 → `markdown`，≥3 个段落 → `semantic`，否则 `recursive`

```python
"""多策略分块器 — ChunkerFactory

设计:
1. 统一接口: 所有分块器实现 split(text) -> List[Chunk]
2. 三种分块策略:
   - recursive: 递归字符分块 (适合纯文本, 按 \n\n → \n → 。→ . → 空格递归切分)
   - semantic:  语义感知分块 (复用 SemanticChunker, 保持 Markdown 结构)
   - markdown:  Markdown 结构分块 (按标题层级分块, 保留代码块/表格完整性)
3. 工厂模式: ChunkerFactory.create(strategy, **kwargs)
4. 自动检测: detect_strategy(text) 根据文本特征推荐分块策略

策略对比:
  | 策略 | 适合场景 | 优点 | 缺点 |
  |------|---------|------|------|
  | recursive | 纯文本/日志 | 简单高效 | 可能断句 |
  | semantic | 混合文档 | 保持结构 | 复杂度较高 |
  | markdown | MD 文档 | 完美保留结构 | 仅适合 MD |
"""

from __future__ import annotations

import re
from typing import List, Dict, Any, Optional

# Protocol: Python 3.8+ 内置 typing.Protocol，Py3.7 走 typing_extensions 兼容
try:
    from typing import Protocol
except ImportError:  # pragma: no cover - Py3.7 环境
    from typing_extensions import Protocol  # type: ignore

from app.core.logging import logger
from .semantic_chunker import SemanticChunker
from .markdown_parser import MarkdownParser, parse_markdown


class ChunkResult:
    """分块结果"""

    def __init__(
        self,
        content: str,
        index: int = 0,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        self.content = content
        self.index = index
        self.metadata = metadata or {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content": self.content,
            "index": self.index,
            "char_count": len(self.content),
            "metadata": self.metadata,
        }

    def __repr__(self):
        return f"ChunkResult(index={self.index}, chars={len(self.content)})"


class BaseChunker(Protocol):
    """分块器接口"""

    def split(self, text: str) -> List[ChunkResult]:
        """将文本分块"""
        ...


# ============================================================
#  递归字符分块器
# ============================================================

class RecursiveCharacterChunker:
    """递归字符分块器

    按分隔符优先级递归切分:
    1. \n\n (段落)
    2. \n (行)
    3. 。(中文句号)
    4. . (英文句号)
    5. ; (分号)
    6. 空格

    每次切分后检查 chunk 大小, 超过 max_size 则递归切分更小的单元。
    相邻 chunk 有 overlap 个字符的重叠。
    """

    DEFAULT_SEPARATORS = ["\n\n", "\n", "。", ".", "!", "?", ";", "；", " ", ""]

    def __init__(
        self,
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        separators: Optional[List[str]] = None,
    ):
        self.chunk_size = max(chunk_size, 50)
        self.chunk_overlap = min(chunk_overlap, self.chunk_size // 4)
        self.separators = separators or self.DEFAULT_SEPARATORS

    def split(self, text: str) -> List[ChunkResult]:
        """递归字符分块"""
        if not text or not text.strip():
            return []

        chunks_raw = self._recursive_split(text, self.separators)

        # 合并过小的 chunk
        merged = self._merge_small_chunks(chunks_raw)

        # 添加 overlap
        if self.chunk_overlap > 0:
            merged = self._add_overlap(merged)

        # 转为 ChunkResult
        results = []
        for i, content in enumerate(merged):
            results.append(ChunkResult(
                content=content.strip(),
                index=i,
                metadata={"strategy": "recursive"},
            ))

        return results

    def _recursive_split(
        self,
        text: str,
        separators: List[str],
    ) -> List[str]:
        """递归切分文本"""
        if len(text) <= self.chunk_size:
            return [text]

        if not separators:
            # 没有分隔符了, 强制按长度切
            return [
                text[i:i + self.chunk_size]
                for i in range(0, len(text), self.chunk_size)
            ]

        sep = separators[0]
        remaining_seps = separators[1:]

        if sep:
            parts = text.split(sep)
        else:
            parts = [text]

        # 重新组合, 每个 part 不超过 chunk_size
        result = []
        current = ""
        for part in parts:
            if len(current) + len(sep) + len(part) <= self.chunk_size:
                current = current + sep + part if current else part
            else:
                if current:
                    result.append(current)
                if len(part) > self.chunk_size:
                    # 递归用更小的分隔符
                    sub_parts = self._recursive_split(part, remaining_seps)
                    result.extend(sub_parts)
                    current = ""
                else:
                    current = part
        if current:
            result.append(current)

        return result

    def _merge_small_chunks(
        self,
        chunks: List[str],
        min_size: int = 50,
    ) -> List[str]:
        """合并过小的 chunk"""
        if not chunks:
            return []

        merged = []
        current = ""

        for chunk in chunks:
            if len(current) + len(chunk) <= self.chunk_size:
                current = current + " " + chunk if current else chunk
            else:
                if current and len(current) < min_size and merged:
                    # 当前 chunk 太小, 合并到上一个
                    merged[-1] = merged[-1] + " " + current
                elif current:
                    merged.append(current)
                current = chunk

        if current:
            if len(current) < min_size and merged:
                merged[-1] = merged[-1] + " " + current
            else:
                merged.append(current)

        return merged

    def _add_overlap(self, chunks: List[str]) -> List[str]:
        """为相邻 chunk 添加重叠"""
        if len(chunks) <= 1:
            return chunks

        result = [chunks[0]]
        for i in range(1, len(chunks)):
            prev_tail = chunks[i - 1][-self.chunk_overlap:] if chunks[i - 1] else ""
            result.append(prev_tail + chunks[i])

        return result


# ============================================================
#  Markdown 结构分块器
# ============================================================

class MarkdownStructureChunker:
    """Markdown 结构分块器

    按 Markdown 标题层级分块, 保留代码块和表格完整性。
    每个分块对应一个标题及其下属内容。
    """

    def __init__(
        self,
        chunk_size: int = 500,
        max_heading_level: int = 3,
    ):
        self.chunk_size = max(chunk_size, 100)
        self.max_heading_level = max_heading_level
        self._md_parser = MarkdownParser()
        self._fallback = SemanticChunker(
            max_chars=chunk_size,
            min_chars=50,
            overlap=30,
        )

    def split(self, text: str) -> List[ChunkResult]:
        """Markdown 结构分块"""
        if not text or not text.strip():
            return []

        # 检测是否为 Markdown
        if not self._is_markdown(text):
            # 降级到语义分块
            logger.debug("Text is not Markdown, falling back to semantic chunker")
            return self._fallback_split(text)

        # 解析 Markdown 结构
        parsed = parse_markdown(text)

        if parsed.total_blocks == 0:
            return self._fallback_split(text)

        # 按标题分组
        sections = self._group_by_heading(parsed)

        # 转为 ChunkResult
        results = []
        for i, section in enumerate(sections):
            content = section["content"].strip()
            if not content:
                continue

            # 如果 section 太大, 进一步切分
            if len(content) > self.chunk_size * 2:
                sub_chunks = self._fallback.split_text(content)
                for j, sub in enumerate(sub_chunks):
                    results.append(ChunkResult(
                        content=sub["content"],
                        index=len(results),
                        metadata={
                            "strategy": "markdown",
                            "heading": section.get("heading", ""),
                            "heading_level": section.get("level", 0),
                            "sub_index": j,
                        },
                    ))
            else:
                results.append(ChunkResult(
                    content=content,
                    index=len(results),
                    metadata={
                        "strategy": "markdown",
                        "heading": section.get("heading", ""),
                        "heading_level": section.get("level", 0),
                    },
                ))

        return results if results else self._fallback_split(text)

    def _is_markdown(self, text: str) -> bool:
        """检测文本是否为 Markdown"""
        md_indicators = [
            r"^#{1,6}\s",           # 标题
            r"^```",                 # 代码块
            r"^\|.*\|.*\|",         # 表格
            r"^\s*[-*+]\s",         # 列表
            r"^\s*\d+\.\s",         # 有序列表
            r"^\s*>",                # 引用
            r"\[.*\]\(.*\)",        # 链接
            r"!\[.*\]\(.*\)",       # 图片
        ]
        for pattern in md_indicators:
            if re.search(pattern, text, re.MULTILINE):
                return True
        return False

    def _group_by_heading(self, parsed) -> List[Dict[str, Any]]:
        """按标题分组"""
        sections = []
        current_heading = ""
        current_level = 0
        current_content = ""

        for block in parsed.blocks:
            if block.block_type == "heading" and block.level <= self.max_heading_level:
                # 新标题: 保存当前 section
                if current_content.strip():
                    sections.append({
                        "heading": current_heading,
                        "level": current_level,
                        "content": current_content,
                    })
                current_heading = block.content
                current_level = block.level
                current_content = block.content + "\n\n"
            else:
                current_content += block.content + "\n\n"

        # 最后一个 section
        if current_content.strip():
            sections.append({
                "heading": current_heading,
                "level": current_level,
                "content": current_content,
            })

        return sections

    def _fallback_split(self, text: str) -> List[ChunkResult]:
        """降级到语义分块"""
        chunks = self._fallback.split_text(text)
        return [
            ChunkResult(
                content=c["content"],
                index=i,
                metadata={"strategy": "semantic_fallback"},
            )
            for i, c in enumerate(chunks)
        ]


# ============================================================
#  语义分块器适配器
# ============================================================

class SemanticChunkerAdapter:
    """语义分块器适配器

    包装现有的 SemanticChunker, 统一接口。
    """

    def __init__(
        self,
        chunk_size: int = 500,
        chunk_overlap: int = 50,
    ):
        self._chunker = SemanticChunker(
            max_chars=chunk_size,
            min_chars=50,
            overlap=chunk_overlap,
        )

    def split(self, text: str) -> List[ChunkResult]:
        """语义分块"""
        if not text or not text.strip():
            return []

        chunks = self._chunker.split_text(text)
        return [
            ChunkResult(
                content=c["content"],
                index=i,
                metadata={"strategy": "semantic", **c.get("metadata", {})},
            )
            for i, c in enumerate(chunks)
        ]


# ============================================================
#  工厂 + 策略检测
# ============================================================

class ChunkerFactory:
    """分块器工厂"""

    @staticmethod
    def create(
        strategy: str = "recursive",
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        **kwargs,
    ) -> BaseChunker:
        """创建分块器

        Args:
            strategy: 分块策略 ("recursive" / "semantic" / "markdown")
            chunk_size: 单个分块最大字符数
            chunk_overlap: 相邻分块重叠字符数
            **kwargs: 策略特定参数

        Returns:
            分块器实例
        """
        if strategy == "recursive":
            return RecursiveCharacterChunker(
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                separators=kwargs.get("separators"),
            )
        elif strategy == "semantic":
            return SemanticChunkerAdapter(
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
        elif strategy == "markdown":
            return MarkdownStructureChunker(
                chunk_size=chunk_size,
                max_heading_level=kwargs.get("max_heading_level", 3),
            )
        else:
            raise ValueError(
                f"未知分块策略: {strategy}. "
                f"可选: recursive / semantic / markdown"
            )

    @staticmethod
    def detect_strategy(text: str) -> str:
        """根据文本特征自动检测最佳分块策略

        Args:
            text: 输入文本

        Returns:
            推荐的分块策略名
        """
        if not text or not text.strip():
            return "recursive"

        # 检测 Markdown 特征
        md_patterns = [
            r"^#{1,6}\s",
            r"^```",
            r"^\|.*\|.*\|",
            r"^\s*[-*+]\s",
        ]
        md_count = sum(1 for p in md_patterns if re.search(p, text, re.MULTILINE))

        if md_count >= 2:
            return "markdown"

        # 检测结构化特征 (段落多)
        paragraphs = text.split("\n\n")
        if len(paragraphs) >= 3:
            return "semantic"

        # 默认递归分块
        return "recursive"


__all__ = [
    "ChunkResult",
    "BaseChunker",
    "RecursiveCharacterChunker",
    "MarkdownStructureChunker",
    "SemanticChunkerAdapter",
    "ChunkerFactory",
]
```

**逐行解释（关键逻辑）：**

| 行号 | 说明 |
|------|------|
| 36-58 | `ChunkResult`：统一的分块结果数据结构，包含 `content`/`index`/`metadata`。`to_dict()` 自动计算 `char_count`。 |
| 61-73 | `BaseChunker(Protocol)`：使用 `typing.Protocol` 定义接口，要求实现 `split(text) -> List[ChunkResult]`。Protocol 是结构性子类型，无需显式继承。 |
| 80-130 | `RecursiveCharacterChunker.split()`：三阶段处理——① `_recursive_split()` 递归切分；② `_merge_small_chunks()` 合并过短 chunk；③ `_add_overlap()` 添加重叠。 |
| 132-175 | `_recursive_split()`：**核心递归**。取第一个分隔符切分文本，对每个部分判断：若 ≤ `chunk_size` 则保留；否则递归用下一个分隔符继续切分。无分隔符时强制定长切分。 |
| 177-206 | `_merge_small_chunks()`：贪心合并。从左到右扫描，如果当前 chunk 小于 `min_size`（默认 50），合并到上一个 chunk 或下一个 chunk。 |
| 208-218 | `_add_overlap()`：每个 chunk 开头拼接前一个 chunk 的尾部 `chunk_overlap` 个字符。 |
| 225-298 | `MarkdownStructureChunker.split()`：先 `_is_markdown()` 检测是否为 MD 文本（8 种正则模式），是则解析结构并按标题分组；否则降级到 `SemanticChunker`。过大的 section 进一步用 fallback 切分。 |
| 300-315 | `_is_markdown()`：8 种 Markdown 特征正则检测：标题 `#`、代码块 `` ``` ``、表格 `\|...\|`、列表 `-/*/+`、有序列表 `1.`、引用 `>`、链接 `[]()`、图片 `![]()`。 |
| 317-347 | `_group_by_heading()`：遍历 Markdown 解析后的 blocks，遇到标题（且 level ≤ `max_heading_level`）时保存当前 section 并开启新 section。 |
| 366-396 | `SemanticChunkerAdapter`：适配器模式，包装 `SemanticChunker`，将其 `split_text()` 输出（`List[Dict]`）转换为 `List[ChunkResult]`。 |
| 403-477 | `ChunkerFactory`：工厂 + 策略检测。`create()` 根据 `strategy` 参数路由到对应分块器；`detect_strategy()` 统计 MD 特征数（≥2 → markdown）和段落数（≥3 → semantic），否则默认 recursive。 |

---

#### 9.5.4 SemanticChunker — 语义感知分块器

**职责：** 基于文本结构（Markdown 标题/代码块/表格/段落）进行智能分块，保持语义完整性，同时提供 overlap 机制缓解跨 chunk 语义断裂。

**关键设计：**
- 自动判断文本是否为 Markdown 结构（有特殊块 or ≥3 个 blocks or blocks 多于行数的 1/8）
- 结构化分块：标题开启新 chunk，代码块/表格整体保留，段落/列表/引用按句子边界切分
- 纯文本分块：按段落 → 句子边界切分
- 短 chunk 合并：字符数 < `min_chars/2` 的 chunk 与相邻合并
- Overlap 机制：每个 chunk 开头拼接前一个 chunk 的尾部

```python
"""语义感知文本分块器

核心特性:
  1. **结构感知**: 识别并保持 Markdown 结构（标题/代码块/表格/列表/引用）
  2. **句子边界**: 长段落按句子切分，避免断句中间位置
  3. **Overlap**: 相邻 chunk 共享尾部若干字符，缓解跨 chunk 语义断裂
  4. **最小长度合并**: 避免字符数显著低于 min_chars 的 chunk（与相邻 chunk 合并）
  5. **零依赖**: 仅使用 Python 标准库 re

用法:
    chunker = SemanticChunker(max_chars=500, min_chars=100, overlap=50)
    chunks = chunker.split_text(markdown_or_plain_text)
    for c in chunks:
        print("[chunk %d] %d chars: %s" % (c["index"], c["char_count"], c["content"][:50]))
"""
from __future__ import annotations

import re
from typing import List, Dict, Any, Optional

from .markdown_parser import MarkdownParser, ParsedMarkdown, parse_markdown


# ============================================================
# 分块器
# ============================================================

class SemanticChunker:
    """语义感知分块器

    Args:
        max_chars:    单个 chunk 的最大字符数（软上限，结构块可能超出）
        min_chars:    单个 chunk 的最小期望字符数（低于此值会与相邻合并）
        overlap:      相邻 chunk 的重叠字符数（缓解跨 chunk 语义断裂）
        respect_code_blocks: 是否把代码块作为整体保留（不切分）
        respect_tables:      是否把表格作为整体保留（不切分）
    """

    # 句子分割标志（中英文标点 + 换行）
    _SENT_SPLIT = re.compile(r"([。！？.!?;；\n])")

    def __init__(
        self,
        max_chars: int = 500,
        min_chars: int = 100,
        overlap: int = 50,
        respect_code_blocks: bool = True,
        respect_tables: bool = True,
    ):
        self.max_chars = max(max_chars, 50)
        self.min_chars = max(min_chars, 20)
        self.overlap = max(overlap, 0)
        if self.overlap >= self.max_chars // 2:
            self.overlap = self.max_chars // 4  # 避免 overlap 过大
        self.respect_code_blocks = respect_code_blocks
        self.respect_tables = respect_tables
        self._md_parser = MarkdownParser()

    # -------- 主入口 --------

    def split_text(self, text: str) -> List[Dict[str, Any]]:
        """分块入口 —— 自动判断是否为 Markdown"""
        if text is None:
            return []
        text = str(text)
        if not text.strip():
            return []

        parsed = self._md_parser.parse(text)
        # 结构化分块条件（任一即可）:
        #   1. blocks 数量 ≥ 3（明显有多段结构）
        #   2. 含有特殊结构块（code / table / heading / quote）
        #   3. blocks 数量多于段落行数的 1/8（文档有明显结构化）
        has_special = any(
            b.block_type in ("code", "table", "heading", "quote")
            for b in parsed.blocks
        )
        line_count = max(1, len(text.split("\n")))
        if has_special or parsed.total_blocks >= 3 or parsed.total_blocks > line_count / 8:
            return self.split_parsed(parsed)

        return self._split_plain_text(text)

    # -------- 结构化分块 --------

    def split_parsed(self, parsed: ParsedMarkdown) -> List[Dict[str, Any]]:
        """基于结构化 Markdown 分块

        策略:
          - 标题 H1/H2 通常开启新 chunk
          - 代码块/表格整体保留（如果过长则单独成块）
          - 段落/列表/引用按句子边界进行合理切分
          - 过短 chunk 与相邻合并
        """
        if not parsed.blocks:
            return []

        chunks: List[Dict[str, Any]] = []
        current_segments: List[str] = []  # 当前 chunk 的各段文本
        current_chars = 0
        chunk_index = 0
        pending_heading: Optional[str] = None  # 上一个标题，作为下一个 chunk 的前缀

        def _flush_current():
            """把 current_segments 作为一个新 chunk 加入 chunks"""
            nonlocal chunk_index
            nonlocal current_segments
            nonlocal current_chars
            if not current_segments:
                return
            combined = "\n\n".join(s for s in current_segments if s)
            if combined.strip():
                chunks.append(self._make_chunk(chunk_index, [combined]))
                chunk_index += 1
            current_segments = []
            current_chars = 0

        def _merge_to_next(block_text: str):
            """把文本追加到 current_segments，必要时按句子拆分"""
            nonlocal current_chars
            nonlocal chunk_index
            # 如果加进去不会显著超过 max_chars → 直接加
            if current_chars + len(block_text) <= self.max_chars:
                current_segments.append(block_text)
                current_chars += len(block_text)
                return
            # 如果 current_segments 足够大 → 先 flush 再追加
            if current_chars >= self.min_chars:
                _flush_current()
            # 再按句子追加 block_text
            self._append_with_boundary(
                block_text, current_segments, chunks, chunk_index,
            )
            if len(chunks) and len(current_segments) == 0:
                chunk_index = len(chunks)
            current_chars = sum(len(s) for s in current_segments)

        for block in parsed.blocks:
            # --- 标题: 开启新 chunk ---
            if block.block_type == "heading":
                # flush 上一段
                if current_segments:
                    _flush_current()
                title = ("#" * block.level) + " " + block.content
                pending_heading = title
                current_segments.append(title)
                current_chars += len(title)
                continue

            # --- 代码块: 整体保留（不切分） ---
            if block.block_type == "code" and self.respect_code_blocks:
                code_text = "```%s\n%s\n```" % (
                    block.meta.get("language", ""), block.content
                )
                if current_chars + len(code_text) > self.max_chars * 1.2:
                    if current_segments:
                        _flush_current()
                    # 代码块单独作为一个 chunk
                    chunks.append(self._make_chunk(
                        chunk_index, [code_text],
                        extra_meta={"is_code": True, "language": block.meta.get("language")}
                    ))
                    chunk_index += 1
                else:
                    current_segments.append(code_text)
                    current_chars += len(code_text)
                continue

            # --- 表格: 整体保留 ---
            if block.block_type == "table" and self.respect_tables:
                table_text = "表格: " + block.content
                _merge_to_next(table_text)
                continue

            # --- 引用 / 列表 / 段落: 按句子切分后合并 ---
            if block.block_type in ("quote", "list", "paragraph"):
                text = block.content
                _merge_to_next(text)
                continue

            # --- 其他: 直接追加 ---
            if block.content:
                if current_chars + len(block.content) > self.max_chars:
                    if current_segments:
                        _flush_current()
                current_segments.append(block.content)
                current_chars += len(block.content)

        # --- 最后 flush ---
        if current_segments:
            _flush_current()

        # --- 短 chunk 合并 + overlap ---
        chunks = self._merge_short_chunks(chunks)
        return self._apply_overlap(chunks)

    # -------- 纯文本分块（无 Markdown 结构） --------

    def _split_plain_text(self, text: str) -> List[Dict[str, Any]]:
        """对纯文本进行分块（按段落 → 句子边界）"""
        paragraphs = re.split(r"\n\s*\n", text.strip())
        paragraphs = [p.strip() for p in paragraphs if p.strip()]

        if not paragraphs:
            return []

        chunks: List[Dict[str, Any]] = []
        current_segments: List[str] = []
        current_chars = 0
        chunk_index = 0

        for para in paragraphs:
            if current_chars + len(para) <= self.max_chars:
                # 整段可以放进去
                current_segments.append(para)
                current_chars += len(para)
            else:
                # 需要按句子切分
                if current_chars >= self.min_chars:
                    chunks.append(self._make_chunk(chunk_index, current_segments))
                    chunk_index += 1
                    current_segments = []
                    current_chars = 0
                self._append_with_boundary(para, current_segments, chunks, chunk_index)
                if len(chunks) and len(current_segments) == 0:
                    chunk_index = len(chunks)
                current_chars = sum(len(s) for s in current_segments)

        if current_segments:
            chunks.append(self._make_chunk(chunk_index, current_segments))

        chunks = self._merge_short_chunks(chunks)
        return self._apply_overlap(chunks)

    # -------- 内部: 按句子边界追加文本 --------

    def _append_with_boundary(
        self,
        text: str,
        current_segments: List[str],
        chunks: List[Dict[str, Any]],
        chunk_index: int,
    ) -> None:
        """以句子为单位追加文本到 current_segments

        - 如果整段能放下 → 直接追加
        - 如果放不下 → 按句子切分装满当前 chunk 后 flush
        - 剩余句子留在 current_segments 里
        """
        if not text:
            return

        # 先按句子切分（保留标点）
        parts = self._SENT_SPLIT.split(text)
        sentences: List[str] = []
        buf = ""
        for p in parts:
            if self._SENT_SPLIT.fullmatch(p):
                buf += p
                if buf.strip():
                    sentences.append(buf)
                buf = ""
            else:
                buf += p
        if buf.strip():
            sentences.append(buf)

        if not sentences:
            # 没有明显句子标记 → 当作一整个处理
            sentences = [text]

        for sent in sentences:
            current_len = sum(len(s) for s in current_segments)
            if current_len + len(sent) <= self.max_chars:
                current_segments.append(sent)
            else:
                # 先 flush 当前 chunk（如果有内容）
                if current_segments:
                    chunks.append(self._make_chunk(len(chunks), current_segments))
                    current_segments = []
                # 句子本身太长 → 直接放进去（允许单句 chunk 超出 max_chars）
                if len(sent) > self.max_chars:
                    chunks.append(self._make_chunk(len(chunks), [sent]))
                else:
                    current_segments.append(sent)

    # -------- 内部: 短 chunk 合并 --------

    def _merge_short_chunks(self, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """合并字符数显著低于 min_chars 的 chunk

        策略:
          - 从左到右扫描
          - 如果 chunk 字符数 < min_chars / 2 → 与下一个 chunk 合并
          - 如果是最后一个 chunk → 与前一个合并
        """
        if len(chunks) <= 1:
            return chunks

        merged: List[Dict[str, Any]] = []
        threshold = max(self.min_chars // 2, 40)

        i = 0
        while i < len(chunks):
            cur = chunks[i]
            cur_chars = cur["char_count"]

            # 如果足够长 → 直接保留
            if cur_chars >= threshold:
                merged.append(cur)
                i += 1
                continue

            # 尝试和下一个合并
            if i + 1 < len(chunks):
                nxt = chunks[i + 1]
                combined_content = (cur["content"] + "\n\n" + nxt["content"]).strip()
                combined = {
                    "index": cur["index"],
                    "content": combined_content,
                    "char_count": len(combined_content),
                }
                # 如果合并后不过长 → 合并；否则直接保留
                if len(combined_content) <= self.max_chars * 1.5:
                    merged.append(combined)
                    i += 2
                    continue

            # 没有下一个可合并 → 与前一个合并
            if merged:
                prev = merged[-1]
                combined_content = (prev["content"] + "\n\n" + cur["content"]).strip()
                prev["content"] = combined_content
                prev["char_count"] = len(combined_content)
            else:
                merged.append(cur)
            i += 1

        return merged

    # -------- 内部: 构造 chunk 对象 --------

    def _make_chunk(
        self,
        index: int,
        segments: List[str],
        extra_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        content = "\n".join(s.strip() for s in segments if s and s.strip())
        result = {
            "index": index,
            "content": content,
            "char_count": len(content),
        }
        if extra_meta:
            result.update(extra_meta)
        return result

    # -------- 内部: 给 chunks 加上 overlap 后缀 --------

    def _apply_overlap(self, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """相邻 chunk 之间保留尾部 overlap 字符"""
        if self.overlap <= 0 or len(chunks) <= 1:
            return chunks

        for i in range(1, len(chunks)):
            prev = chunks[i - 1]["content"]
            overlap_text = prev[-self.overlap:] if len(prev) > self.overlap else prev
            if overlap_text:
                chunks[i]["content"] = (overlap_text + "\n" + chunks[i]["content"])
                chunks[i]["char_count"] = len(chunks[i]["content"])

        return chunks


# ============================================================
# 便捷函数
# ============================================================

def chunk_text(
    text: str,
    max_chars: int = 500,
    min_chars: int = 100,
    overlap: int = 50,
) -> List[Dict[str, Any]]:
    """单行分块（便捷函数）

    Returns:
        [{"index": 0, "content": "...", "char_count": N}, ...]
    """
    chunker = SemanticChunker(
        max_chars=max_chars, min_chars=min_chars, overlap=overlap
    )
    return chunker.split_text(text)


__all__ = ["SemanticChunker", "chunk_text"]
```

**逐行解释：**

| 行号 | 说明 |
|------|------|
| 39-40 | `_SENT_SPLIT`：编译后的正则对象，匹配中英文标点 + 换行，用于句子分割。`()` 捕获组确保标点被保留。 |
| 42-57 | `__init__()`：参数校验。`max_chars` 下限 50，`min_chars` 下限 20，`overlap` 若超过 `max_chars//2` 则自动截断为 `max_chars//4`。 |
| 61-82 | `split_text()`：**主入口**。先用 `MarkdownParser` 解析文本，判断三个条件决定走结构化分块还是纯文本分块。条件为：① 有特殊块（code/table/heading/quote）；② blocks ≥ 3；③ blocks 数 > 行数的 1/8。 |
| 86-196 | `split_parsed()`：**结构化分块核心**。定义两个闭包 `_flush_current()`（输出当前 chunk）和 `_merge_to_next()`（将文本追加到当前 chunk，必要时按句子拆分）。遍历 blocks：标题开启新 chunk，代码块单独成块（若过长则独立），表格/引用/列表/段落调用 `_merge_to_next()`。 |
| 200-234 | `_split_plain_text()`：纯文本分块。按空行分割段落，逐段累加。段落放不下时调用 `_append_with_boundary()` 按句子切分。 |
| 238-286 | `_append_with_boundary()`：按句子边界切分。用 `_SENT_SPLIT.split()` 得到句子列表，逐句尝试追加到 `current_segments`，放不下则 flush 当前 chunk 后再开始新 chunk。超长句子直接单独成块。 |
| 290-340 | `_merge_short_chunks()`：合并过短 chunk。阈值 = `max(min_chars//2, 40)`。优先与下一个合并，合并后不超过 `max_chars*1.5` 则采纳；否则与前一个合并。 |
| 344-358 | `_make_chunk()`：构造标准 chunk 字典 `{"index", "content", "char_count"}`，可选附加 `extra_meta`（如 `is_code`, `language`）。 |
| 362-374 | `_apply_overlap()`：每个 chunk 开头拼接前一个 chunk 尾部 `overlap` 个字符，缓解跨 chunk 语义断裂。 |
| 381-395 | `chunk_text()`：便捷函数，一行创建 `SemanticChunker` 并分块。 |

---

#### 9.5.5 VectorStore — 多后端向量存储

**职责：** 提供统一的向量存储接口，支持 FAISS（精确 + 倒排索引）和纯 Python numpy 回退三种后端，按知识库 ID 隔离管理。

**关键设计：**
- `BaseVectorStore`：定义 `add`/`search`/`save`/`load` 统一接口，内置 `threading.RLock` 保证线程安全
- `FAISSVectorStore`：使用 `IndexFlatIP`（内积），增量添加不重建索引，score 归一化到 `[0,1]`
- `IVFVectorStore`：基于 `IndexIVFFlat` 的近似搜索，适合大规模知识库（>10,000 chunk），训练前自动缓冲样本
- `PurePythonVectorStore`：纯 numpy 回退，无外部依赖，小规模下性能可用
- `VectorStoreManager`：按 `kb_id` 管理多个 store，支持自动选择后端、状态查询、一致性检查、批量操作

**文件为 794 行，以下展示核心架构，关键逻辑以注释标注。**

```python
"""Vector Store - 向量存储与检索（Day 5 深度增强版）

核心改进:
1. FAISSVectorStore - 使用 IndexFlatIP（内积），增量添加不重建索引
2. IVFVectorStore - 大规模知识库用倒排索引（可选）
3. PurePythonVectorStore - 纯 numpy 回退
4. VectorStoreManager - 增强的索引管理（状态查询/重建/统计/并发安全）
5. 一致性检查: dim 校验、向量有限性检查、序列化完整性

核心接口:
    store.add(vectors, metadata) -> List[int]
    store.search(query_vector, top_k=5) -> List[(index, score)]
    store.stats() -> dict
    store.save(path) / store.load(path)
"""
from __future__ import annotations

import json
import math
import os
import pickle
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# ---------- 依赖检测 ----------
try:
    import numpy as np
    _HAS_NUMPY = True
except ImportError:
    _HAS_NUMPY = False

try:
    import faiss
    _HAS_FAISS = True
except ImportError:
    _HAS_FAISS = False


# ---------- 小工具 ----------
def _is_valid_vector(vec: List[float], dim: int) -> bool:
    """检查向量是否合法"""
    if len(vec) != dim:
        return False
    for v in vec:
        if isinstance(v, (int, float)) and math.isfinite(v):
            continue
        return False
    return True


def _normalize_vectors(vectors: List[List[float]]) -> List[List[float]]:
    """批量归一化（返回副本）"""
    if not vectors:
        return []
    dim = len(vectors[0])
    if _HAS_NUMPY:
        import numpy as np2
        arr = np2.array(vectors, dtype="float32")
        norms = np2.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        arr = arr / norms
        return arr.tolist()
    # 纯 Python 回退
    result = []
    for vec in vectors:
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0:
            result.append([v / norm for v in vec])
        else:
            result.append([0.0] * dim)
    return result


# ============================================================
#  BaseVectorStore — 基类，定义统一接口与线程安全
# ============================================================
class BaseVectorStore:
    """向量存储基类"""

    def __init__(self, dim: int):
        self.dim = int(dim)
        if self.dim <= 0:
            raise ValueError("dim 必须为正整数，收到: %s" % dim)
        self._next_index = 0          # 自增 ID，永不回收
        self._vectors: List[List[float]] = []   # 所有向量（按 index 顺序）
        self._metadata: Dict[int, Dict[str, Any]] = {}  # index → metadata
        self._lock = threading.RLock()  # 可重入锁，保证线程安全

    # ---------- 添加 ----------
    def add(
        self,
        vectors: List[List[float]],
        metadata: Optional[List[Dict[str, Any]]] = None,
    ) -> List[int]:
        """添加向量，返回分配的 index 列表"""
        if not vectors:
            return []

        with self._lock:
            indices = []
            for i, vec in enumerate(vectors):
                if not _is_valid_vector(vec, self.dim):  # 维度和合法性校验
                    raise ValueError(
                        "第 %d 个向量维度非法: 期望 %d，实际 %d"
                        % (i, self.dim, len(vec) if isinstance(vec, list) else -1)
                    )
                idx = self._next_index
                self._vectors.append(list(vec))
                self._metadata[idx] = metadata[i] if metadata and i < len(metadata) else {}
                indices.append(idx)
                self._next_index += 1

            if indices:
                self._on_vectors_added(indices)  # 钩子：子类更新内部索引

            return indices

    def _on_vectors_added(self, indices: List[int]) -> None:
        """子类更新内部索引结构（模板方法模式）"""
        pass

    # ---------- 搜索（子类实现）----------
    def search(
        self,
        query_vector: List[float],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """搜索最相似的向量，返回 [{index, score, metadata}]"""
        raise NotImplementedError

    # ---------- 元数据/查询 ----------
    def get_metadata(self, vector_index: int) -> Optional[Dict[str, Any]]:
        return self._metadata.get(vector_index)

    def get_vector(self, vector_index: int) -> Optional[List[float]]:
        if 0 <= vector_index < len(self._vectors):
            return list(self._vectors[vector_index])
        return None

    def total(self) -> int:
        return len(self._vectors)

    def stats(self) -> Dict[str, Any]:
        """返回统计信息"""
        return {
            "dim": self.dim,
            "total_vectors": len(self._vectors),
            "next_index": self._next_index,
            "metadata_count": len(self._metadata),
        }

    def check_consistency(self) -> Tuple[bool, List[str]]:
        """一致性检查：向量数量 vs next_index、维度一致性、metadata 完整性"""
        issues: List[str] = []
        if len(self._vectors) != self._next_index:
            issues.append(
                "向量数量 (%d) 与 next_index (%d) 不一致"
                % (len(self._vectors), self._next_index)
            )
        for i, v in enumerate(self._vectors):
            if len(v) != self.dim:
                issues.append("vec[%d] 维度 = %d (期望 %d)" % (i, len(v), self.dim))
                break
        for i in range(len(self._vectors)):
            if i not in self._metadata:
                issues.append("vec[%d] 缺少 metadata" % i)
                break
        return (len(issues) == 0, issues)

    # ---------- 保存/加载（pickle 序列化）----------
    def _save_meta(self, path: str) -> None:
        """保存基础元数据：dim, next_index, vectors, metadata"""
        Path(os.path.dirname(path)).mkdir(parents=True, exist_ok=True)
        data = {
            "dim": self.dim,
            "next_index": self._next_index,
            "vectors": self._vectors,
            "metadata": self._metadata,
        }
        with open(path, "wb") as f:
            pickle.dump(data, f)

    def _load_meta(self, path: str) -> None:
        """加载基础元数据"""
        if not os.path.isfile(path):
            raise FileNotFoundError("向量存储文件不存在: %s" % path)
        with open(path, "rb") as f:
            data = pickle.load(f)
        self.dim = int(data.get("dim", self.dim))
        self._next_index = int(data.get("next_index", 0))
        self._vectors = data.get("vectors", [])
        self._metadata = data.get("metadata", {})

    def save(self, path: str) -> None:
        with self._lock:
            self._save_meta(path)

    def load(self, path: str) -> None:
        with self._lock:
            self._load_meta(path)
            if self._vectors:
                self._on_vectors_added(list(range(len(self._vectors))))


# ============================================================
#  FAISSVectorStore — 使用 IndexFlatIP（内积）精确搜索
# ============================================================
class FAISSVectorStore(BaseVectorStore):
    """FAISS 向量存储 - 使用 IndexFlatIP（内积）做精确余弦相似度搜索

    核心改进:
    - IndexFlatIP 比 IndexFlatL2 更适合归一化向量的余弦相似度场景
    - 增量 add: 每次只 add 新向量，不重建整个索引
    - 规范化 score ∈ [0, 1]：cos_sim ∈ [-1,1] → (cos_sim+1)/2
    """

    def __init__(self, dim: int):
        if not _HAS_FAISS:
            raise RuntimeError("faiss-cpu 未安装。请运行: pip install faiss-cpu")
        if not _HAS_NUMPY:
            raise RuntimeError("numpy 未安装。请运行: pip install numpy")
        super().__init__(dim)
        self._index = faiss.IndexFlatIP(dim)  # 内积索引，适合归一化余弦

    def _on_vectors_added(self, indices: List[int]) -> None:
        """仅将新向量加入 FAISS 索引（增量添加，不重建）"""
        if not indices:
            return
        new_vecs = [self._vectors[i] for i in indices]
        arr = np.array(new_vecs, dtype="float32")
        # 归一化后加入内积索引
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        arr = arr / norms
        self._index.add(arr)

    def search(
        self,
        query_vector: List[float],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """FAISS 内积搜索，score 归一化到 [0,1]"""
        if not self._vectors:
            return []
        if len(query_vector) != self.dim:
            raise ValueError("查询向量维度不匹配")

        top_k = max(1, min(int(top_k), len(self._vectors)))

        q = np.array([query_vector], dtype="float32")
        norm = np.linalg.norm(q)
        if norm > 0:
            q = q / norm

        scores_arr, indices_arr = self._index.search(q, top_k)

        results: List[Dict[str, Any]] = []
        for s, idx in zip(scores_arr[0], indices_arr[0]):
            if idx < 0 or idx >= len(self._vectors):
                continue
            cos_sim = float(s)
            # 内积 ∈ [-1,1] 映射到 [0,1]
            score = max(0.0, min(1.0, (cos_sim + 1.0) / 2.0))
            results.append({
                "index": int(idx),
                "score": score,
                "metadata": self._metadata.get(int(idx), {}),
            })
        return results

    def save(self, path: str) -> None:
        """保存：FAISS 索引（.faiss）+ 元数据（pickle）"""
        with self._lock:
            Path(os.path.dirname(path)).mkdir(parents=True, exist_ok=True)
            faiss_path = path + ".faiss"
            try:
                faiss.write_index(self._index, faiss_path)
            except Exception:
                faiss_path_internal = path + "_index.faiss"
                faiss.write_index(self._index, faiss_path_internal)
            self._save_meta(path)

    def load(self, path: str) -> None:
        """加载：先读元数据，再读 FAISS 索引；若索引文件不存在则重建"""
        with self._lock:
            self._load_meta(path)
            faiss_path = path + ".faiss"
            if os.path.isfile(faiss_path):
                self._index = faiss.read_index(faiss_path)
            else:
                # 重建索引
                self._index = faiss.IndexFlatIP(self.dim)
                if self._vectors:
                    arr = np.array(self._vectors, dtype="float32")
                    norms = np.linalg.norm(arr, axis=1, keepdims=True)
                    norms[norms == 0] = 1.0
                    arr = arr / norms
                    self._index.add(arr)


# ============================================================
#  IVFVectorStore — 倒排索引，适合大规模知识库（>10,000 chunk）
# ============================================================
class IVFVectorStore(BaseVectorStore):
    """基于 FAISS IndexIVFFlat 的近似搜索

    搜索复杂度从 O(N) 降低到 O(log N) 级别。
    需要先调用 train() 或在 add 时自动训练（累积足够样本后触发）。
    """

    def __init__(self, dim: int, nlist: int = 100, nprobe: int = 10):
        super().__init__(dim)
        self.nlist = max(1, int(nlist))      # 聚类中心数
        self.nprobe = max(1, int(nprobe))    # 搜索时探测的聚类数
        self._index: Optional[Any] = None
        self._trained = False
        self._index = faiss.IndexFlatIP(dim)  # 训练前用 FlatIP 临时存储
        self._train_buffer: List[List[float]] = []  # 训练样本缓冲

    def _train(self, sample_vectors: List[List[float]]) -> None:
        """训练倒排索引。effective_nlist = min(nlist, n//5)，确保每个簇至少 5 个样本"""
        if not sample_vectors:
            return
        n = len(sample_vectors)
        effective_nlist = min(self.nlist, max(1, n // 5))
        if effective_nlist < 1:
            effective_nlist = 1

        arr = np.array(sample_vectors, dtype="float32")
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        arr = arr / norms

        quantizer = faiss.IndexFlatIP(self.dim)
        index = faiss.IndexIVFFlat(quantizer, self.dim, effective_nlist, faiss.METRIC_INNER_PRODUCT)
        index.nprobe = self.nprobe
        index.train(arr)
        index.add(arr)
        self._index = index
        self.nlist = effective_nlist
        self._trained = True

    def _on_vectors_added(self, indices: List[int]) -> None:
        """增量添加：未训练则缓冲，训练后直接 add"""
        if not indices:
            return
        new_vecs = [self._vectors[i] for i in indices]

        if not self._trained:
            self._train_buffer.extend(new_vecs)
            if len(self._train_buffer) >= max(self.nlist * 5, 50):
                self._train(self._train_buffer)
                self._train_buffer = []
            else:
                return  # 训练前暂不加入索引
        else:
            arr = np.array(new_vecs, dtype="float32")
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            arr = arr / norms
            self._index.add(arr)

    def search(self, query_vector, top_k=5) -> List[Dict[str, Any]]:
        """搜索：未训练时回退到线性扫描（numpy 点积）"""
        if not self._vectors:
            return []
        if len(query_vector) != self.dim:
            raise ValueError("查询向量维度不匹配")

        top_k = max(1, min(int(top_k), len(self._vectors)))
        q = np.array([query_vector], dtype="float32")
        norm = np.linalg.norm(q)
        if norm > 0:
            q = q / norm

        if not self._trained:
            # 回退：numpy 线性扫描
            arr = np.array(self._vectors, dtype="float32")
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            arr = arr / norms
            scores = (arr @ q[0])
            top_idx = np.argsort(-scores)[:top_k]
            return [
                {
                    "index": int(i),
                    "score": max(0.0, min(1.0, (float(scores[i]) + 1.0) / 2.0)),
                    "metadata": self._metadata.get(int(i), {}),
                }
                for i in top_idx
            ]

        scores_arr, indices_arr = self._index.search(q, top_k)
        # ... score 归一化同 FAISSVectorStore ...


# ============================================================
#  PurePythonVectorStore — 纯 Python + numpy 回退
# ============================================================
class PurePythonVectorStore(BaseVectorStore):
    """纯 Python + numpy 回退实现，小规模知识库（<5,000 chunk）下性能可用"""

    def __init__(self, dim: int):
        super().__init__(dim)
        self._normalized: List[List[float]] = []  # 归一化后的向量缓存

    def _on_vectors_added(self, indices: List[int]) -> None:
        """增量归一化新向量"""
        for i in indices:
            if _HAS_NUMPY:
                import numpy as np2
                v = np2.array(self._vectors[i], dtype="float32")
                n = float(np2.linalg.norm(v))
                if n > 0:
                    v = v / n
                else:
                    v = np2.zeros(self.dim, dtype="float32")
                self._normalized.append(v.tolist())
            else:
                vec = self._vectors[i]
                norm = math.sqrt(sum(v * v for v in vec))
                if norm > 0:
                    self._normalized.append([v / norm for v in vec])
                else:
                    self._normalized.append([0.0] * self.dim)

    def search(self, query_vector, top_k=5) -> List[Dict[str, Any]]:
        """搜索：numpy 矩阵乘法或纯 Python 内积"""
        if not self._vectors:
            return []
        if len(query_vector) != self.dim:
            raise ValueError("查询向量维度不匹配")
        top_k = max(1, min(int(top_k), len(self._vectors)))

        if _HAS_NUMPY:
            import numpy as np2
            q = np2.array(query_vector, dtype="float32")
            n = float(np2.linalg.norm(q))
            if n > 0:
                q = q / n
            stored = np2.array(self._normalized, dtype="float32")
            scores = stored @ q  # 矩阵乘法求余弦相似度
            top_idx = np2.argsort(-scores)[:top_k]
            return [
                {
                    "index": int(i),
                    "score": max(0.0, min(1.0, (float(scores[i]) + 1.0) / 2.0)),
                    "metadata": self._metadata.get(int(i), {}),
                }
                for i in top_idx
            ]

        # 纯 Python 回退：逐对计算内积
        q_norm = math.sqrt(sum(v * v for v in query_vector))
        if q_norm > 0:
            q = [v / q_norm for v in query_vector]
        else:
            q = [0.0] * self.dim
        scored = []
        for i, nv in enumerate(self._normalized):
            s = sum(nv[j] * q[j] for j in range(self.dim))
            scored.append((i, s))
        scored.sort(key=lambda x: x[1], reverse=True)
        return [
            {"index": int(idx), "score": max(0.0, min(1.0, (s + 1.0) / 2.0)), "metadata": self._metadata.get(int(idx), {})}
            for idx, s in scored[:top_k]
        ]


# ============================================================
#  VectorStoreManager — 按知识库 ID 管理多个 store
# ============================================================
class VectorStoreManager:
    """向量存储管理器 - 按知识库管理多个 VectorStore

    BACKEND_FLAT = "flat"    # FAISS IndexFlatIP（精确搜索）
    BACKEND_IVF  = "ivf"     # FAISS IndexIVFFlat（近似搜索，大规模）
    BACKEND_PURE = "pure"    # 纯 Python numpy 回退

    新增特性:
    - 自动选择后端（FAISS / PurePython）
    - 支持 'ivf' 模式用于大规模知识库
    - get_status / list_all 等管理功能
    - 线程安全（RLock）
    """

    BACKEND_FLAT = "flat"
    BACKEND_IVF = "ivf"
    BACKEND_PURE = "pure"

    def __init__(
        self,
        base_dir: str,
        default_dim: int = 384,
        prefer_faiss: bool = True,
        large_kb_threshold: int = 10000,
    ):
        self.base_dir = base_dir
        self.default_dim = int(default_dim)
        self.prefer_faiss = bool(prefer_faiss)
        self.large_kb_threshold = int(large_kb_threshold)
        self._stores: Dict[int, BaseVectorStore] = {}  # kb_id → store
        self._lock = threading.RLock()
        Path(base_dir).mkdir(parents=True, exist_ok=True)

    def _get_store_path(self, knowledge_base_id: int) -> str:
        return os.path.join(self.base_dir, "kb_%d.vecstore" % knowledge_base_id)

    def _pick_backend(self, knowledge_base_id: int, hint: Optional[str] = None) -> str:
        """选择后端：优先 FAISS，否则纯 Python"""
        if hint and hint in (self.BACKEND_FLAT, self.BACKEND_IVF, self.BACKEND_PURE):
            return hint
        if not self.prefer_faiss or not _HAS_FAISS:
            return self.BACKEND_PURE
        return self.BACKEND_FLAT

    def _create_store(self, backend: str, dim: int) -> BaseVectorStore:
        if backend == self.BACKEND_IVF and _HAS_FAISS:
            return IVFVectorStore(dim, nlist=min(256, max(16, dim // 4)), nprobe=20)
        if backend == self.BACKEND_FLAT and _HAS_FAISS:
            return FAISSVectorStore(dim)
        return PurePythonVectorStore(dim)

    def get_store(
        self,
        knowledge_base_id: int,
        dim: Optional[int] = None,
        backend: Optional[str] = None,
    ) -> BaseVectorStore:
        """获取/加载知识库的向量存储（懒加载）"""
        with self._lock:
            if knowledge_base_id in self._stores:
                return self._stores[knowledge_base_id]

            path = self._get_store_path(knowledge_base_id)
            store_dim = int(dim) if dim else self.default_dim
            chosen = self._pick_backend(knowledge_base_id, backend)

            store = self._create_store(chosen, store_dim)
            if os.path.isfile(path):
                try:
                    store.load(path)
                except Exception:
                    store = self._create_store(chosen, store_dim)  # 加载失败则新建
            self._stores[knowledge_base_id] = store
            return store

    def save(self, knowledge_base_id: int) -> bool:
        """持久化指定知识库"""
        with self._lock:
            if knowledge_base_id not in self._stores:
                return False
            try:
                self._stores[knowledge_base_id].save(self._get_store_path(knowledge_base_id))
                return True
            except Exception:
                return False

    def save_all(self) -> None:
        """保存所有已加载 store"""
        with self._lock:
            for kb_id in list(self._stores.keys()):
                try:
                    self._stores[kb_id].save(self._get_store_path(kb_id))
                except Exception:
                    pass

    def delete(self, knowledge_base_id: int) -> bool:
        """删除知识库（内存 + 磁盘文件）"""
        with self._lock:
            if knowledge_base_id in self._stores:
                del self._stores[knowledge_base_id]
            path = self._get_store_path(knowledge_base_id)
            ok = False
            if os.path.isfile(path):
                try:
                    os.remove(path)
                    ok = True
                except Exception:
                    pass
            # 同时删除 FAISS 索引文件和状态文件
            for suffix in (".faiss", "_index.faiss", ".state.json"):
                p = path + suffix
                if os.path.isfile(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            return ok

    def has_store(self, knowledge_base_id: int) -> bool:
        """检查知识库是否存在（内存或磁盘）"""
        return knowledge_base_id in self._stores or os.path.isfile(
            self._get_store_path(knowledge_base_id)
        )

    def clear_memory(self, knowledge_base_id: Optional[int] = None) -> None:
        """从内存中释放（不删磁盘文件），None 表示释放全部"""
        with self._lock:
            if knowledge_base_id is None:
                self._stores.clear()
            elif knowledge_base_id in self._stores:
                del self._stores[knowledge_base_id]

    def list_stored_kbs(self) -> List[int]:
        """扫描磁盘，返回所有已持久化的知识库 ID"""
        ids = []
        try:
            for fn in os.listdir(self.base_dir):
                if fn.startswith("kb_") and fn.endswith(".vecstore"):
                    try:
                        ids.append(int(fn[3:-9]))
                    except Exception:
                        pass
        except Exception:
            pass
        return sorted(ids)

    def get_status(self, knowledge_base_id: int) -> Dict[str, Any]:
        """查询知识库索引状态（含一致性检查）"""
        if knowledge_base_id not in self._stores and not os.path.isfile(
            self._get_store_path(knowledge_base_id)
        ):
            return {
                "knowledge_base_id": knowledge_base_id,
                "exists": False,
                "loaded": False,
                "path": self._get_store_path(knowledge_base_id),
            }
        store = self.get_store(knowledge_base_id)
        consistent, issues = store.check_consistency()
        return {
            "knowledge_base_id": knowledge_base_id,
            "exists": True,
            "loaded": True,
            "path": self._get_store_path(knowledge_base_id),
            "consistent": consistent,
            "issues": issues,
            **store.stats(),
        }

    # ---------- 高级: 批量操作 ----------
    def bulk_add(
        self,
        knowledge_base_id: int,
        items: List[Tuple[List[float], Dict[str, Any]]],
    ) -> List[int]:
        """批量添加: items = [(vector, metadata), ...]"""
        store = self.get_store(knowledge_base_id)
        vectors = [it[0] for it in items]
        metas = [it[1] for it in items]
        return store.add(vectors, metas)

    def bulk_search(
        self,
        knowledge_base_id: int,
        queries: List[List[float]],
        top_k: int = 5,
    ) -> List[List[Tuple[int, float]]]:
        """批量搜索"""
        store = self.get_store(knowledge_base_id)
        return [store.search(q, top_k) for q in queries]


__all__ = [
    "BaseVectorStore",
    "FAISSVectorStore",
    "IVFVectorStore",
    "PurePythonVectorStore",
    "VectorStoreManager",
    "_HAS_FAISS",
    "_HAS_NUMPY",
]
```

**逐行解释（关键架构）：**

| 行号 | 说明 |
|------|------|
| 28-33 | 依赖检测：导入时检查 `numpy` 和 `faiss` 是否可用，通过 `_HAS_NUMPY` / `_HAS_FAISS` 全局标志控制回退逻辑。 |
| 43-51 | `_is_valid_vector()`：维度校验 + 有限性检查（`math.isfinite`），防止 NaN/Inf 污染索引。 |
| 54-74 | `_normalize_vectors()`：批量 L2 归一化。优先 numpy 向量化计算，回退纯 Python 逐向量归一化。 |
| 80-208 | `BaseVectorStore`：基类。`_next_index` 自增 ID 永不回收；`_lock = threading.RLock()` 保证所有操作线程安全；`add()` 在加锁后校验向量 → 追加 → 调用 `_on_vectors_added()` 钩子（模板方法模式）；`check_consistency()` 检查三维度一致性。 |
| 213-314 | `FAISSVectorStore`：`IndexFlatIP` 内积索引。`_on_vectors_added()` 仅对新向量归一化后 `add`（增量，不重建）；`search()` 中 `(cos_sim+1)/2` 将内积映射到 `[0,1]`；`save/load` 分离 FAISS 索引（`.faiss`）和元数据（pickle）。 |
| 319-498 | `IVFVectorStore`：倒排索引。`_train()` 自动计算 `effective_nlist = min(nlist, n//5)`；训练前向量暂存 `_train_buffer`，累积到 `max(nlist*5, 50)` 时自动触发训练；搜索时未训练则回退 numpy 线性扫描。 |
| 503-593 | `PurePythonVectorStore`：纯 Python 回退。维护 `_normalized` 缓存（增量归一化）；搜索优先 numpy 矩阵乘法 `stored @ q`，回退逐对内积循环。 |
| 599-794 | `VectorStoreManager`：管理器。`_stores` 字典按 `kb_id` 隔离；`get_store()` 懒加载（先查内存缓存，再尝试从磁盘 load）；`_pick_backend()` 自动选择后端；`delete()` 同时清理 `.vecstore`、`.faiss`、`_index.faiss`、`.state.json`；`list_stored_kbs()` 扫描磁盘；`get_status()` 含一致性检查。 |

---

#### 9.5.6 Reranker — Cross-Encoder 重排序

**职责：** 在初步检索（向量+BM25 混合）后，对 top-K 结果使用 Cross-Encoder 进行精排，提升最终排序质量。

**关键设计：**
- `CrossEncoderReranker`：使用 `sentence-transformers` 的 CrossEncoder 模型，模型懒加载（首次调用时加载），logit 通过 sigmoid 转为 0-1 分数
- `KeywordReranker`：降级方案，基于关键词覆盖率 + 位置加权进行重排，无需外部依赖
- `RerankerFactory`：自动选择 CrossEncoder 或降级方案
- `get_reranker()`：全局单例模式
- 推理在 `run_in_executor` 线程池中执行，避免阻塞事件循环

```python
"""Reranker — Cross-Encoder 二次精排

设计:
1. 在初步检索 (向量+BM25 混合) 后, 对 top-K 结果使用 Cross-Encoder 精排
2. Cross-Encoder 同时编码 query 和 document, 输出相关性分数
3. 支持 BAAI/bge-reranker-large 等模型 (sentence-transformers)
4. 模型懒加载: 首次调用时加载, 避免启动慢
5. 降级策略: sentence-transformers 不可用时, 使用关键词重排

优势:
- Cross-Encoder 比双塔模型 (Embedding) 更准确
- 可以修正向量检索的语义偏差
- 适合对 top-20 结果做精排

性能:
- bge-reranker-large: ~200ms/pair (CPU)
- bge-reranker-base: ~50ms/pair (CPU)
- 默认 top-K 控制在 20 以内, 总延迟 <2s

使用:
    reranker = Reranker(model_name="BAAI/bge-reranker-base")
    reranked = await reranker.rerank(query, documents, top_k=5)
"""

from __future__ import annotations

import asyncio
import time
from typing import List, Dict, Any, Optional

from app.core.logging import logger


# 依赖检测
try:
    from sentence_transformers import CrossEncoder
    _HAS_CROSS_ENCODER = True
except ImportError:
    _HAS_CROSS_ENCODER = False
    logger.info("sentence-transformers not available, reranker will use keyword fallback")


class BaseReranker:
    """Reranker 基类"""

    async def rerank(
        self,
        query: str,
        documents: List[Dict[str, Any]],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """对文档列表进行重排序

        Args:
            query: 查询文本
            documents: 文档列表 (每个文档至少包含 "content" 字段)
            top_k: 返回前 K 个结果

        Returns:
            排序后的文档列表, 每个文档增加 "rerank_score" 字段
        """
        raise NotImplementedError


class CrossEncoderReranker(BaseReranker):
    """Cross-Encoder 重排序器

    使用 sentence-transformers 的 CrossEncoder 模型。
    推荐:
    - BAAI/bge-reranker-base: 轻量, 适合 CPU 环境
    - BAAI/bge-reranker-large: 精度更高, 需要 GPU
    """

    def __init__(
        self,
        model_name: str = "BAAI/bge-reranker-base",
        max_length: int = 512,
        device: str = "cpu",
    ):
        self.model_name = model_name
        self.max_length = max_length
        self.device = device
        self._model: Optional[CrossEncoder] = None  # 懒加载

    def _ensure_model(self):
        """懒加载模型 (首次调用时加载)"""
        if self._model is None:
            if not _HAS_CROSS_ENCODER:
                raise ImportError(
                    "sentence-transformers not installed. "
                    "Install with: pip install sentence-transformers"
                )
            logger.info("Loading CrossEncoder model: %s", self.model_name)
            start = time.time()
            self._model = CrossEncoder(
                self.model_name,
                max_length=self.max_length,
                device=self.device,
            )
            elapsed = time.time() - start
            logger.info("CrossEncoder loaded in %.2fs", elapsed)

    async def rerank(
        self,
        query: str,
        documents: List[Dict[str, Any]],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """Cross-Encoder 精排

        Args:
            query: 查询文本
            documents: 文档列表
            top_k: 返回数量

        Returns:
            精排后的文档列表
        """
        if not documents:
            return []

        if not _HAS_CROSS_ENCODER:
            # 降级到关键词重排
            return await KeywordReranker().rerank(query, documents, top_k)

        # 在线程池中执行 (模型推理是 CPU 密集型)
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None,
            self._rerank_sync,
            query,
            documents,
            top_k,
        )

    def _rerank_sync(
        self,
        query: str,
        documents: List[Dict[str, Any]],
        top_k: int,
    ) -> List[Dict[str, Any]]:
        """同步精排 (在线程池中执行)"""
        self._ensure_model()

        # 构建 (query, document) pairs
        pairs = []
        for doc in documents:
            content = doc.get("content", "")
            # 截断过长的内容
            if len(content) > 2000:
                content = content[:2000]
            pairs.append((query, content))

        # 批量预测相关性分数
        start = time.time()
        scores = self._model.predict(pairs, show_progress_bar=False)
        elapsed = time.time() - start
        logger.debug("CrossEncoder predicted %d pairs in %.3fs", len(pairs), elapsed)

        # 组合分数并排序
        scored_docs = []
        for doc, score in zip(documents, scores):
            # CrossEncoder 输出的是 logit, 通过 sigmoid 转为 0-1
            import math
            rerank_score = 1.0 / (1.0 + math.exp(-float(score)))
            doc_with_score = {**doc, "rerank_score": rerank_score}
            scored_docs.append(doc_with_score)

        # 按 rerank_score 降序排序
        scored_docs.sort(key=lambda x: x["rerank_score"], reverse=True)

        # 重新编号 rank
        for i, doc in enumerate(scored_docs[:top_k], 1):
            doc["rerank_rank"] = i

        return scored_docs[:top_k]


class KeywordReranker(BaseReranker):
    """关键词重排器 (降级方案)

    当 sentence-transformers 不可用时使用。
    基于关键词覆盖率和位置加权进行重排。
    """

    @staticmethod
    def _extract_keywords(text: str) -> List[str]:
        """提取关键词 (中英文混合)"""
        import re
        keywords = []
        # 英文单词
        for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", text):
            keywords.append(w.lower())
        # 中文双字组合
        for seg in re.findall(r"[\u4e00-\u9fa5]+", text):
            for i in range(len(seg) - 1):
                keywords.append(seg[i:i + 2])
        return list(set(keywords))

    async def rerank(
        self,
        query: str,
        documents: List[Dict[str, Any]],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """关键词覆盖率重排"""
        if not documents:
            return []

        query_keywords = self._extract_keywords(query)
        if not query_keywords:
            return documents[:top_k]

        scored_docs = []
        for doc in documents:
            content = doc.get("content", "").lower()
            hits = 0
            position_bonus = 0.0

            for kw in query_keywords:
                if kw in content:
                    hits += 1
                    # 出现位置越靠前, 分数越高
                    pos = content.find(kw)
                    if pos >= 0:
                        position_bonus += max(0, 1.0 - pos / 1000.0)

            coverage = hits / len(query_keywords)
            # 最终分数 = 覆盖率 * 0.7 + 位置加权 * 0.3
            rerank_score = coverage * 0.7 + min(position_bonus / len(query_keywords), 1.0) * 0.3

            doc_with_score = {**doc, "rerank_score": rerank_score}
            scored_docs.append(doc_with_score)

        scored_docs.sort(key=lambda x: x["rerank_score"], reverse=True)

        for i, doc in enumerate(scored_docs[:top_k], 1):
            doc["rerank_rank"] = i

        return scored_docs[:top_k]


class RerankerFactory:
    """Reranker 工厂"""

    @staticmethod
    def create(
        model_name: str = "BAAI/bge-reranker-base",
        device: str = "cpu",
    ) -> BaseReranker:
        """创建 Reranker 实例

        Args:
            model_name: Cross-Encoder 模型名
            device: 运行设备 (cpu/cuda)

        Returns:
            Reranker 实例 (CrossEncoder 或降级方案)
        """
        if _HAS_CROSS_ENCODER:
            return CrossEncoderReranker(model_name=model_name, device=device)
        else:
            logger.warning(
                "sentence-transformers not available, using keyword reranker"
            )
            return KeywordReranker()


# 全局单例
_reranker: Optional[BaseReranker] = None


def get_reranker(
    model_name: str = "BAAI/bge-reranker-base",
    device: str = "cpu",
) -> BaseReranker:
    """获取全局 Reranker 单例"""
    global _reranker
    if _reranker is None:
        _reranker = RerankerFactory.create(model_name=model_name, device=device)
    return _reranker


__all__ = [
    "BaseReranker",
    "CrossEncoderReranker",
    "KeywordReranker",
    "RerankerFactory",
    "get_reranker",
]
```

**逐行解释：**

| 行号 | 说明 |
|------|------|
| 1-22 | 模块文档：说明 Cross-Encoder 相比双塔模型的优势（更准确、可修正语义偏差），推荐模型和性能基准（base ~50ms/pair, large ~200ms/pair）。 |
| 35-40 | 依赖检测：导入时检查 `sentence_transformers.CrossEncoder`，不可用时打印 info 日志并设置 `_HAS_CROSS_ENCODER = False`。 |
| 43-62 | `BaseReranker`：基类，定义 `async rerank(query, documents, top_k)` 接口。 |
| 65-176 | `CrossEncoderReranker`：核心实现。`_ensure_model()` 懒加载模型（首次调用时加载，记录耗时）；`rerank()` 检查依赖 → 通过 `run_in_executor` 在线程池中执行 `_rerank_sync()`；`_rerank_sync()` 构建 (query, doc) pairs → `model.predict()` 批量推理 → sigmoid 将 logit 映射到 `[0,1]` → 按 `rerank_score` 降序排序 → 添加 `rerank_rank` 序号。 |
| 179-240 | `KeywordReranker`：降级方案。`_extract_keywords()` 提取英文单词（≥3 字符）和中文双字组合；`rerank()` 计算关键词覆盖率（`hits/len(keywords)`）和位置加权（`max(0, 1-pos/1000)`），最终分数 = 覆盖率 × 0.7 + 位置加权 × 0.3。 |
| 243-266 | `RerankerFactory`：工厂方法。`_HAS_CROSS_ENCODER` 为 True 则创建 `CrossEncoderReranker`，否则创建 `KeywordReranker`。 |
| 269-281 | `get_reranker()`：全局单例模式。检查 `_reranker` 是否为 None，是则通过工厂创建。 |

---

## 10. Tasks/Agents 层

### 10.1 document_tasks.py — 文档异步处理

```python
# backend/app/tasks/document_tasks.py

from app.core.celery_app import celery_app
from app.models.database import SyncSessionLocal

@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def process_document(self, document_id: int):
    """
    异步处理文档：读取文件 → 提取文本 → 分块 → 向量化 → 存入向量存储。
    失败自动重试 3 次，间隔 60 秒。
    """
    db = SyncSessionLocal()
    try:
        doc = db.query(Document).get(document_id)
        doc.status = "processing"
        db.commit()

        # 1. 提取文本
        processor = DocumentProcessor()
        text = processor.extract_text(doc.file_path, doc.file_type)

        # 2. 分块
        chunks = processor.chunk_text(text)

        # 3. 向量化 + 存储
        embedding_service = EmbeddingService()
        for i, chunk_text in enumerate(chunks):
            vec = embedding_service.encode_single(chunk_text)
            chunk = DocumentChunk(
                document_id=document_id,
                content=chunk_text,
                chunk_index=i,
                embedding=vec,  # 存入 pgvector
            )
            db.add(chunk)

        doc.status = "completed"
        doc.total_chunks = len(chunks)
        db.commit()
    except Exception as exc:
        doc.status = "failed"
        db.commit()
        raise self.retry(exc=exc)  # 触发 Celery 重试
    finally:
        db.close()
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `bind=True` | 绑定任务实例到 `self`，可以访问 `self.retry()` 等方法。 |
| `max_retries=3` | 最多重试 3 次，超过后任务标记为失败。 |
| `SyncSessionLocal` | 使用同步数据库会话（Celery worker 是同步的，不能使用 async session）。 |
| `status` 状态机 | `pending → processing → completed/failed`，让前端可以轮询文档处理状态。 |
| `self.retry(exc=exc)` | 触发 Celery 重试机制，任务会重新入队。 |

### 10.2 audit_tasks.py — 审计日志异步写入

```python
# backend/app/tasks/audit_tasks.py

@celery_app.task
def log_audit_async(user_id, action, resource, ip_address, status_code):
    """异步写入审计日志（不阻塞主请求）。"""
    db = SyncSessionLocal()
    try:
        log = AuditLog(
            user_id=user_id,
            action=action,
            resource=resource,
            ip_address=ip_address,
            status_code=status_code,
        )
        db.add(log)
        db.commit()
    finally:
        db.close()

@celery_app.task
def cleanup_expired_tokens():
    """清理过期的 Refresh Token。"""
    db = SyncSessionLocal()
    try:
        db.query(RefreshToken).filter(
            RefreshToken.expires_at < datetime.utcnow()
        ).delete()
        db.commit()
    finally:
        db.close()

@celery_app.task
def cleanup_old_audit_logs():
    """清理 90 天前的审计日志。"""
    db = SyncSessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(days=90)
        db.query(AuditLog).filter(AuditLog.created_at < cutoff).delete()
        db.commit()
    finally:
        db.close()
```

**逐行解释：**

| 行 | 说明 |
|----|------|
| `log_audit_async` | 从中间件层通过 `.delay()` 调用，异步写入数据库，不阻塞 HTTP 响应。 |
| `cleanup_expired_tokens` | 定时任务（每小时），清理过期的 Refresh Token。 |
| `cleanup_old_audit_logs` | 定时任务（每天），清理 90 天前的审计日志，防止表无限增长。 |

### 10.3 Agents 层

```python
# backend/app/agents/__init__.py
# backend/app/agents/tools/__init__.py
# 占位：Day 10+ 实现
```

当前为占位文件，Agent 的实际实现位于 `services/agent_service.py`（见 8.4 节）。

---

## 附录：关键设计模式总结

| 模式 | 应用位置 | 说明 |
|------|---------|------|
| **工厂模式** | `create_app()`、`require_permission()`、`ChunkerFactory` | 创建可配置的实例 |
| **单例模式** | `settings`、`get_redis()`、`get_llm_service()` | 全局唯一实例，懒初始化 |
| **策略模式** | `RetrievalService`（pgvector vs FAISS）、`ChunkerFactory`（按文件类型） | 运行时选择算法 |
| **模板方法** | `BaseTool` → `SearchKBTool`、`GetDocTool` | 定义骨架，子类实现细节 |
| **依赖注入** | FastAPI `Depends(get_db)`、`Depends(get_current_user)` | 解耦组件，便于测试 |
| **中间件链** | 6 个中间件按顺序执行 | 洋葱模型，职责分离 |
| **Cache-Aside** | `CacheService` L1 LRU + L2 Redis | 读时逐级查询，写时双写 |
| **双重检查锁** | `CacheService.get_or_set_with_lock()` | 缓存击穿防护 |
| **Circuit Breaker** | PostgreSQL 检索失败 → FAISS 降级 | 故障自动降级 |
| **状态机** | Document `pending → processing → completed/failed` | 明确的状态流转 |

---

> **文档版本**: v1.0 | **生成日期**: 2026-08-16 | **覆盖范围**: RAG-PY 项目（排除 test-platform）
# test-platform: RAG-PY 的测试基础设施

这个目录不是产品代码, 是**让 `backend/tests/` 能零依赖跑起来的那部分**: 公共 fixture、数据工厂、负载测试场景、
脚手架和本地脚本。测试本身在 [`backend/tests/`](../backend/tests/); 写测试前先读
[docs/TEST_DESIGN.md](docs/TEST_DESIGN.md)。

## 1. 目录

| 位置 | 内容 |
|---|---|
| [`conftest_plugins/`](conftest_plugins/) | 六个 fixture 插件: 数据库、Redis、用户与角色、业务数据、数据工厂、HTTP 客户端 |
| [`factories/`](factories/) | 数据工厂 (用户、租户、角色、知识库、文档、分块、会话、消息、审计 …) |
| [`templates/`](templates/) | unit / integration / api 三种用例的脚手架模板 |
| [`scripts/generate_case_template.py`](scripts/generate_case_template.py) | 从模板生成 `backend/tests/<层>/test_<模块>.py` |
| [`scripts/verify_runtime.py`](scripts/verify_runtime.py) | 部署后验收: 走真实 HTTP 把关键行为和历次安全修复实际跑一遍 |
| [`scripts/lint_fix_and_strictify.bat`](scripts/lint_fix_and_strictify.bat) · [`run_all_tests.bat`](scripts/run_all_tests.bat) | Windows 下的一键 lint / 全量测试 (找 venv 的顺序: 已激活的 > `RAGPY_VENV` > 仓库根目录 `venv`) |
| [`load/`](load/) | locust 压测: 内核 `locustfile.py` + 场景 `scenarios/ragpy_scenarios.py` + 造数据 `seed_data.py` + 一键脚本 |
| [`project_config.yaml.example`](project_config.yaml.example) | 项目适配层的样例; 仓库根目录的 `project_config.yaml` 是 RAG-PY 用的那一份 |
| [`docs/`](docs/) | [TEST_DESIGN.md](docs/TEST_DESIGN.md) 测试设计规范、[CI_PLAYBOOK.md](docs/CI_PLAYBOOK.md) CI 手册 |

## 2. 怎么跑

全部在 `backend/` 下执行 (读 `backend/pytest.ini`):

```bash
pip install -r requirements-dev.txt          # 在 backend/ 下; 测试依赖都在里面
python -m pytest                             # 全量 (默认跳过 load / slow / fuzz / demo 标记的用例)
python -m pytest tests/unit                  # 只跑一层
python -m pytest tests/integration/test_hybrid_retrieval.py -k fusion
python -m pytest --no-cov -q                 # 临时跳过覆盖率 (单独跑一个文件时不必够及格线)
python -m pytest -m load                     # 显式跑被默认跳过的那一类
```

- `addopts` 里已经带了 `-v -ra --ff --nf`、覆盖率 (`--cov=app`, 及格线在 `pyproject.toml`)、JUnit / 覆盖率 XML / htmlcov / allure
  的报告输出 (都在 `backend/reports/` 和 `backend/htmlcov/`, 不入库)。**不要加 `-p no:cacheprovider`** —— `--ff` / `--nf` 靠它。
- 想跑 PostgreSQL + Redis 那一列 (和 CI 一样): 先 `docker compose up -d postgres redis`, `python -m app.migrate`,
  然后带上 `DATABASE_URL=postgresql+asyncpg://… DATABASE_SYNC_URL=postgresql+psycopg2://… TEST_REDIS_URL=redis://localhost:6379/15` 再跑 pytest。
- 真实模型的检索质量门禁 (需要本机有模型文件, 约 30 秒):
  `RAG_EVAL_PROVIDERS=local_model HF_HUB_OFFLINE=1 python -m pytest tests/evaluation`。

其它门禁 (在仓库根目录):

```bash
ruff check backend test-platform --config pyproject.toml      # 与 CI 的 lint 一致
ruff format --check backend test-platform --config pyproject.toml
python backend/scripts/typecheck.py                            # mypy 基线: 出现基线以外的类型错误就失败
git config core.hooksPath .githooks                            # 一次性: 启用提交钩子 (ruff + 密钥扫描)
```

## 3. 公共 fixture

由 `backend/tests/conftest.py` 读 `project_config.yaml` 注册, **测试文件里不要再手写 engine / session / 假 Redis**。

| fixture | 层级 | 作用 |
|---|---|---|
| `_test_database` | session (autouse) | 建一次性测试库 (默认临时 SQLite; 环境里设了 `DATABASE_URL` 就用它) + 字典数据 |
| `_isolate_rows` | function (autouse) | 每条用例结束后清空业务表、重置进程内状态 (缓存 / 限流窗口 / 令牌黑名单 / 任务熔断) |
| `db_session` · `db_session_sync` | function | 用应用自己的异步 / 同步会话工厂开会话 |
| `test_user` · `viewer_user` · `admin_user` · `roleless_user` | function | 分别带 editor / viewer / admin 角色, 以及没有任何角色的用户 (默认拒绝)。`.id` `.username` `.roles` `.auth_headers` |
| `grant_role` | function | `await grant_role(db, user, "viewer")` 给任意用户追加角色 |
| `test_kb` · `test_document` | function | 属于 `test_user` 的知识库 / 文档行 |
| `mock_redis_module` | function | (默认) 应用走「Redis 不可用」的进程内降级; 需要登录用户的 fixture 自带它 |
| `redis_backend` · `fake_redis` · `redis_async` · `redis_sync` | function | (按需) 走 Redis 的真实路径: 默认 fakeredis, 设了 `TEST_REDIS_URL` 就连真 Redis |
| `rate_limit_enabled` | function | (按需) `api_client` 默认关限流; 要测限流的用例同时申请它 |
| `mock_celery_module` | function | (按需, `api_client` 自带) Celery 视为不可用: 不探测 broker, 文档当场处理, 审计直接写库 |
| `api_client` | function | `httpx.AsyncClient` + `ASGITransport(app)`: 真中间件、假 TCP |
| `mock_llm_provider` | function | (RAG 项目专用, 定义在 conftest.py) LLM 永远是 `MockLLMProvider` |
| `user_factory` · `knowledge_base_factory` · `document_factory` … | function | `await user_factory.acreate(db_session, username="alice")`; 需要的外键自动建 |

测试环境里 embedding 是字面哈希 (384 维, 离线、确定), LLM 是 mock, 都不联网。需要别的组合的用例自己 `monkeypatch.setattr(settings, …)`
并 `reset_embedding_service()` —— `tests/integration/test_hybrid_retrieval.py` 和 `tests/evaluation/test_retrieval_quality.py` 是样子。

## 4. 测试分层 (965 条, 按目录)

| 目录 | 条数 | 放什么 |
|---|---|---|
| `tests/unit/` | 283 | 纯函数和可以用替身隔离的逻辑: 分块器、密码 / 令牌、提交钩子、embedding provider 的选择 … |
| `tests/integration/` | 375 | 真实的 services + 一次性数据库: 检索、入库、embedding 指纹、分块配置、任务分发、并发 … |
| `tests/api/` | 55 | HTTP 契约: 状态码、响应形状、越权、限流、SSE、服务端多轮记忆 |
| `tests/phases/` | 218 | 按开发阶段的回归 (数据库、鉴权、基础设施、可观测性) |
| `tests/evaluation/` | 9 | 检索质量评估集: 指标计算和回归门禁 |
| `tests/golden/` | 22 | RAG 链路快照 (`pytest tests/golden --update-golden-snapshots` 重建基线) |
| `tests/load/` | 3 | 并发 / 压测, 默认不跑 |

新增用例先问能不能下沉到 unit 层; 规则见 [TEST_DESIGN.md](docs/TEST_DESIGN.md)。
生成骨架: `python test-platform/scripts/generate_case_template.py --module kb_service --type unit`。

## 5. CI 里的门禁

`.github/workflows/ci.yml` (细节和排障见 [CI_PLAYBOOK.md](docs/CI_PLAYBOOK.md)), 每一步都能阻断:

1. **lint**: `ruff check` + `ruff format --check` (和锁定文件同版本的 ruff)。
2. **typecheck**: mypy 基线 (`backend/mypy-baseline.txt`), 只减不增。
3. **test** (Python 3.11 和 3.12 各一遍): PostgreSQL (`pgvector/pgvector:pg16`) + Redis; 先 `alembic upgrade head` 和 `alembic check`
   (模型和迁移不一致就失败), 再全量 pytest; 覆盖率低于及格线同样失败。
4. **docker**: 构建 api / worker 镜像, api 镜像超过 500 MB 失败。

## 6. 环境变量

| 变量 | 作用 |
|---|---|
| `DATABASE_URL` / `DATABASE_SYNC_URL` | 已经设了就尊重它 (CI = PostgreSQL); 不设 = 临时 SQLite |
| `TEST_REDIS_URL` | 设了, `redis_backend` 就连这个真 Redis (CI 用 15 号库); 不设 = fakeredis |
| `TEST_TMP_DIR` | 一次性数据库和上传目录放在哪 (默认在系统临时目录下新建) |
| `CELERY_BROKER_URL=memory://` | CI 用进程内 broker; 本地默认把 Celery 钉成不可用 |
| `RAG_EVAL_PROVIDERS` | 评估门禁跑哪些 embedding, 默认 `hash`; 加 `local_model` 要有模型文件 |
| `HF_HUB_OFFLINE=1` · `TRANSFORMERS_OFFLINE=1` | 不联网取模型 |

## 7. 压测与验收

- 压测: `test-platform/load/`。被测服务要用 `RATE_LIMIT_ENABLED=false` 启动 (注册 / 登录是匿名限流接口);
  `./run_load.sh rag 50 5 30s` 或 Windows 的 `run_load.bat`; 说明见 `locustfile.py` 头部。
- 部署后验收: `python test-platform/scripts/verify_runtime.py --base-url http://127.0.0.1:8000 --db <服务端的库>` (约 3 分钟,
  会在目标库里建带时间戳的数据, 只对测试 / 演示环境用), 见运维手册第 5.1 节。

## 8. 文档

| 文档 | 状态 |
|---|---|
| [docs/TEST_DESIGN.md](docs/TEST_DESIGN.md) | 现行: 写测试的规范 |
| [docs/CI_PLAYBOOK.md](docs/CI_PLAYBOOK.md) | 现行: CI 的行为与排障 |
| [docs/testing.md](docs/testing.md) | 早期的测试方案 (大量「建议实现」, 早于现在的测试代码), 留作参考, 以代码为准 |
| 测试平台总览、旧版测试设计规范、从零开始学自动化测试平台 | 已归档到 [`docs/archive/`](../docs/archive/README.md), 描述的是早期版本 |

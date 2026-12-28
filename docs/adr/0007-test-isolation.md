# ADR-0007: 测试用一次性数据库 + 插件化 fixture, CI 再跑一遍 PostgreSQL

- 状态: 已采纳 (2026-12)

## 背景

原来的测试有几个问题: 直接连开发库 (跑一次脏一次, 用例之间互相影响)、连本机 Redis (没起 Redis 就红)、
每个测试文件自己写 engine / session / 假 Redis、要下载模型才能跑、Celery 在 teardown 时去探测 broker
(没有 broker 时每个用例多等好几秒)。CI 没有门禁, 本地能跑不等于 CI 能过。

## 决策

**本地零依赖可跑, CI 覆盖真实依赖。**

1. **一次性数据库**: 测试启动时 (`conftest_plugins.prepare_test_environment`) 对没设置的依赖变量给默认值 ——
   `DATABASE_URL` 指向一个临时目录里的 SQLite, 用应用自己的 `init_db_sync()` 建表 + 写字典数据;
   每条用例结束后清空业务表并重置进程内状态 (缓存、限流窗口、令牌黑名单)。
   环境里已经设了 `DATABASE_URL` 就尊重它: CI 里是 PostgreSQL (先 `alembic upgrade head` 和 `alembic check`), 所以迁移和 pgvector 的 SQL 也被测到。
2. **Redis / Celery 可替换**: 默认让应用走「Redis 不可用」的进程内降级, 需要 Redis 路径的用例申请 `redis_backend`
   (fakeredis; 设了 `TEST_REDIS_URL` 就是真 Redis)。`mock_celery_module` (`api_client` 自带) 把 Celery 钉成不可用 ——
   不探测、不连接 broker, 文档当场处理、审计直接写库; CI 里 broker 是进程内的 `memory://`, 测试不会往真实队列里投任务。
3. **不联网**: embedding 用字面哈希, LLM 用 `MockLLMProvider`, 需要真实模型的测试显式打开 (`RAG_EVAL_PROVIDERS`) 并走离线缓存。
4. **fixture 插件化**: 公共 fixture 在 `test-platform/conftest_plugins/` (db / redis / auth / data / factory / api_client),
   `backend/tests/conftest.py` 按 `project_config.yaml` 注册 —— 换一个项目只改 yaml, 测试文件里不许再手写 engine / session / 假 Redis。
5. **质量门禁都在 CI 里, 都能阻断**: ruff、mypy 基线 (只减不增)、覆盖率下限、20 个随机种子的全量运行、
   检索质量评估集的阈值 (见 ADR-0002)、镜像构建。

## 备选方案

- **只用 PostgreSQL 跑测试 (testcontainers)**: 本地要有 Docker, 反馈慢; SQLite 路径是开发默认路径, 本来就该被测到。
- **只用 SQLite**: pgvector 的 SQL 行为 (HNSW、`<=>` 操作符、列维度) 测不到, 所以 CI 矩阵里保留 PostgreSQL + Redis。
- **每条用例建一个新库**: 慢; 清表足够, 前提是用例不依赖自增 id 的具体值。

## 影响

- 测试的执行顺序无关: 每条用例从干净的状态开始, `--ff` / `--nf` / 随机种子都是安全的。
- 用例里不要写死 id、不要依赖别的用例留下的数据。
- 两种数据库的差异 (类型、`null` 排序、JSON 列) 在 CI 的 PostgreSQL 那一列上暴露; 本地红了先看是不是只在 SQLite 上成立。

# CI 操作手册 (CI Playbook)

对应流水线文件 [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) (以仓库里的文件为准, 这里不保留快照)。
原则一句话: **任何一步失败, CI 就是红的** —— 没有 `continue-on-error`, 没有 `|| true`。

## 1. 触发与并发

| 事件 | 触发 | 说明 |
|---|---|---|
| push 到 `main` / `master` / `dev` | 是 | |
| 指向这三个分支的 pull_request | 是 | fork 的 PR 不跑 docker 这一步 (不消耗对方额度, 也不暴露任何 secret) |
| 手动 (`workflow_dispatch`) | 是 | |

同一个分支上连续 push, 前一次还在跑的会被取消 (`concurrency.group = ci-<ref>`), 只留最新的一次。

另外两条流水线: `dependency-refresh.yml` (每周重编译锁定文件, 开 PR) 和 `load-test.yml` (手动触发的 locust 压测)。

## 2. 四个 Job

```text
lint ──► typecheck ──► test (3.11, 3.12 并行) ──► docker
```

| Job | 做什么 | 失败意味着 |
|---|---|---|
| **lint** | 装锁定文件里那个版本的 ruff; `ruff check backend test-platform` + `ruff format --check` | 有 lint 错误或没格式化 |
| **typecheck** | 装运行时依赖后 `python scripts/typecheck.py` (在 `backend/` 下): mypy 的报错和 `backend/mypy-baseline.txt` 逐条比对 | 出现基线以外的新错误, 或者基线里有已经修掉的条目 (该 `--update`) |
| **test** | 在 service 容器 `pgvector/pgvector:pg16` + `redis:7-alpine` 上: `alembic upgrade head` → `alembic check` → `python -m pytest` (读 `backend/pytest.ini` 的全部 addopts) | 迁移跑不通、模型和迁移不一致、任何用例失败、覆盖率低于 `pyproject.toml` 的及格线 |
| **docker** | `docker/build-push-action` 构建 `api` 和 `worker` 两个 target, 不推送; api 镜像 ≥ 500 MB 失败 | 镜像构建失败, 或者把 torch 这类模型依赖带进了默认镜像 (只允许进 `INSTALL_ML=1` 的镜像) |

test job 的环境: `DATABASE_URL` 指向 PostgreSQL, `TEST_REDIS_URL=redis://localhost:6379/15`, Celery 用 `memory://` broker,
`LLM_PROVIDER=mock`, `HF_HUB_OFFLINE=1` —— 测试不下载模型、不调外部 API。变量名必须和 `backend/app/core/config.py` 的 `Settings` 一致。

## 3. 本地复现

```bash
# 仓库根目录: lint
ruff check backend test-platform --config pyproject.toml
ruff format --check backend test-platform --config pyproject.toml

# typecheck (任意目录都行)
python backend/scripts/typecheck.py

# 和 CI 同一条件跑测试: 起依赖, 迁移, 再带上和 CI 相同的环境变量
docker compose up -d postgres redis
cd backend && python -m app.migrate
DATABASE_URL=postgresql+asyncpg://rag_user:rag_dev_password@localhost:5432/rag_system \
DATABASE_SYNC_URL=postgresql+psycopg2://rag_user:rag_dev_password@localhost:5432/rag_system \
TEST_REDIS_URL=redis://localhost:6379/15 python -m pytest
```

「本地过、CI 挂」时按顺序查:

1. **数据库差异**: 本地默认是 SQLite, CI 是 PostgreSQL。类型、`null` 的排序、JSON 列、pgvector 的 SQL 行为不同 ——
   在本地用上面那条 PostgreSQL 命令复现。列的维度 (`vector(n)`) 和 `EMBEDDING_DEFAULT_DIM` 不一致只会在 PostgreSQL 上暴露。
2. **模型 / 迁移漂移**: `alembic check` 失败说明改了实体没写迁移。
3. **依赖版本**: CI 装的是 `requirements-dev-linux.txt` (linux/x86_64 锁定), 本地的包可能更新。
4. **随机顺序**: 开发依赖里装了 `pytest-randomly`, 每次 pytest 都按随机顺序跑 (种子在输出开头)。发版前会用 20 个种子各跑一遍;
   某个种子挂了就用 `python -m pytest -p randomly --randomly-seed=<种子>` 复现 —— 顺序相关的失败几乎都是用例之间留了数据, 见 TEST_DESIGN 第 3 节。
5. **联网**: CI 是离线的, 任何想下载模型的用例都会失败或超时。

## 4. 报告

test job 结束后 (无论成败) 上传 `pytest-reports-py<版本>` artifact (保留 14 天): `backend/reports/test-results.xml` (JUnit)、
`backend/reports/coverage.xml` (Cobertura)、`backend/htmlcov/` (行级覆盖)。`test-results.xml` 可以直接交给 Allure / Jenkins 渲染。

## 5. 常见故障

| 现象 | 根因 | 修复 |
|---|---|---|
| `alembic upgrade head` 报 `extension "vector" is not available` | service 镜像不是 pgvector | 用 `pgvector/pgvector:pg16` |
| `alembic check` 失败 | 改了实体没写迁移, 或迁移和实体不一致 | `alembic revision --autogenerate`, 检查生成的脚本 |
| lint 加载不了配置 | `pyproject.toml` 里有 ruff 不认识的键 | 去掉; 以前这里带 `continue-on-error`, 所以一直是绿的 |
| 某条用例在 PostgreSQL 上 500 | 用了 SQLite 允许、PostgreSQL 不允许的写法 (例如 JSON 列当字符串比较) | 用 dialect 无关的写法, 或在实体层处理 |
| typecheck 说基线里有条目没再出现 | 修掉了一批类型错误 | `python backend/scripts/typecheck.py --update`, 把基线一起提交 |
| api 镜像超过 500 MB | 默认镜像里进了 torch / sentence-transformers | 只在 `INSTALL_ML=1` 时安装它们 |
| 测试进程内存耗尽 (argon2 报 Memory allocation error) | 同时跑了太多 pytest 进程 | 最多 2 个并行 |

# RAG-PY 运维手册

面向把 RAG-PY 部署起来并让它稳定运行的人: 配置、启动、迁移、探针、监控、日常故障处理。
接口层面的说明看交互式文档 (`/docs`), 系统结构和代码组织看 [architecture.md](architecture.md)。

## 1. 组成

| 组件 | 作用 | 必需 |
| --- | --- | --- |
| **api** (uvicorn) | HTTP 接口: 知识库 / 文档 / 检索 / 问答 / 集成 webhook | 是 |
| **celery-worker** | 后台任务: 大文档解析、审计日志写入、卡死文档重排 | 否 (没有它大文档在请求里处理, 审计直接写库) |
| **celery-beat** | 定时任务: 每 10 分钟把卡在 processing 的文档重新入队 | 否 |
| **PostgreSQL + pgvector** | 业务数据 + 向量 (`chunks.embedding`) | 是 (开发可以用 SQLite) |
| **Redis** | 限流窗口、令牌黑名单、幂等键、缓存、Celery broker | 否 (不可用时全部自动降级为进程内状态) |

降级的代价要说清楚: 没有 Redis 时限流窗口和令牌黑名单是**每个进程各一份**的 —— 多进程 / 多副本部署必须配 Redis,
否则退出登录的令牌在别的进程里仍然有效, 限流额度会变成「阈值 × 进程数」。

## 2. 配置

全部配置项、默认值和说明见 [`backend/.env.example`](../backend/.env.example)。
优先级: 环境变量 > `backend/.env` > 代码默认值。

启动时的硬校验 (不满足进程直接起不来, 报错里写明缺什么):

| 规则 | development / test | 其它 (production / staging ...) |
| --- | --- | --- |
| `SECRET_KEY` 为空 | 拒绝 | 拒绝 |
| `SECRET_KEY` 是占位符或短于 32 字节 | 允许 | 拒绝 |
| `APP_DEBUG=true` | 允许 | 拒绝 |
| embedding 是内置的字面哈希向量 (`EMBEDDING_PROVIDER=auto` 没配 API, 或 `hash`) | 允许 (提醒一次) | 拒绝, 除非 `EMBEDDING_ALLOW_HASH=true` |

生成密钥: `python -c "import secrets; print(secrets.token_hex(32))"`。

### 2.1 Embedding

所有知识库共用一套 embedding, 由 `EMBEDDING_PROVIDER` 决定:

| 取值 | 是什么 | 适合 |
| --- | --- | --- |
| `auto` (默认) | 配了 `EMBEDDING_API_URL` 就是 `remote_api`, 否则 `hash` | 本地开发 |
| `hash` | 字符 n-gram 哈希向量: 不联网、不装模型, 但**没有语义** (换种说法就检索不到) | 开发、测试 |
| `local_model` | 进程内加载 sentence-transformers 模型, 默认 `BAAI/bge-small-zh-v1.5` (512 维) | 单机部署、内网、不想按调用付费 |
| `remote_api` | OpenAI / SiliconFlow 等兼容的 HTTP Embedding API | 大多数生产部署 |

`local_model` 需要 `pip install sentence-transformers` (镜像是 `INSTALL_ML=1` 构建), 第一次使用会下载模型 (~100 MB):
访问不了 huggingface.co 就把 `HF_ENDPOINT` 指向镜像站。问题会自动加上 BGE 的检索指令, 文档不加。

**相关性下限按 embedding 分别标定** (`RAG_MIN_SCORE`): hash 0.35, `local_model` (bge-small-zh-v1.5) 0.45 是内置值;
远程模型的分数分布各不相同, 部署后先跑 `python -m app.cli eval` 看报告里的分数分布, 再用
`RAG_MIN_SCORE_OVERRIDES=remote_api/<模型名>=0.xx` 写定。下限太低: 没有答案的问题也被硬答; 太高: 该答的拒答。

**知识库记着自己用的是哪套 embedding** (`knowledge_bases.embedding_model` 存 `provider/模型` 指纹)。
换了 embedding 之后不用手动重建: 下一次检索或入库时发现指纹对不上, 旧向量自动清掉按新模型重算。
例外是维度变了 (PostgreSQL 的列类型是 `vector(n)`), 要先改列 —— 见第 10 节。

反代后面 (`nginx` / `traefik` / 云负载均衡) 必须设置 `TRUSTED_PROXY_ENABLED=true` 和 `TRUSTED_PROXY_IPS`,
否则所有请求的客户端 IP 都是代理地址, 限流会把所有人算成同一个客户端。

## 3. 启动

### 3.1 本地开发 (SQLite, 不需要 Docker)

```bash
cd backend
pip install -r requirements-dev.txt
cp .env.example .env                      # 按需修改
python -m uvicorn app.main:app --reload --port 8000
```

SQLite 模式下表结构在启动时按模型自动创建 / 补列, 不需要跑迁移。要试 PostgreSQL:

```bash
docker compose up -d postgres redis       # 只起依赖, API 仍在宿主机上跑
python -m app.migrate                     # 建表 (alembic upgrade head)
```

### 3.2 Docker Compose (整套)

```bash
cp .env.example .env                      # 至少改 POSTGRES_PASSWORD
docker compose --profile full up -d --build
```

`APP_ENV=production` 之前先定好 embedding (第 2.1 节): 默认的字面哈希向量在生产环境会被拒绝启动。
本地模型用 `INSTALL_ML=1` 构建 (`docker compose --profile full build --build-arg ...` 不用记, 写在 `.env` 里即可),
模型缓存在命名卷 `model_cache` 里, 重建容器不用重新下载。

启动顺序由 compose 保证: postgres / redis 就绪 → **migrate** 跑完迁移并退出 → api / worker / beat 启动。
常用: `docker compose --profile full ps`、`logs -f api`、`down` (加 `-v` 连数据一起删)。

服务没有固定容器名, 端口和口令都来自 `.env`, 所以可以和另一套并存:
`docker compose -p ragpy2 --env-file .env.test --profile full up -d`。

### 3.3 不用 Compose 的部署

同一个镜像 (`docker/Dockerfile`, 目标 `api` 或 `worker`), 三种进程:

```bash
docker build -f docker/Dockerfile --target api backend -t rag-py-backend:api

# 1) 迁移 (每次发布一次, 不要和多个实例同时启动混在一起)
docker run --rm --env-file .env rag-py-backend:api python -m app.migrate
# 2) API (无状态, 按需多副本; 多副本必须配 Redis)
docker run -d -p 8000:8000 --env-file .env rag-py-backend:api
# 3) Worker + Beat (各一个即可; worker 可以多开)
docker run -d --env-file .env rag-py-backend:api celery -A app.core.celery_app worker --loglevel=info --concurrency=2
docker run -d --env-file .env rag-py-backend:api celery -A app.core.celery_app beat --loglevel=info --schedule /tmp/celerybeat-schedule
```

镜像以非 root 用户 (uid 10001) 运行, 上传文件写在 `/app/data`, 需要持久化就挂一个卷到那里。
需要在本进程里加载本地 embedding / 重排模型时, 用 `--build-arg INSTALL_ML=1` 构建 (镜像大 1 GB 以上),
再把模型缓存目录 `/app/.cache` 也挂成卷, 并且 `HF_HOME=/app/.cache/huggingface`。

## 4. 数据库迁移

表结构由 Alembic 管理 (`backend/alembic/versions/`)。PostgreSQL 上**只**通过迁移变更, 应用启动时只检查:

```bash
python -m app.migrate              # alembic upgrade head
python -m app.migrate --status     # 当前版本、是否最新
```

- 没迁移到最新时应用照样启动, 但 `GET /health/readiness` 返回 503 (`schema` 检查项不是 ok) —— 把它配成就绪探针,
  没迁移完的实例就不会接到流量。
- `RUN_MIGRATIONS_ON_STARTUP=true` 可以让启动时自动迁移, **只适合单实例**; 多个实例同时启动会抢迁移。
- 回滚: `alembic downgrade <revision>` (在 backend/ 下执行, 需要能连库)。发布前先在测试库上演练一遍升级 + 回滚。

## 5. 探针

| 端点 | 语义 | 建议配置 |
| --- | --- | --- |
| `GET /health/liveness` | 进程活着就行, 不碰任何依赖 | liveness: 每 10s, 超时 3s, 连续 3 次失败重启 |
| `GET /health/readiness` | 依赖检查: database / schema / redis / celery / metrics; 全部就绪 200, 否则 503 | readiness: 每 10s, 超时 5s, startPeriod 30s |
| `GET /health` | 同 readiness 的信息外加连接池等详情 | 人工排查用 |

`readiness` 的每个检查都有超时 (`HEALTH_CHECK_TIMEOUT_SECONDS`), 依赖卡住时探针不会跟着挂住。
Celery 没有在线 worker 时 `celery` 检查项是 `no_workers`; worker 在线但没有消费全部队列时是 `queues_uncovered: <队列名>`
(路由到那些队列的审计 / 文档任务不会被处理) —— 两种情况都**不影响就绪**, 但要靠告警发现。

两个探针都不限流 (`/health/*` 在限流白名单里), 所以 k8s 的高频轮询不会把探针打成 429。

停掉 Redis 时 readiness 在 1 秒左右返回 503 (`HEALTH_CHECK_TIMEOUT_SECONDS`), liveness 始终 200, 业务接口照常可用。

### 5.1 部署后验收

`test-platform/scripts/verify_runtime.py` 走真实 HTTP 把关键行为和历次安全修复实际跑一遍 (越权隔离、令牌伪造、
限流绕过、上传校验、审计脱敏、重启后删除语义、worker 是否真的在处理……), 约 3 分钟:

```bash
python test-platform/scripts/verify_runtime.py --base-url http://127.0.0.1:8000 --db postgresql://user:pass@host:5432/rag_system
python test-platform/scripts/verify_runtime.py --base-url ... --db ... --stage before_restart
# 重启服务
python test-platform/scripts/verify_runtime.py --base-url ... --db ... --stage after_restart
```

`--db` 是服务端用的数据库 (SQLite 路径或连接串), 脚本要直接查库核对。它会在目标库里创建带时间戳的用户 / 知识库 / 文档,
只对测试和演示环境使用。

## 6. 监控

指标端点 `GET /health/metrics` (Prometheus 文本格式, 不需要登录)。

| 指标 | 含义 |
| --- | --- |
| `rag_http_requests_total{method,path,status}` | 请求数 (`path` 是路由模板, 不含路径参数, 标签不会爆) |
| `rag_http_request_duration_seconds` | 接口延迟直方图 |
| `rag_queries_total{kb_id,provider}` / `rag_query_duration_seconds` | 问答次数 / 端到端延迟 |
| `rag_retrieval_duration_seconds` / `rag_llm_duration_seconds` | 检索 / 生成各自的延迟 |
| `rag_documents_processed_total{status}` / `rag_documents_stuck` | 文档处理结果 / 卡住的文档数 |
| `rag_celery_workers` / `rag_celery_broker_up` / `rag_celery_queue_backlog{queue}` | 在线 worker 数 / broker 是否可达 / 各队列积压的任务数 (后台每 30 秒探测一次) |
| `rag_audit_writes_total{mode}` | 审计写入: `celery` 经队列 / `db` 直接写库 / `dropped` 被丢弃 |
| `rag_db_pool_in_use` / `rag_db_pool_size` | 连接池使用 (仅 PostgreSQL) |
| `rag_active_users` / `rag_cache_hit_rate{cache_type}` | 活跃用户 / 缓存命中率 |

告警规则在 [`monitoring/prometheus-alerts.yml`](../monitoring/prometheus-alerts.yml) (抓取配置写在该文件头部),
覆盖: 目标失联、broker 不可达、没有 worker、5xx 比例、接口 / LLM 延迟、文档卡死 / 失败率、审计被丢弃、连接池将满。
阈值按实际流量调。

## 7. 日志与审计

- 应用日志: 控制台 + `data/rag_system.log` (相对于工作目录, 10 MB 轮转, 保留 5 份)。`APP_DEBUG=true` 才打印 SQL。
- 审计日志: 表 `audit_logs` (谁、何时、哪个接口、状态码、脱敏后的请求体)。密码 / 令牌等字段写入前被打码,
  webhook 路径里的令牌被替换成 `***`。
- 审计写入路径: 有 worker 在线 → 经 Celery 队列; 没有 → 直接写库; 待写入数超过上限 → 丢弃并计数
  (`rag_audit_writes_total{mode="dropped"}`, 已配有 critical 告警)。关掉 worker 不会丢审计, 但会占用请求进程的连接。
- 审计表只增不减。beat 每天 03:00 跑 `cleanup_old_audit_logs` 清掉 90 天前的记录 (保留期按合规要求调整);
  需要留档的在此之前导出。

## 8. 运维命令

都在 `backend/` 下执行, 读同一套环境变量 / `.env`:

| 命令 | 用途 |
| --- | --- |
| `python -m app.cli status` | 环境、数据库、当前 embedding、分块策略、限流开关、LLM provider、schema 版本、卡住的文档数 |
| `python -m app.cli requeue-stuck` | 把卡在 processing 超过 `DOCUMENT_STUCK_SECONDS` 的文档重新处理 (beat 每 10 分钟也会自动做) |
| `python -m app.cli reindex [--kb ID] [--dim N]` | 重建向量 (换了 embedding 模型 / 从旧版本升级后; 指纹对不上的库平时也会自动重建, 这是主动一次性做完) |
| `python -m app.cli eval [--provider P] [--json 文件]` | 检索质量评估: 在临时知识库上跑 `evaluation/retrieval_eval.yaml`, 打印 recall@k / MRR / nDCG / 拒答率和分数分布, 低于门禁退出码 1。换了模型或检索参数前后各跑一次对比 |
| `celery -A app.core.celery_app inspect ping` / `inspect active` | 哪些 worker 在线 / 正在执行什么 |
| `python scripts/typecheck.py` | 本地跑 CI 同款的 mypy 基线检查 |

## 9. 常见故障

| 现象 | 先看 | 处理 |
| --- | --- | --- |
| 进程起不来, 日志里有 `不允许这个配置` | 报错里列的配置项 | 按第 2 节设置 `SECRET_KEY` / `APP_DEBUG` |
| `/health/readiness` 503, `schema` 不是 ok | `python -m app.migrate --status` | 跑 `python -m app.migrate`; 多实例时确认没有实例在启动时抢迁移 |
| `/health/readiness` 503, `redis` 不是 ok | Redis 是否在跑、`REDIS_URL` | 恢复 Redis; 期间服务仍可用但限流 / 黑名单是进程内的 |
| 文档一直是 `processing` | `rag_celery_workers`、`celery inspect ping`、就绪检查里的 `celery` 项 | 起 worker; 起来后 `python -m app.cli requeue-stuck`。显示 `queues_uncovered` 说明 worker 启动时没有消费对应的队列 (不带 `-Q` 启动就会消费全部) |
| 文档 `failed` | `GET /api/v1/knowledge-bases/{kb}/documents/{id}` 的 `error_message` | 按原因处理 (文件损坏、embedding 服务不可用、不支持的编码) 后重新上传 |
| 问答总是「未能检索到足够的相关信息」 | `python -m app.cli status` 看 embedding; `python -m app.cli eval` 看分数分布 | 用的是字面哈希向量 (`hash`) 话语义能力很弱, 换成真实模型; 相关性下限对该模型太高的话用 `RAG_MIN_SCORE_OVERRIDES` 按 provider 调 |
| 没有答案的问题也被硬答 | `python -m app.cli eval` 报告里「无关查询最高」 | 下限对该模型太低, 调高 (`RAG_MIN_SCORE_OVERRIDES`), 用报告里的分数分布取「答对最低」和「无关最高」之间 |
| 文档 `failed`, 原因是「向量维度对不上」 | `EMBEDDING_DEFAULT_DIM` 和模型的维度 | 模型换了维度: PostgreSQL 上先 `python -m app.cli reindex --dim N` 改列再重建 (第 10 节); SQLite 没有列类型限制, 不会遇到 |
| 一登录就 429 | 是否刚做过失败尝试 | 同一「用户名 + IP」连续失败 `LOGIN_MAX_FAILURES` 次会锁定 `LOGIN_LOCKOUT_SECONDS` 秒, 等锁过期 |
| 所有用户同时被限流 | 是否在反向代理后面 | 设置 `TRUSTED_PROXY_ENABLED` / `TRUSTED_PROXY_IPS` |
| 上传返回 413 / 415 | `MAX_UPLOAD_SIZE`、支持的扩展名 | 调大上限; 类型不支持就先转成文本 / PDF / Markdown / docx |

## 10. 发布与升级

1. 备份: `pg_dump` 一个快照; 上传目录 (`UPLOAD_DIR`) 一并备份。Redis 里只有缓存 / 队列 / 短期状态, 不需要备份。
2. 构建 / 拉取新镜像。
3. 跑迁移 (`python -m app.migrate`), 确认 `--status` 是最新。
4. 滚动重启 api (多副本时逐个来), 再重启 worker 和 beat, 让它们用上新代码。
5. 验证: `GET /health/readiness` 为 200; 发一条问答; 看 `rag_http_requests_total{status=~"5.."}` 有没有上涨。

**换 embedding 模型**是例外, 不只是发布: 新旧向量不能混用。流程:

1. 停写 (或安排在维护窗口)。
2. 改配置: `EMBEDDING_PROVIDER` / `EMBEDDING_API_URL` / `EMBEDDING_MODEL` / `EMBEDDING_LOCAL_MODEL`, 以及 `EMBEDDING_DEFAULT_DIM`。
3. 维度变了 (PostgreSQL 的列类型是 `vector(n)`): `python -m app.cli reindex --dim N` 改列。
   只改了配置、没改列的时候, `/health/readiness` 的 `schema` 项会直接写明这一点 (返回 503, 实例接不到流量),
   compose 里的 `migrate` 服务也会以同样的提示退出。
4. 重建向量: 每个知识库在下一次检索 / 入库时会发现指纹对不上并自动重算; 想一次性做完就 `python -m app.cli reindex`。
5. `python -m app.cli eval` 确认新模型的相关性下限 (内置值只对 hash 和 bge-small-zh-v1.5 标定过), 必要时设 `RAG_MIN_SCORE_OVERRIDES`。
6. 抽查问答质量 → 恢复写入。知识库很大时重建要跑一段时间。

## 11. 上线前检查单

- [ ] `APP_ENV=production`, `APP_DEBUG=false`, `SECRET_KEY` 是新生成的随机值 (没写进任何仓库文件)
- [ ] embedding 是真实模型 (`remote_api` / `local_model`); `python -m app.cli eval` 在当前模型上跑过, 指标在门禁之上, 相关性下限已按它标定
- [ ] `DATABASE_URL` / `DATABASE_SYNC_URL` 用的是最小权限的数据库账号, 口令不在 compose 文件里写死
- [ ] 反向代理: `TRUSTED_PROXY_ENABLED=true` + `TRUSTED_PROXY_IPS`; 对外只暴露 80/443, 8000 不直连
- [ ] `CORS_ORIGINS` 只列实际的前端域名
- [ ] 就绪探针指向 `/health/readiness`, 存活探针指向 `/health/liveness`
- [ ] Prometheus 已抓取 `/health/metrics`, `monitoring/prometheus-alerts.yml` 已加载
- [ ] worker + beat 在跑 (否则大文档占用请求进程、审计直接写库)
- [ ] webhook 令牌按渠道单独签发, 不再用的及时吊销 (`DELETE /api/v1/integration/channels/{kb_id}/{channel_id}`)
- [ ] `pg_dump` 定时任务已配置, 并且实际恢复过一次

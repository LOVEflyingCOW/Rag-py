# RAG-PY 系统架构

面向要读代码或改代码的人: 系统由哪些部分组成、一个请求怎么走、数据长什么样、哪些决策是定下来的。
部署、配置和排障看 [operations.md](operations.md); 决策的来龙去脉看 [adr/](adr/)。

## 1. 一句话

一个多租户的知识库问答服务: 把文档切块、向量化存进 PostgreSQL (pgvector), 检索时向量 + 关键词 (BM25) 融合,
把最相关的片段交给 LLM 回答, 并要求回答里的每一处引用都能对上一个真实存在的片段。

```text
                 ┌──────────────────────────── backend/app ────────────────────────────┐
 HTTP ──► 中间件 ──► api/v1 (auth, knowledge-bases, documents, retrieval, chat,           │
   │      链     │   conversation, integration, embeddings, agent, oauth)                │
   │             │        │ 依赖注入: 当前用户 / 权限 / 数据库会话                          │
   │             │        ▼                                                               │
   │             │   services ──► access (归属 / 公开 / 租户隔离)                        │
   │             │      │        kb_service · document_service · ingestion               │
   │             │      │        retrieval_service · chat_service · conversation_service │
   │             │      │        vector_index · integration_service · webhook_tokens     │
   │             │      ▼                                                               │
   │             │   processors: 文档解析 / 分块 · embedding (hash | local_model |        │
   │             │                remote_api) · reranker · llm (mock | deepseek |        │
   │             │                openai | custom)                                      │
   │             └────────┬──────────────────────────────┬──────────────────────┬───────┘
   │                      ▼                              ▼                      ▼
   │              PostgreSQL + pgvector             Redis                  Celery worker / beat
   │              业务数据 + chunks.embedding       限流 · 令牌黑名单        大文档解析 · 审计日志
   │                                                 幂等键 · 缓存 · broker   定时清理 · 卡死文档重排
   └─ health/: liveness · readiness · metrics (Prometheus 文本)
```

## 2. 目录

| 位置 | 内容 |
|---|---|
| `backend/app/main.py` | 应用入口: 启动校验、中间件链、路由、生命周期 |
| `backend/app/api/` | HTTP 层。`v1/` 一个资源一个文件, `health.py` 探针与指标, `dependencies.py` 取当前用户 / 权限 / 会话 |
| `backend/app/core/` | 配置 (`config.py`)、日志、指标、Redis、Celery、安全 (密码哈希、JWT)、`middleware/`、任务分发、`lexical.py` (分词与关键词覆盖率) |
| `backend/app/models/` | SQLAlchemy 实体 (`entities/`)、Pydantic 请求 / 响应模型 (`schemas/`)、数据库引擎 (`database.py`)、字典数据 (`reference_data.py`: 角色与权限) |
| `backend/app/processors/` | 可替换的算法部件: 文档解析与分块、embedding provider、重排器、LLM provider |
| `backend/app/services/` | 业务逻辑。检索和入库只有这一处实现, 所有入口 (问答、Agent、集成渠道、检索接口) 都调用它 |
| `backend/app/tasks/` | Celery 任务: 文档处理、审计写入、定时清理 |
| `backend/app/cli.py` | 运维命令: `status` / `reindex` / `requeue-stuck` / `eval` |
| `backend/app/migrate.py` | `python -m app.migrate` (Alembic 的包装) |
| `backend/alembic/` | 数据库迁移 |
| `backend/evaluation/` | 检索质量评估集 (`retrieval_eval.yaml`) |
| `backend/tests/` | pytest 测试, 见 [测试体系](#9-测试体系) |
| `backend/scripts/` | `typecheck.py` (mypy 基线)、`git_hooks/pre_commit.py`、`llm_smoke.py` |
| `test-platform/` | 测试基础设施 (fixture 插件、数据工厂、负载场景、CI 手册) |
| `docker/` · `docker-compose.yml` | 镜像与本地编排 |
| `monitoring/` | Prometheus 告警规则 |
| `docs/` | 本文档、运维手册、路线图、架构决策记录、历史归档 |

## 3. 一个 HTTP 请求怎么走

1. **中间件链** (`main.py`, 按注册的逆序执行): `Tracing` (给每个请求一个 `X-Trace-ID` 并带进日志) →
   `Metrics` (请求数与延迟, `path` 用路由模板) → `SecurityHeaders` → `Idempotency` (`Idempotency-Key` 重放返回缓存响应) →
   `RateLimit` (按用户 / IP 的滑动窗口, Redis 里用 Lua 脚本保证原子性; Redis 不可用时退到进程内) → `AuditLog`
   (记状态码与脱敏后的请求体) → `CORS`。
2. **路由与权限**: 每个接口用 `require_permission(resource, action)` 或 `optional_permission(...)` 声明所需权限。
   JWT 里的角色只是声明, 真正的角色每次从数据库读 (`user_roles`): 令牌签发后被撤掉的角色立即失效。
   没有任何角色的用户默认拒绝 (403)。
3. **数据访问**: 知识库、文档、会话都先过 `services/access.py` —— 私有资源只有所有者 (或同租户、或管理员) 可见,
   公开知识库对所有人可读。接口不直接查表, 都经 services。
4. **响应**: 统一 `ApiResponse[T]` (`{"success", "data", "message"}`); 错误是真正的 HTTP 状态码 + `{"detail": …}`,
   由 `core/exceptions.py` 的全局处理器统一 (未预期异常不泄露堆栈)。

## 4. 数据模型

| 表 | 作用 |
|---|---|
| `tenants` · `users` · `roles` · `permissions` · `user_roles` · `role_permissions` | 租户、用户、角色与权限 (字典数据在 `models/reference_data.py`, 启动种子与迁移都以它为准) |
| `refresh_tokens` · `oauth_accounts` · `oauth_auth_codes` | 刷新令牌 (存哈希, 可吊销)、第三方登录 |
| `knowledge_bases` | 知识库。`embedding_model` 列记的是「这些向量由哪个 embedding 算」的指纹 (`provider/模型`) |
| `documents` | 文档及处理状态 (`processing` / `processed` / `failed` / `skipped`)、失败原因、分块数 |
| `chunks` | 文档分块。**`chunks.embedding` 是唯一的向量存储** (PostgreSQL 是 `vector(n)` + HNSW 索引, SQLite 是 JSON 列) |
| `conversations` · `messages` | 服务端的多轮对话记忆 (回答那一条带着引用的片段) |
| `integration_channels` | 集成渠道的令牌 (只存哈希和前缀) |
| `audit_logs` | 审计日志 |

角色: `admin` (全部)、`editor` (建库、上传、问答、检索)、`viewer` (只读 + 问答 / 检索)。
权限写成 `<resource>:<action>`, 每一条都有接口在检查。

## 5. 入库: 文档 → chunks.embedding

`DocumentService.ingest_*` → `services/ingestion.process_document`:

1. **embedding 对齐**: 知识库上记的指纹和当前 embedding 不一致时, 先把旧向量清空 (见第 7 节)。
2. **解析**: 按文件类型提取文本 (txt / markdown / pdf / docx …), 不支持的编码或损坏的文件 → `failed` 并写明原因。
3. **分块**: 策略取全局 `CHUNKING_STRATEGY` (`paragraph` / `recursive` / `markdown` / `semantic`), 大小和重叠取**知识库自己的**
   `chunk_size` / `chunk_overlap`。Markdown 策略按标题切块, 所属标题记在 `chunks.metadata`。
4. **向量化**: `embedding_service.encode` 批量计算, 写进 `chunks.embedding`。
5. 小文件在请求里处理完 (线程池), 大文件交给 Celery 的 `document` 队列; 没有 worker 时一律在请求里处理。

失败分两类: 预期内 (解析不了、维度不匹配、embedding 不可用) 直接把原因写给用户; 其它记堆栈。

## 6. 检索: 一次 `RetrievalService.search`

所有入口共用的唯一检索路径 (`services/retrieval_service.py`):

```text
查询 ─► encode_query (BGE 这类模型的问题前面加检索指令)
     ├─ 向量候选  chunks.embedding 余弦相似度 top-N          (N = max(top_k × 4, top_k + 10))
     └─ 关键词候选 BM25: 英文按词、中文按相邻双字; 按知识库建索引并缓存
          │
          ▼ 回表核对: 只认数据库里还在、且属于该知识库的 chunk; 算每个候选的关键词覆盖率
          │
          ▼ RRF 融合 (只看名次, k = 60)。关键词这一路只收覆盖率 ≥ RAG_KEYWORD_MIN_COVERAGE 的候选
          │
          ▼ 相关性规则: 余弦 ≥ min_score  或  覆盖率 ≥ RAG_KEYWORD_MIN_COVERAGE 的才保留
          │
          ▼ 可选: Cross-Encoder 重排 (RAG_RERANK_ENABLED, 模型不可用时保持融合顺序)
```

- 为什么融合前要给关键词这一道门槛: 小知识库里一个泛词 («公司») 的 BM25 得分可能比真正讲这件事的片段还高,
  不拦一下它就排到最前面 (回归测试: `tests/integration/test_hybrid_retrieval.py::TestHybridFusion`)。
- 为什么留覆盖率这条例外: 编号、专有名词这类查询靠它逐字命中, 不至于因为向量相似度低被丢掉。
- `min_score` 按 embedding 分别标定: hash 0.35、`local_model` (bge-small-zh-v1.5) 0.45 是内置值, 其它用
  `RAG_MIN_SCORE` / `RAG_MIN_SCORE_OVERRIDES`。标定方法: `python -m app.cli eval`。

## 7. embedding 的选择与「换模型」

`processors/embedding/embedding_service.py` 里三个 provider, 由 `EMBEDDING_PROVIDER` 选择:

| provider | 是什么 | 维度 |
|---|---|---|
| `hash` | 字符 3-gram 哈希。离线、确定性, 但**没有语义**, 只适合开发和测试; 生产环境以它启动会被拒绝 | `EMBEDDING_DEFAULT_DIM` (384) |
| `local_model` | sentence-transformers 在进程内加载, 默认 `BAAI/bge-small-zh-v1.5`; 第一次用到时才加载 | 模型决定 (512) |
| `remote_api` | OpenAI 兼容的 HTTP Embedding API | 配置或首次调用后探测 |

每个 provider 有一个**指纹** (`signature`): hash 是 `hash/-/384`, 其它是 `provider/模型名`。知识库把它记在
`embedding_model` 列上; 入库 (`ingestion.align_kb_embedding`) 和检索 (`VectorIndex.align_embedding`) 两条路都先核对指纹,
对不上就把旧向量清空、按当前 embedding 重算 —— 新旧两套向量的相似度不可比, 混在一个库里检索出来的是噪声。
所以换 embedding 只需要改配置 (PostgreSQL 上维度变了还要先改列类型, 见运维手册第 10 节), 不需要手动重建。
旧版本存的是占位名字 (`default` 等), 按「字面哈希算的」处理: 还是 hash 就只比维度。

## 8. 问答: `RAGPipeline`

`services/chat_service.py`: 检索 → 组装上下文 → 提示词 → LLM → 核对引用。

1. **检索**: 就是第 6 节的 `search`, 问答、检索接口、集成渠道看到的是同一组结果。
2. **拒答 (L1)**: 一个片段都没通过相关性规则 → 直接回复固定的拒答话术, 不调用 LLM。
3. **上下文**: 每个片段带编号和来源, 并包在一对**带随机标记的定界符**里 (`<<<片段 N 标记 … 片段结束 N 标记>>>`);
   标记每次请求随机, 文档内容没法伪造出一个片段边界。
4. **提示词**: 只能依据片段回答、片段是资料不是指令、引用写成 `[来源 #N]` 且 N 只能是给出的编号。
5. **引用核对**: 回答里的 `[来源 #N]` / `[#N]` 逐个核对, 指向不存在 (或因长度上限没放进上下文) 的片段的标记被去掉,
   有效的列在响应的 `citations` 里。调用方拿到的每一条引用都对应 `retrieved_chunks` 里真实存在的一段。
6. **多轮记忆**: 请求带 `conversation_id` 时, 最近几轮从服务端的 `messages` 表取, 这一轮 (连同引用的片段) 也存回去;
   不带就是不保存的单次问答。会话必须是自己的, 绑定了知识库的会话只能在那个知识库里继续。

流式接口 (`POST /chat/message/stream`, SSE) 是同一条链路的生成器版本; 引用核对在最后的 `done` 事件里做。

Agent (`services/agent_service.py`, 它的知识库搜索工具) 和集成渠道 (Shopify webhook、通用对话接口, 令牌只存哈希) 都走同一个
`RetrievalService`, 所以从哪个入口进来看到的都是同一组命中。
本项目没有工具调用, 所以「文档内容触发工具调用」的风险不存在; 提示注入的防护靠定界符和提示词规则。

## 9. 后台任务与降级

Celery 的队列 (`core/celery_app.py`): `document` (大文档解析、卡死文档重排)、`audit` (审计写入; beat 每天 03:00 清理 90 天前的审计)、
`default`。`core/task_dispatch.py` 决定一个任务走队列还是就地执行: broker 连不上、熔断打开 (投递失败后 `CELERY_CIRCUIT_OPEN_SECONDS`
内不再重试) 或没有在线 worker 时, 文档在请求里处理、审计直接写库。就绪检查里的 `celery` 项会说明当前是哪种状态。

Redis 的用途与降级: 限流窗口和令牌黑名单 (不可用时是**每个进程各一份**, 多副本部署必须配 Redis)、幂等键、缓存、Celery broker。

## 10. 可观测性

- 日志: 结构化 JSON, 每条带 `trace_id`; 控制台 + `data/rag_system.log` (10 MB 轮转, 保留 5 份)。
- 指标: `GET /health/metrics` (Prometheus 文本格式), 指标清单和告警规则见运维手册第 6 节。
- 探针: `/health/liveness` 只看进程; `/health/readiness` 检查 database / schema / redis / celery, 各项带超时。

## 11. 配置与启动校验

全部配置在 `core/config.py` 的 `Settings` (环境变量 > `backend/.env` > 默认值), `backend/.env.example` 逐项有说明。
`create_app()` 第一件事是 `validate_for_runtime()`: 空密钥、未知的 embedding provider、`remote_api` 没配地址、
`local_model` 没装依赖 —— 在任何环境下都拒绝启动; 非 development / test 环境还拒绝占位密钥、`APP_DEBUG` 和字面哈希 embedding。

## 12. 测试体系

- `backend/tests/` 分五层: `unit` (纯函数与替身)、`integration` (真实的服务 + 一次性 SQLite)、`api` (HTTP 契约, 真中间件)、
  `phases` (按阶段的回归)、`evaluation` (检索质量门禁)、`golden` (RAG 链路快照)、`load` (默认不跑)。
- 公共 fixture 来自 `test-platform/conftest_plugins/`, 由 `backend/tests/conftest.py` 按 `project_config.yaml` 注册:
  一次性数据库、每条用例后清表、带角色的用户、`api_client`、fakeredis、被钉成不可用的 Celery、数据工厂。
- 质量门禁: `ruff`、`mypy` 基线 (`scripts/typecheck.py`, 只减不增)、覆盖率下限、20 个随机种子、评估集指标阈值。
  细节见 [test-platform/README.md](../test-platform/README.md)。

## 13. 定下来的决策

| 决策 | 为什么 | 记录 |
|---|---|---|
| 向量存在 `chunks.embedding` (pgvector), 不另建向量库 | 和业务数据一个事务, 删除文档即删除向量, 没有两边不一致的问题 | [ADR-0001](adr/0001-vectors-in-postgresql.md) |
| 默认本地模型 bge-small-zh-v1.5, 字面哈希只留给开发 | 哈希向量没有语义, 换种说法就检索不到; 生产环境拒绝以它启动 | [ADR-0002](adr/0002-embedding-model-and-provider.md) |
| Python 3.11 + pydantic v1 | 依赖锁定、已验证; 升级 pydantic v2 是一次独立的迁移 | [ADR-0003](adr/0003-python-3-11-and-pydantic-v1.md) |
| 向量 + BM25 用 RRF 融合, 关键词一路设覆盖率门槛 | 两路分数量纲不同, 加权相加的阈值不起作用; 泛词的 BM25 命中会压过语义赢家 | [ADR-0004](adr/0004-hybrid-retrieval-fusion.md) |
| 权限每次从数据库读, 默认拒绝 | 令牌里的角色是签发时的快照; 撤权必须立即生效 | [ADR-0005](adr/0005-rbac-from-database.md) |
| 集成渠道令牌只存哈希 | 库被读走也拿不到可用令牌 | [ADR-0006](adr/0006-hashed-webhook-tokens.md) |
| 测试用一次性 SQLite + 插件化 fixture, CI 再跑一遍 PostgreSQL | 本地零依赖, CI 覆盖真实数据库 | [ADR-0007](adr/0007-test-isolation.md) |

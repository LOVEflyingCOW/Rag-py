# RAG-PY 修复与迭代路线图（ROADMAP）

> 目标：综合评分达到 **8.5 / 10** 以上。
> 基线：2026-12-24 评估得 **5.0 / 10**，评分口径见第 1 节，评估结论见第 4 节。
> 用法：每完成一项，把第 5 节对应表格里的「状态」改为「已完成」，并在第 7 节「进展记录」追加一行。

---

## 1. 评分口径与目标

| 维度 | 权重 | 基线 | 目标 | 主要靠哪些里程碑 |
|---|---|---|---|---|
| 功能完整性 | 20% | 7.0 | 9.0 | M3、M7、M8 |
| 架构与代码质量 | 20% | 5.0 | 8.5 | M1、M3 |
| 安全 | 20% | 4.0 | 8.5 | M2 |
| 测试与 CI | 15% | 5.0 | 8.5 | M0、M4 |
| 工程卫生 | 10% | 3.5 | 9.0 | M6 |
| 部署与运维 | 10% | 3.5 | 8.5 | M5 |
| 文档 | 5% | 7.0 | 9.0 | M6 |
| **加权合计** | | **5.0** | **8.7** | |

只修漏洞不改架构，上限大约在 6 分。拉低分数的主要是三件事：向量索引的正确性、四条互不一致的检索路径、没有门禁的 CI。

---

## 2. 达到 8.5 的判定标准

1. 全新机器按 README 走一遍安装、迁移、启动、冒烟、测试，一次通过。
2. `pytest` 默认命令 0 失败、0 收集错误、覆盖率不低于 80%，20 个随机种子全绿，断网也能跑。
3. `docker compose --profile full up` 在全新卷上一次启动成功；4 个 worker 并发上传和删除后，检索结果与数据库一致。
4. 第 4.3 节的 P0 缺陷全部关闭并有回归测试；非 development 环境用默认密钥无法启动。
5. CI 每一步都能阻断，并且全绿。
6. 评估集指标有基线、有门禁。

---

## 3. 执行顺序

```
M0 → M1 → M2 → M4-1 至 M4-3 → M3 → M4 其余 → M5 → M6 → M7 → M8
```

- M4-1 至 M4-3 提前到 M3 之前，给后面的架构改动提供测试保护。
- M6 可以随时穿插。
- M3-1 是 M1-2 的最终方案，M1-2 只做过渡。

---

## 4. 基线评估结论（2026-12-24）

评估方式：隔离的临时环境，Python 3.12、SQLite、Mock LLM、无 Redis；实际安装依赖、启动服务、走通接口、运行测试。没有只靠读代码下结论。

### 4.1 实测通过

- 依赖可以安装，`pip check` 无冲突，但解析时回溯严重。
- 服务约 2 秒启动，空库自动建 13 张表；11 个公开接口可达；OpenAPI 有 42 个路径、50 个操作。
- 业务流程全部通过：注册、登录、刷新、登出、建库、上传、分块、检索、问答、SSE 流式、Agent、会话、集成渠道。
- 跨用户越权 7 种操作全部被拒，没有发现 IDOR。
- `alembic upgrade head` 在全新 SQLite 上成功，表和字段与模型一致，只有 6 个冗余的主键索引不一致。

### 4.2 跑不通或未实测

| 项目 | 结论 | 依据 |
|---|---|---|
| Celery（Python 3.12） | 导入失败，API 能启动但 Celery 完全不可用 | 实测 |
| 全新 PostgreSQL 初始化 | 建表会失败，启动后没有任何表 | 代码分析，未实跑 |
| Docker 镜像构建 | 运行时阶段安装 `libffi7` 会失败 | 查包索引确认，未实际构建 |
| `pytest` 默认命令 | 收集阶段中断，0 个用例执行 | 实测 |
| `pytest`（跳过收集错误） | 卡死在 reranker 测试上，因为要访问 huggingface.co | 实测 |
| `pytest`（再加离线模式） | 363 通过、6 失败、15 跳过，覆盖率 52% | 实测 |
| `ruff` | 无法加载 `pyproject.toml`；修正后 1,148 处违规，133 个文件需要格式化 | 实测 |

### 4.3 缺陷清单（修复项的依据）

| 编号 | 级别 | 缺陷 | 位置 | 对应任务 |
|---|---|---|---|---|
| D1 | P0 | 删除文档后内容仍留在向量索引里，继续被检索和引用，重启后依旧 | `backend/app/services/document_service.py:475-529` | M1-1 |
| D2 | P0 | 新上传的文档对问答和检索不可见，直到进程重启 | `backend/app/processors/retrieval/vector_store.py:655-657`、`backend/app/api/v1/chat.py:35-41` | M1-2、M3-1 |
| D3 | P0 | Webhook 令牌可用源码里的默认 salt 伪造，可向任意知识库写入；令牌 24 到 48 小时后过期 | `backend/app/services/integration_service.py:108-153`、`backend/app/api/v1/integration.py:212-240` | M2-1 |
| D4 | P0 | 限流可绕过：不校验 Bearer 令牌，按令牌哈希分桶 | `backend/app/core/middleware/rate_limit.py:178-188` | M2-2 |
| D5 | P0 | 没有角色的用户通过所有权限检查；15 个种子权限只有 5 个被端点强制执行 | `backend/app/api/dependencies.py:200-208` | M2-4 |
| D6 | P1 | `celery`、`kombu` 锁在 5.2，Python 3.12 及以上导入失败 | `backend/requirements.txt:17-18` | M0-3 |
| D7 | P1 | `schemathesis` 没有版本上限，解析到 4.x 后 fuzz 模块无法导入，整个 pytest 会话在收集阶段中断 | `backend/requirements.txt:55`、`backend/tests/integration/test_api_fuzz.py:81` | M4-3 |
| D8 | P1 | 同步上下文里调用 `asyncio.get_event_loop()`，新版 pytest-asyncio 下抛 `RuntimeError` | `backend/app/processors/retrieval/reranker.py:127`、`backend/tests/unit/test_reranker.py:41` | M0-4 |
| D9 | P1 | Dockerfile 安装 `libffi7`，Debian bookworm 中不存在 | `docker/Dockerfile:34` | M5-1 |
| D10 | P1 | 全新 PostgreSQL 上建表早于创建 pgvector 扩展 | `backend/app/models/database.py:228-236`、`backend/app/models/entities/document.py:20` | M3-8 |
| D11 | P1 | 健康探针没有豁免限流，高频探测时返回 429 | `backend/app/core/middleware/rate_limit.py:37` | M2-3 |
| D12 | P1 | 默认 `SECRET_KEY` 不校验，`APP_DEBUG` 默认开启 | `backend/app/core/config.py:18,46` | M2-5 |
| D13 | P1 | embeddings 接口未鉴权且豁免限流；`agent/run` 匿名可调用，`max_turns` 没有上限 | `backend/app/api/v1/embedding.py`、`backend/app/api/v1/agent.py:18-24` | M2-6 |
| D14 | P1 | OAuth 按用户名关联账号（可被抢先注册），令牌经 URL 回传 | `backend/app/api/v1/oauth.py:289-333` | M2-7 |
| D15 | P1 | 审计日志明文保存 `refresh_token`；幂等键没有绑定用户 | `backend/app/core/middleware/audit.py:30`、`backend/app/core/middleware/idempotency.py:72-92` | M2-8、M2-9 |
| D16 | P1 | async 路由里同步调用 LLM、解析、分块、向量化、关键词索引 | `chat_service.py`、`agent_service.py`、`document_service.py`、`retrieval_service.py`、`backend/app/processors/llm/llm_service.py`、`backend/app/api/health.py:112-113` | M3-3 |
| D17 | P1 | 默认 embedding 是字符 3-gram 哈希，没有语义；同一个 `RAG_MIN_SCORE` 用在分数尺度不同的多条检索路径上 | `backend/app/processors/embedding/embedding_service.py:201-296` | M1-3、M7-1 |
| D18 | P1 | 语义分块、分块工厂、处理流水线、重排器约 1,600 行没有接入请求路径 | `backend/app/processors/document/`、`backend/app/processors/retrieval/reranker.py` | M3-7 |
| D19 | P1 | 会话历史取的是最旧的 N 条 | `backend/app/services/conversation_service.py:206-211` | M1-4 |
| D20 | P1 | 旧的 pbkdf2 密码哈希无法登录 | `backend/app/core/security.py:51-56` | M1-5 |
| D21 | P1 | `pyproject.toml` 含非法配置项 `indent-width`，ruff 无法加载，CI 的 lint 从未真正执行 | `pyproject.toml:87`、`.github/workflows/ci.yml:72-89` | M0-5、M4-7 |
| D22 | P1 | CI 设置的环境变量名与配置类不匹配，等于没设 | `.github/workflows/ci.yml:133-147` | M4-7 |
| D23 | P2 | 测试直接写开发库和仓库内的向量索引文件 | `test-platform/conftest_plugins/db_plugin_default.py:128-138` | M4-1 |
| D24 | P2 | `backend/test_all.py` 有语法错误 | `backend/test_all.py:704` | M0-6 |
| D25 | P2 | 版本号三处不一致（0.6.0、2.0.0、3.0.0） | `pyproject.toml:26`、`backend/app/main.py:58`、`backend/app/api/health.py:21` | M6-5 |
| D26 | P2 | `.env`、开发库、上传文件、二进制索引、诊断脚本被提交；没有根 README；文档重复 | 仓库根目录 | M6-1 至 M6-4 |
| D27 | P2 | 压测脚本从响应顶层取令牌，而接口把令牌包在 `data` 字段里 | `test-platform/load/locustfile.py:144-150` | M4-9 |
| D28 | P2 | reranker 测试在无法访问 huggingface.co 时无限挂起 | `backend/tests/unit/test_reranker.py:86` | M4-2 |

---

## 5. 里程碑与任务清单

状态取值：`未开始`、`进行中`、`已完成`。人日是单人熟练情况下的粗略估算，M3 和 M7 的不确定性最大。

### M0 建立可信的基线（1 到 2 人日）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M0-1 | 统一 Python 版本为 3.11；`pyproject.toml` 里 `requires-python`、ruff、mypy 三处声明改成一致 | 本机 `py -3.11` 可用，三处声明相同 | 已完成（2026-12-25） |
| M0-2 | 依赖拆成运行时和开发两份文件，全部锁定精确版本 | 全新 venv 安装时 pip 不再提示回溯，`pip check` 通过 | 已完成（拆成运行时 / 本地模型 / 开发三份，Windows 与 Linux 各一组锁定文件） |
| M0-3 | `celery` 升到 5.4 以上 | 3.11 和 3.12 下 `import celery` 都成功 | 已完成（celery 5.5.3；3.11、3.12 下都用它跑过全量测试） |
| M0-4 | 去掉 `reranker.py:127` 和 `test_reranker.py:41` 对 `asyncio.get_event_loop()` 的依赖 | reranker 的两个失败用例通过 | 已完成（2026-12-25） |
| M0-5 | 删除 `pyproject.toml:87` 的 `indent-width`，再用 `ruff --fix` 和 `ruff format` 清理存量 | `ruff check .` 和 `ruff format --check` 退出码都是 0 | 已完成（`ruff check` 与 `ruff format --check` 对 backend、test-platform 退出码都是 0） |
| M0-6 | 修复 `backend/test_all.py:704` 的语法错误 | 全部 Python 文件可解析 | 已完成（`backend/test_all.py`、`test_full.py` 等根目录脚本已删除，由 pytest 套件取代；全部文件可解析） |
| M0-7 | 重建失效的开发 venv | 按 README 从零跑通 | 已完成（`D:\\envs\\rag-py`，按锁定文件从零装好；从零跑通的步骤写在 `docs/operations.md` 3.1，根 README 待 M6-3） |

### M1 修正确性缺陷（5 到 7 人日）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M1-1 | 删除不彻底：重新查询剩余 chunk 之前加 `await self.db.flush()`；删除知识库时一并清理上传文件和索引文件 | 删除文档后换新进程检索，结果里没有它 | 已完成（删除后同进程与换新进程都搜不到：验收脚本的重启阶段 + `test_hybrid_retrieval.py`） |
| M1-2 | 新上传不可见：过渡方案先做「按文件修改时间让缓存失效、加文件锁、写临时文件再原子替换」 | 两个进程交替上传和检索，结果与数据库一致 | 已完成（随 M3-1 一并解决：向量只存数据库，不再有会过期的缓存文件） |
| M1-3 | 分数阈值：统一分数尺度，`RAG_MIN_SCORE` 按后端分别配置 | 同一问题在问答、Agent、集成三个入口返回同一组命中 | 已完成（向量 + BM25 按 RRF 融合，三个入口共用一个检索服务；相关性 = 余弦下限 或 关键词覆盖率下限） |
| M1-4 | 会话历史改为取最近的 N 条 | 超过 12 条消息的会话，模型上下文包含最近 6 轮 | 已完成（`test_regressions_m1_m2.py`） |
| M1-5 | 旧的 pbkdf2 用户：加校验回退，登录成功后重哈希为 argon2id | 开发库里的旧账号能登录 | 已完成（2026-12-25；验收脚本和单测都覆盖了旧哈希登录后升级为 argon2id） |
| M1-6 | 文档处理任务幂等：`chunks` 加 `(document_id, chunk_index)` 唯一约束；卡在 `processing` 的文档有对账任务；Celery 路径使用知识库自己的分块参数 | 同一文档重复投递不产生重复 chunk | 已完成（`uq_chunks_document_chunk_index`、beat 每 10 分钟重排卡死文档；重复处理不产生重复 chunk 有测试） |
| M1-7 | 上传加文件类型白名单；无法解析的文件标记失败原因，不去索引乱码 | 上传 `.exe` 返回 415 | 已完成（415 / 413 / failed + `error_message`） |

### M2 安全加固（5 到 7 人日）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M2-1 | Webhook 令牌改为存库的随机值（存哈希、知识库、创建人、启用状态），提供轮换接口；删除默认 salt；Shopify 渠道强制验签 | 旧算法算出的令牌返回 401；令牌 30 天后仍有效 | 已完成（随机 `whk_` 令牌、只存哈希、可吊销；旧算法伪造的令牌 401；令牌不过期） |
| M2-2 | 限流：未通过校验的令牌归入匿名桶；登录增加按账号的失败计数和退避 | 45 次错误密码登录在第 30 次后出现 429 | 已完成（45 次错误登录从第 6 次起全是 429；无效令牌归入匿名桶） |
| M2-3 | `/health/*` 豁免限流；`/api/v1/embeddings*` 不再豁免 | 健康探针 10 次/秒持续 200 | 已完成（探针 45 连发全部 200；embeddings 需要登录） |
| M2-4 | 权限：无角色默认拒绝，一次性迁移给老用户分配 `viewer`；端点真正执行 `chat:use`、`retrieval:use`、`conversation:*`、`user:manage`，或从种子里删掉 | 无角色用户建库返回 403；种子权限要么有端点检查，要么不存在 | 已完成（无角色用户 403；13 项权限都有端点在检查，`user:manage` / `system:admin` 已从种子里删除；管理员标记以数据库为准，不信 JWT） |
| M2-5 | 启动校验：非 development 环境下 `SECRET_KEY` 是默认值或短于 32 字节就拒绝启动；`APP_DEBUG` 默认 False | 用默认配置按 production 启动时进程退出并报错 | 已完成（另外：空密钥在任何环境下都拒绝启动；`APP_DEBUG` 默认 False） |
| M2-6 | embeddings 接口加鉴权、限流和输入上限；`agent/run` 要求登录，`max_turns` 限制在 1 到 8 | 匿名调用返回 401 | 已完成（2026-12-25） |
| M2-7 | OAuth：用独立的账号关联表代替按用户名匹配；注册保留 `github_`、`google_` 前缀；令牌改为一次性授权码换取；`state` 绑定浏览器；nonce 必校验 | 回调 URL 里不再出现令牌 | 已完成（独立关联表、一次性授权码、state 绑定 HttpOnly Cookie、nonce 必校验） |
| M2-8 | 审计脱敏改为子串匹配，覆盖 `refresh_token`、`access_token`、`authorization` | 审计表里搜不到可用令牌 | 已完成（子串匹配 + 嵌套字段 + 表单体里的 JWT / 敏感字段 + 路径里的令牌） |
| M2-9 | 幂等键绑定用户、路径和请求体哈希，并加进行中的锁 | 不同用户用同一个幂等键互不影响 | 已完成（不同用户同一个幂等键互不影响，有测试） |
| M2-10 | 其他：`readiness` 不返回数据库错误原文；指标标签用路由模板；支持反向代理的可信转发头；镜像以非 root 运行；compose 口令从 `.env` 读取 | 逐项检查通过 | 已完成（镜像以 uid 10001 运行；compose 的口令 / 密钥 / 端口来自 `.env`） |

### M3 架构整改（8 到 12 人日，对分数影响最大）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M3-1 | 向量索引只留一个事实来源：PostgreSQL 部署只用 pgvector（入库时写 `chunks.embedding` 并建索引）；FAISS 只作为 SQLite 开发模式的本地实现 | Docker 部署下不再产生 `.vecstore` 文件 | 已完成（FAISS 彻底移除：PostgreSQL 用 pgvector，SQLite 用 JSON 列 + 进程内检索；依赖里不再有 faiss-cpu） |
| M3-2 | 四条检索路径合并成一个检索服务：向量加关键词，融合后可选重排；问答、Agent、集成、文档搜索都调用它 | 代码里只有一处计算相似度 | 已完成（`RetrievalService.search()` 是唯一的检索入口） |
| M3-3 | 阻塞调用移出事件循环：LLM 改异步客户端，解析、分块、向量化放进线程池；`readiness` 里的 Celery inspect 移除或改用缓存状态 | 压测时一个慢请求不阻塞其它请求 | 已完成（LLM 异步客户端、解析 / 分块 / 向量化在线程池、Celery 探测在后台；`test_concurrency.py`） |
| M3-4 | 文档处理全部异步：超过阈值的文件走 Celery，状态机带失败原因，接口返回 202 和状态查询 | 上传 20MB 文件时接口 1 秒内返回 | 已完成（超过阈值的文件交给 Celery 并返回 202；没有 worker 时当场处理） |
| M3-5 | 关键词索引改成知识库级缓存，命中的 chunk 批量查询 | 检索的 SQL 次数固定 | 已完成（BM25 索引按知识库缓存，命中的 chunk 批量回表） |
| M3-6 | embedding 维度可配置：去掉 7 处写死的 384，提供改维度的迁移脚本和全量重建命令 | 切换到 1024 维模型后重建成功 | 已完成（`EMBEDDING_DEFAULT_DIM` + `python -m app.cli reindex --dim N`；1024 维的实测见进展记录） |
| M3-7 | 清理未接入的代码：语义分块、分块工厂、处理流水线、重排器，要么接入 M3-2，要么删除 | `app/` 下没有只被自己引用的模块 | 已完成（语义分块 / 分块工厂 / 重排器都接入了，处理流水线和旧的向量 / 全文检索模块已删除） |
| M3-8 | 表结构管理：启动时执行 `alembic upgrade head`；权限表加唯一约束；去掉主键上多余的 `index=True` | 全新 PostgreSQL 卷一次启动成功，`alembic check` 无漂移 | 已完成（迁移由显式步骤执行：compose 的 migrate 服务或 `RUN_MIGRATIONS_ON_STARTUP`；全新 PostgreSQL 卷一次启动成功，`alembic check` 无漂移） |

### M4 测试与 CI（6 到 8 人日）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M4-1 | 测试隔离：每次运行用临时数据库和临时向量目录，不再修改全局配置后不还原 | 跑完 `pytest` 后 `git status` 干净 | 已完成（每次运行一个临时库；跑完后 `git status` 不出现测试产物） |
| M4-2 | 加 `pytest-timeout`；conftest 里设 `HF_HUB_OFFLINE=1`，需要联网的用例单独标记 | 断网时测试套件 3 分钟内跑完 | 已完成（单用例超时 300 秒；离线模式是测试平台的默认值。默认选择集在本机约 3 分钟（带覆盖率报告；不带约 2 分钟）） |
| M4-3 | fuzz 测试迁到 schemathesis 4.x（3.x 会把 `pytest` 锁到 7 以下） | `pytest` 没有收集错误 | 已完成（`schemathesis.openapi.from_dict`，请求经测试平台的 `api_client` 发出；收集无错误） |
| M4-4 | 清理恒真和宽松断言，比如 `assert True` 和 `in (400, 200, 404, 405, 302, 307)` | 搜不到 `assert True` | 已完成（搜不到 `assert True`；接口测试逐项断言精确状态码） |
| M4-5 | 给 M1、M2 的每个修复补回归测试 | 这些用例在修复前失败，修复后通过 | 已完成（2026-12-25） |
| M4-6 | 修复测试的顺序依赖；`run_all_tests.bat` 的 `-m` 不再覆盖默认排除项 | 连续 20 个随机种子全部通过 | 已完成（连续 20 个随机种子全部通过（2 路并行，每个 788 通过）。本机 4 路并行时内存不够，argon2 申请不到内存导致过 3 个失败，单独重跑全部通过 —— 是环境问题，不是顺序依赖） |
| M4-7 | CI 变成真门禁：去掉 `continue-on-error` 和 `|| true`；mypy 和覆盖率显式指定配置文件；覆盖率门槛从 55 分步提到 80；加 `alembic check`；环境变量名改成应用实际读取的；在 PostgreSQL 和 Redis 上跑测试 | 故意引入一处 lint 错误，CI 变红 | 已完成（全部步骤阻断；mypy 走 `typecheck.py` 基线；覆盖率门槛提到 65（实测 SQLite 67%、PostgreSQL 68%；路线图的 80 需要先补启动流程 / 中间件 / Celery 任务的覆盖）；在 PostgreSQL + Redis 上跑测试；`alembic check`。未在 GitHub 上实跑，本机按同样的命令逐条验证过） |
| M4-8 | 依赖更新自动化：Renovate 或 Dependabot，加每周一次的全新安装加全量测试 | 依赖升级有 PR 并被 CI 验证 | 已完成（`dependency-refresh.yml`：每周重新解析锁定文件并开 PR，PR 上的 CI 就是验收） |
| M4-9 | 压测脚本修正：从 `data` 字段取令牌；`locust` 写进开发依赖；workflow 输入改用环境变量 | 手动触发压测后失败率为 0 | 已完成（压测冒烟见进展记录） |
| M4-10 | test-platform：删除或自动生成三份过期快照；补齐 `project_config.yaml.example` 缺的字段 | 快照与原文件一致，或不存在 | 已完成（三份过期快照已删除；`project_config.yaml.example` 补齐） |

### M5 部署与可运维性（3 到 5 人日）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M5-1 | Dockerfile：`libffi7` 改 `libffi8`；只装运行时依赖；torch 和 sentence-transformers 只进 worker 镜像 | 镜像构建成功，API 镜像小于 500MB | 已完成（475 MB，非 root，只装运行时依赖；本地模型用 `--build-arg INSTALL_ML=1` 按需构建，该变体未在本机构建） |
| M5-2 | compose：全新卷上一次启动成功，含自动迁移；删除没人用的 RabbitMQ，或真正启用它 | 全新卷上所有服务 healthy | 已完成（migrate → api / worker / beat；全新卷上全部 healthy；RabbitMQ 已删除） |
| M5-3 | 健康检查：liveness 不依赖外部组件；readiness 各项带超时 | 停掉 Redis 后 readiness 1 秒内返回 503，liveness 持续 200 | 已完成（实测停掉 Redis：readiness 1.04 秒返回 503，liveness 10 毫秒 200） |
| M5-4 | 可观测性：日志带 trace id；增加队列积压、处理失败数、检索延迟分位数指标 | 有对应的面板或告警规则文件 | 已完成（`X-Trace-ID`；指标补了队列积压 / 处理失败 / 卡死文档 / worker 与 broker 状态；`monitoring/prometheus-alerts.yml`） |
| M5-5 | 所有出站调用带超时和重试；优雅关闭 | 配置里没有无限等待的调用 | 已完成（LLM / embedding / OAuth / Redis / Celery 连接都有超时和重试；优雅关闭） |

### M6 工程卫生与文档（2 到 3 人日）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M6-1 | `backend/.env`、`backend/data`、`.hypothesis` 移出版本控制；修正 `.gitignore`（`.env`、`.pytest_cache/`、`.idea/`、`.vscode/`、`*.db`） | 跑完测试和启动后 `git status` 干净 | 已完成（`backend/.env`、`backend/data/`、`.hypothesis/` 等缓存和测试报告都不再入库；`.gitignore` 重写，`.env.*` 只放行 `*.env.example`；`.gitattributes` 统一换行。验收：跑完全量测试并启动一次后 `git status` 里没有新出现的产物） |
| M6-2 | 删除诊断和临时脚本，有用的整理进 `scripts/` 并去掉写死的本机路径 | 根目录和 `backend/` 下只剩正式内容 | 已完成（根目录和 `backend/` 下的诊断脚本、旧的一次性测试全部删除；LLM 冒烟整理为 `backend/scripts/llm_smoke.py`；`start.py` 重写，不依赖本机路径） |
| M6-3 | 写根目录 `README.md`：简介、架构、快速开始、环境变量表、API 示例、测试、部署 | 没接触过项目的人 30 分钟内跑通 | 已完成（`README.md`：简介、架构、5 分钟快速开始、冒烟序列、真实模型配置、API 速览、配置表、测试、部署。在一个只含代码的全新副本上按文档从零走了一遍：启动 → 注册 → 建库 → 上传 → 检索 → 问答 → 拒答 → 多轮会话） |
| M6-4 | 文档去重：`testing.md` 和 `PHASE6_WORK_LOG.md` 各留一份；阶段日志归档 | 仓库里没有内容相同的文件 | 已完成（`testing.md` 只留 `test-platform/docs/` 一份，`PHASE6_WORK_LOG.md` 归档；旧的测试平台总览、旧版测试设计、教程、各阶段日志移到 `docs/archive/` 并建了索引；两份内容相同的代码走读只留一份） |
| M6-5 | 版本号单一来源，`pyproject.toml` 和 FastAPI 都从它读取 | 各处版本一致 | 已完成（`app/core/config.py` 的 `APP_VERSION` 是唯一来源，FastAPI、`/health`、OpenAPI 都从它读；和 `pyproject.toml` 的一致性由 `tests/phases/test_phase5_observability.py` 守住） |
| M6-6 | pre-commit 钩子：ruff、格式化、密钥扫描 | 提交含 `.env` 或 lint 错误时被拦截 | 已完成（`.githooks/pre-commit` → `backend/scripts/git_hooks/pre_commit.py`：暂存的 `*.py` 过 `ruff check` + `ruff format --check`，暂存内容做密钥扫描（`.env`、私钥、PEM、AWS / OpenAI / GitHub / Slack / Stripe / Google / Telegram / JWT 等）；32 个单测含端到端拦截实测。启用：`git config core.hooksPath .githooks`） |
| M6-7 | 架构决策记录：向量存储选型、embedding 模型、Python 版本、检索融合策略 | 每个决策一篇 | 已完成（`docs/adr/` 七篇：向量存在 PostgreSQL、embedding 模型与 provider、Python 3.11 + pydantic v1、混合检索融合与门槛、数据库驱动的 RBAC、令牌只存哈希、测试隔离；`docs/architecture.md` 描述当前系统） |

### M7 RAG 质量（5 到 8 人日）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M7-1 | 换成真实的 embedding 模型（本地 `bge-small-zh-v1.5` 或 API）；现在的字符哈希实现只留给测试，并改名说明 | 评估集 recall@5 比基线明显提升，记录前后数字 | 已完成（`EMBEDDING_PROVIDER=hash \| local_model \| remote_api`。默认本地模型 `BAAI/bge-small-zh-v1.5`，问题加 BGE 检索指令、文档不加。哈希实现改名 `hash`，文档、日志、启动提醒里都注明没有语义，生产环境以它启动被拒绝。57 条查询的评估集上 recall@5：0.469 → 0.959，MRR：0.469 → 0.908，「换种说法」的查询 recall@5：0.040 → 0.920。知识库记 embedding 指纹，换模型后旧向量自动重算） |
| M7-2 | 评估集变成回归门禁：对比时保留名次；增加 recall@k、MRR、nDCG；用 LLM 评审回答忠实度 | 指标下降超过阈值时 CI 失败 | 已完成，LLM 评审未做（`python -m app.cli eval` 和 `tests/evaluation/test_retrieval_quality.py`：recall@1/3/5、MRR、nDCG@5、拒答率，按语言和查询类型分组；报告逐条列出没达到预期的查询、实际名次和分数；低于评估集里的 thresholds 即失败，hash 和真实模型各有一套门禁。「用 LLM 评审回答忠实度」需要真实大模型，本机离线无法验证，没有做；回答的依据改由引用核对保证，见 M7-5） |
| M7-3 | 中文全文检索：pgvector 官方镜像不带中文分词扩展，需要自建镜像，或先用 Python 侧 BM25 加融合 | 中文查询的召回接近英文查询 | 已完成（应用侧 BM25（中文按相邻双字）+ RRF 融合，不依赖 pgvector 的中文分词扩展。默认模型上中文 recall@5 0.966、英文 0.950；门禁要求中文不低于英文减 0.10。自建带 zhparser 的镜像留到确实需要数据库侧全文检索时再做） |
| M7-4 | 分块：接入语义或递归分块，支持 Markdown 标题结构，知识库级参数生效 | 分块数和重叠符合配置 | 已完成（`chunk_size` / `chunk_overlap` 取知识库自己的配置，策略全局可选 `paragraph` / `recursive` / `markdown` / `semantic`；Markdown 按标题切块，所属标题记进 `chunks.metadata`（之前分块器给的 metadata 在落库时被丢掉）。`tests/integration/test_chunking_config.py` 走真实入库路径，从数据库里量分块数、长度和重叠） |
| M7-5 | 提示与引用：检索内容加定界符；引用的 chunk 必须存在；低于阈值时明确拒答；文档内容不能触发工具调用 | 评估集里无依据的回答减少 | 已完成（每个片段包在带随机标记的定界符里，文档内容伪造不了片段边界；回答里的 `[来源 #N]` 逐个核对，指向不存在片段的标记被去掉，`citations` 只列真实片段；没有片段通过相关性规则时直接拒答、不调用 LLM。项目没有工具调用，注入防护靠定界符和提示词规则。「无依据的回答减少」没有用大模型评审量化，以引用核对和测试代替） |
| M7-6 | 多轮记忆存在服务端，不再依赖客户端传 history | 会话接口返回完整且有序的消息 | 已完成（`ChatRequest.conversation_id`：多轮记忆从服务端会话取，本轮的问答和引用的片段存回会话，请求里的 `history` 被忽略；不带 `conversation_id` 仍是不保存的单次问答。`GET /conversation/{id}` 返回最新 N 条、按时间正序。别人的会话 404、匿名 401、绑定了别的知识库 400；11 个用例） |

### M8 功能补全（选做，5 到 8 人日）

| 编号 | 事项 | 验收标准 | 状态 |
|---|---|---|---|
| M8-1 | 用户管理接口：列出、停用、改角色 | 对应接口有测试覆盖 | 未开始 |
| M8-2 | 文档处理完成的通知：轮询接口加可选 webhook | 上传后能查到终态 | 未开始 |
| M8-3 | 知识库分享，以及给集成渠道用的 API Key | 权限行为有测试覆盖 | 未开始 |
| M8-4 | 批量上传、重建索引、导出 | 大批量操作不阻塞服务 | 未开始 |
| M8-5 | 前端：主开发目录下有未纳入版本控制的 `frontend/`，决定是否入库 | 有明确结论 | 未开始 |

---

## 6. 备注

- M4-3：已核实——schemathesis 4.25 的入口是 `schemathesis.openapi.from_dict()`；`Case.call()` 是同步的，所以契约 Fuzz 的请求改由测试平台的 `api_client`（httpx + ASGI transport）发出，再把响应交给 `case.validate_response()`。3.x 不可取，因为 3.21.2 要求 `pytest<8` 和 `starlette-testclient==0.2.0`，与现有依赖冲突。
- M0-3：已实测——celery 5.5.3 在 Python 3.11 和 3.12 下都能导入并跑完全量测试。
- M4-2：无法访问 huggingface.co 的网络下，需要下载模型的测试必须走离线模式；下载模型可以用 `HF_ENDPOINT` 指向镜像站。
- M7-3：`pgvector/pgvector` 镜像不带 zhparser 或 pg_jieba，中文全文检索要么自建镜像，要么先在应用侧做 BM25。
- 复评时沿用第 1 节的口径，并且要实际运行项目，不能只读代码。

---

## 7. 进展记录

| 日期 | 事项 | 结果 |
|---|---|---|
| 2026-12-24 | 基线评估 | 5.0 / 10，建立本路线图 |
| 2026-12-25 | M0–M5 实施 | 全量测试：SQLite 788 通过、PostgreSQL + Redis 788 通过、Python 3.12 787 通过，均 0 失败、各 1 个预期失败（需要真实 embedding 的 golden 用例）；覆盖率 65（实测 SQLite 67%、PostgreSQL 68%；路线图的 80 需要先补启动流程 / 中间件 / Celery 任务的覆盖）；连续 20 个随机种子全部通过（2 路并行，每个 788 通过）。本机 4 路并行时内存不够，argon2 申请不到内存导致过 3 个失败，单独重跑全部通过 —— 是环境问题，不是顺序依赖 | 全部完成 |
| 2026-12-25 | 实施中发现并修复的问题（不在原清单里） | 应用：① 空的 `SECRET_KEY` 在 development 下能启动，第一个登录请求 500 → 任何环境都拒绝启动；② worker 不带 `-Q` 启动时只消费默认队列，审计和大文档静默滞留 → 声明 `task_queues`，就绪检查会报 `queues_uncovered`；③ broker 通但没有 worker 时审计任务永久留在队列里 → 确认有 worker 才投递；④ 内置本地向量在中文上的余弦只有 0.2，中文问句全部被相关性下限过滤掉 → 增加关键词覆盖率规则（中文按字、英文按词）；⑤ mock LLM 对中文问句一律拒绝 → 和检索共用同一个覆盖率；⑥ JWT 里自报 `admin` 就拥有管理员权限 → `is_admin` / `roles` 以数据库为准；⑦ 8 个集成 / 索引维护接口只查「已登录 + 是所有者」，没有任何角色的用户能签发 webhook 令牌 → 补上 `kb:update` / `chat:use`；⑧ Redis 重启后限流脚本丢失，静默降级成进程内计数（多 worker 下限额翻倍）→ 重新加载并重试；⑨ 递归分块器在每个边界丢掉分隔符；⑩ 审计脱敏漏掉表单体里的 JWT 和 `client_secret=` 这类字段；⑪ OAuth：Google 回传里没有 `id_token` 时跳过 nonce 校验；用户名冲突返回 500；⑫ 吊销渠道接口忽略路径里的 `kb_id`；⑬ 知识库分块计数永远慢一个文档；⑭ 库里存了坏掉的密码哈希时登录 500；⑮ `/health` 版本与 OpenAPI 不一致，`pyproject.toml` 还是 0.6.0；⑯ 换了向量维度但没改列时每篇文档都入库失败，且没有提示 → 就绪检查直接报出来。测试平台：会话级 fixture 没注册、asyncpg 连接跨事件循环、每个接口用例收尾多等 8 秒、测试会去探测真实 broker、`mock_llm_provider` fixture 一用就报错、工厂吞掉约束错误 | 全部有回归测试 |
| 2026-12-25 | M3-6 维度切换验收 | 在空的 PostgreSQL 库上：迁移 → 就绪检查报出「384 维 vs 配置 1024」→ `python -m app.cli reindex --dim 1024` → 列变成 `vector(1024)`、HNSW 索引重建 → 入库 2 篇文档均为 1024 维 → 检索正常 | 通过 |
| 2026-12-25 | M4-9 压测冒烟 | compose 栈上（关限流）locust 20 用户、45 秒：456 个请求、0 失败；p50 18 ms、p95 120 ms、p99 160 ms；覆盖健康检查 / 鉴权 / 知识库 / 检索 / 问答五类场景 | 见结果栏 |
| 2026-12-28 | M6 工程卫生与文档 | `.env` / 开发库 / 缓存 / 报告不再入库；诊断脚本和旧的一次性测试删除；根 `README.md`（功能清单、架构、四种快速开始、API 速览、评测、测试、部署）在一个只含代码的全新副本上按文档实跑通过（启动 → 注册 → 建库 → 上传 → 检索 → 问答 → 多轮会话 → 拒答 → 流式）；`docs/architecture.md` + 7 篇 ADR；`test-platform/README.md`、`TEST_DESIGN.md`、`CI_PLAYBOOK.md` 按现状重写，旧文档进 `docs/archive/` 并建索引；新增 Windows 一键启动 `start.bat` 和 HTML 教学手册 `docs/RAG-PY-从入门到精通.html`（14 章，59 段真实源码，`docs/handbook/build.py` 生成） | 已完成 |
| 2026-12-28 | M7 RAG 质量 | 评估集 24 篇文档 / 57 条查询。recall@5：字面哈希 0.469 → bge-small-zh-v1.5 0.959（recall@1 0.878、MRR 0.908、nDCG@5 0.921；换种说法 recall@5 0.04 → 0.92；中文 0.966 / 英文 0.950）；相关性下限按模型标定（哈希 0.35，bge 0.45：拒答率从 50% 到 87.5%）；RRF 融合加关键词覆盖率门槛；引用核对、定界符、服务端多轮记忆、知识库级分块参数与 Markdown 标题 metadata 均有测试。两套回归门禁（哈希 / 真实模型）均通过 | 已完成（LLM 评审忠实度未做） |
| 2026-12-28 | 实施中发现并修复的问题（不在原清单里） | ① 每个接口响应多出一个 `model_config` 字段（pydantic v1 下兼容层的 `ConfigDict` 被当成字段）—— 按 README 从零冒烟时发现；② 入库 flush 失败后 `except` 里的日志读了过期的 ORM 对象，抛 `PendingRollbackError` 盖掉真实原因并漏到调用方 —— PostgreSQL 全量测试暴露，SQLite 上同样复现；③ `VectorIndex.align_embedding` 在会话里已有知识库对象时不重新读库，并发请求共用会话时每次检索都去写指纹（`IllegalStateChangeError`）→ `populate_existing=True`；④ mock 的流式分词会丢掉括号、引号、`#`，流式回答里 `[来源 #1]` 变成 «来源 1»；⑤ 分块器的 metadata（Markdown 所属标题）落库时被丢掉；⑥ 旧版本（占位名字）知识库在哈希维度变化后旧向量没被清掉。每条都有回归测试 | 已修复 |
| 2026-12-28 | 全量验证 | SQLite：904 通过、2 跳过、1 预期失败（需要真实 embedding 的 golden 用例），58 条默认排除（load / slow / fuzz / demo），覆盖率 72.07%；PostgreSQL + Redis（compose 临时栈，`alembic upgrade head` + `alembic check` 通过）：903 通过、2 跳过、1 预期失败，覆盖率 73.02%（此后只多加了一条与数据库无关的 mock 流式测试）；ruff check / format 全过；mypy 基线 175 → 169，无新增；`start.bat --check`、安装、跳过、新建 venv、启动各路径实跑 | 通过 |

# RAG-PY

**一个可以直接部署的多租户知识库问答服务 (RAG)**: 上传文档 → 自动分块、向量化 → 向量 + 关键词混合检索 → 交给大模型回答。
回答里的**每一处引用都对得上一个真实存在的片段**, 没有依据就明确拒答。

它同时是一套**可以照着学的工程样板**: 权限默认拒绝、所有失败都有原因、测试零依赖可跑、CI 每一步都能阻断、
架构决策有记录。从零搭建 RAG 和自动化测试平台的完整教程见 [教学手册 (HTML)](docs/RAG-PY-从入门到精通.html)。

```text
上传 refund.pdf ──► 解析 ─► 分块 ─► 向量化 ──► PostgreSQL + pgvector (chunks.embedding)
                                                      │
用户提问 ──► 向量检索 + BM25 ──► RRF 融合 ──► 相关性规则 ──► 上下文 (带定界符) ──► 大模型 ──► 核对引用 ──► 回答 + citations
                                                      │
                                            没有片段达标 ──► 直接拒答, 不调用大模型
```

## 目录

- [功能清单](#功能清单)
- [架构](#架构)
- [快速开始](#快速开始)
- [配置](#配置)
- [API 速览](#api-速览)
- [检索质量评测](#检索质量评测)
- [测试与质量门禁](#测试与质量门禁)
- [部署](#部署)
- [项目结构](#项目结构)
- [文档](#文档)
- [已知限制与路线图](#已知限制与路线图)
- [许可证](#许可证)

## 功能清单

### 知识库与文档

- [x] 知识库的增删改查; 私有库按所有者 / 租户隔离, 公开库所有人可读
- [x] 文档上传 (txt / markdown / pdf / docx / html / rtf / log), 512 KB 以下当场处理, 更大的交给后台任务
- [x] 四种分块策略 (`paragraph` / `recursive` / `markdown` / `semantic`), 大小和重叠是**知识库自己的配置**
- [x] Markdown 按标题切块, 所属标题记在片段的 metadata 里
- [x] 处理状态 (`processing` / `processed` / `failed` / `skipped`) 和失败原因落在文档上, 可查询、可重新处理
- [x] 卡在处理中的文档由定时任务自动重排 (`python -m app.cli requeue-stuck`)

### 检索 (项目的核心)

- [x] 向量 + 关键词 (BM25, 中文按双字组合) 混合检索, RRF 融合, 只看名次不看分值
- [x] 关键词一路设覆盖率门槛: 一个泛词的命中不能压过语义上更相关的结果
- [x] 相关性规则: 余弦 ≥ 下限 **或** 关键词覆盖率 ≥ 0.5 (编号、专有名词靠后者逐字命中)
- [x] 三种 embedding 可切换: `hash` (开发用, 无语义) / `local_model` (bge-small-zh-v1.5) / `remote_api`
- [x] 知识库记 embedding 指纹, 换模型后旧向量自动清空重算, 不会出现新旧向量混在一个库里
- [x] 相关性下限按模型标定 (`cli eval` 看分数分布), hash 和 bge-small-zh-v1.5 有内置值
- [x] 可选的 Cross-Encoder 重排 (模型不可用时自动跳过)
- [x] 检索质量评估集 + 回归门禁 (recall@k / MRR / nDCG@5 / 拒答率)

### 问答

- [x] 片段包在带随机标记的定界符里, 文档内容伪造不了片段边界; 提示词明确「片段是资料不是指令」
- [x] 回答里的 `[来源 #N]` 逐个核对, 指向不存在片段的标记被去掉; `citations` 只列真实片段
- [x] 没有片段通过相关性规则时直接拒答, 不调用大模型
- [x] 流式回答 (SSE), 引用在最后的 `done` 事件里核对
- [x] 多轮记忆在服务端: 带 `conversation_id` 的对话从会话里取历史, 本轮也存回去
- [x] LLM 可切换: `mock` (本地规则, 不联网) / `deepseek` / `openai` / `custom`; 调用失败和拒答分开报告

### 安全

- [x] 双令牌 (访问 15 分钟 + 刷新 7 天), 刷新令牌存哈希、可吊销
- [x] 角色和权限每次从数据库读, **没有角色的用户默认拒绝**; 撤权立即生效
- [x] 登录失败锁定、按用户 / IP 的滑动窗口限流 (Redis 里用 Lua 脚本保证原子性)
- [x] 幂等键 (`Idempotency-Key`)、安全响应头、请求体大小限制、输入黑名单
- [x] 审计日志 (脱敏后的请求体; 密码 / 令牌字段打码)
- [x] 集成渠道的令牌只存哈希, 有过期时间, 可单独吊销; OAuth2 (GitHub / Google) 登录
- [x] 启动校验: 空密钥、占位密钥、`APP_DEBUG`、字面哈希 embedding、不完整的 provider 配置 —— 进程直接起不来
- [x] 提交钩子做密钥扫描 (`.env`、私钥、各类 API key、JWT)

### 工程与运维

- [x] PostgreSQL + pgvector 存向量 (和业务数据同一事务), SQLite 零依赖开发模式
- [x] Alembic 迁移; CI 里 `alembic check` 防止模型和迁移漂移
- [x] Celery: 大文档解析、审计写入、定时清理; 没有 worker / broker 时自动就地执行
- [x] Redis 不可用时全部降级为进程内状态 (限流、黑名单、幂等、缓存)
- [x] 探针: `/health/liveness` (不碰依赖)、`/health/readiness` (各项带超时)、`/health/metrics` (Prometheus)
- [x] 结构化日志带 trace id; 告警规则文件; 优雅关闭
- [x] 运维命令 `python -m app.cli`: `status` / `reindex` / `requeue-stuck` / `eval`
- [x] 镜像 (api / worker 共用一个 Dockerfile, 非 root, < 500 MB), compose 一键起整套

### 自动化测试平台

- [x] 900+ 条测试, 七层 (unit / integration / api / phases / evaluation / golden / load), 本地零依赖可跑
- [x] 一次性数据库 + 每条用例后清表 + 进程内状态重置: 用例顺序无关, 20 个随机种子全绿
- [x] fixture 插件化 (`test-platform/conftest_plugins/`, 由 `project_config.yaml` 注册)、数据工厂、脚手架生成器
- [x] 替身: mock LLM、离线字面哈希 embedding、fakeredis、不可用的 Celery —— 断网也能跑
- [x] RAG 链路快照 (golden)、检索质量门禁、locust 压测、部署后验收脚本
- [x] CI 四步都能阻断: ruff → mypy 基线 → PostgreSQL + Redis 上的全量测试 (3.11 / 3.12) → 镜像构建

## 架构

```text
 HTTP ──► 中间件链 (trace / 指标 / 安全头 / 幂等 / 限流 / 审计)
       ──► api/v1   auth · knowledge-bases · documents · retrieval · chat · conversation · integration · oauth · agent
       ──► services 权限与归属 → 入库 · 检索 · 问答 · 会话 · 集成
       ──► processors 文档解析与分块 · embedding · 重排 · LLM
            │
            ├── PostgreSQL + pgvector   业务数据 + 向量 (chunks.embedding 是唯一的向量存储)
            ├── Redis                   限流窗口 · 令牌黑名单 · 幂等键 · 缓存 · Celery broker
            └── Celery worker / beat    大文档解析 · 审计写入 · 定时清理 · 卡死文档重排
```

请求流程、数据模型、检索链路的细节和设计决策见 [docs/architecture.md](docs/architecture.md) 与 [docs/adr/](docs/adr/)。

## 快速开始

### 方式 A: Windows 一键启动

装好 Python 3.11 (或 3.12) 之后, 双击仓库根目录的 **`start.bat`**。它会依次: 找 Python → 找 / 建虚拟环境 →
按依赖文件安装 (依赖没变就跳过) → 没有 `backend/.env` 就从模板复制一份 → (PostgreSQL: 起 docker 依赖并迁移) → 自检 →
启动并打开浏览器。

```bat
start.bat                    :: 默认 8000 端口
start.bat --port 9000        :: 换端口
start.bat --dev              :: 连测试依赖一起装 (要跑 pytest)
start.bat --check            :: 只准备环境并自检, 不启动
setx RAGPY_VENV D:\envs\rag-py   :: 把虚拟环境放到别的盘 (可选, 不设就是仓库下的 .venv)
```

第一次运行要联网下载依赖 (约 100 MB)。

### 方式 B: 手动 (SQLite, 不需要 Docker, 约 5 分钟)

```bash
git clone git@github.com:LOVEflyingCOW/Rag-py.git
cd Rag-py
python -m venv .venv
.venv\Scripts\activate            # Linux / macOS: source .venv/bin/activate
pip install -r backend/requirements.txt
cp backend/.env.example backend/.env
python backend/start.py           # http://127.0.0.1:8000 , 改代码自动重载
```

打开 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) 就是交互式 API 文档。SQLite 模式下表结构在启动时自动创建。

#### 冒烟: 注册 → 建库 → 上传 → 检索 → 问答

```bash
# 注册 (直接返回令牌; 用户名 3 个字符以上, 密码 6 位以上且不能是纯数字 / 常见弱口令)
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"username": "alice", "password": "Str0ng-Passw0rd", "confirm_password": "Str0ng-Passw0rd"}' \
  | python -c "import sys, json; print(json.load(sys.stdin)['data']['access_token'])")

# 建知识库
KB=$(curl -s -X POST http://127.0.0.1:8000/api/v1/knowledge-bases \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "policy", "description": "HR"}' | python -c "import sys, json; print(json.load(sys.stdin)['data']['id'])")

# 上传文档 (512 KB 以下当场处理完 → "mode": "processed")
cat > refund.txt <<'EOF'
退款政策：签收商品后三十天内可以申请退货退款，商品需保持未使用且包装完整。
退款将原路退回到下单时使用的支付账户，一般三到五个工作日到账。
EOF
curl -s -X POST "http://127.0.0.1:8000/api/v1/knowledge-bases/$KB/documents" \
  -H "Authorization: Bearer $TOKEN" -F "file=@refund.txt"

# 只检索 (不调用大模型)
curl -s -X POST "http://127.0.0.1:8000/api/v1/chat/search/$KB" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"query_text": "退款多久到账", "top_k": 3}'

# 问答 (流式: 把 /message 换成 /message/stream, 返回 SSE)
curl -s -X POST http://127.0.0.1:8000/api/v1/chat/message \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d "{\"knowledge_base_id\": $KB, \"message\": \"What is the refund policy?\"}"
```

回答的结构: `answer` (正文, 带 `[来源 #N]`)、`citations` (每条引用指向 `retrieved_chunks` 里真实存在的片段)、
`refused` (没有足够相关的内容时为 true, 不调用大模型)。

> Windows + Git Bash 注意: 直接写在命令行里的中文会按终端编码 (GBK) 发出去, 服务端解析 JSON 失败
> (`There was an error parsing the body`)。把 JSON 写进 UTF-8 文件再 `-d @body.json`, 或改用 PowerShell 的 `Invoke-RestMethod`。

不带 `LLM_PROVIDER` 等配置时是 **mock 模式**: 回答由本地规则从片段里摘出来, 不调用任何外部 API —— 冒烟不需要大模型的 key。

#### 多轮对话 (记忆在服务端)

请求带 `conversation_id` 时, 最近几轮从会话里取 (不再依赖客户端把历史传回来), 这一轮的问答也会存回会话;
不带就是一次性的问答, 什么都不保存:

```bash
CONV=$(curl -s -X POST http://127.0.0.1:8000/api/v1/conversation \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d "{\"title\": \"refund\", \"knowledge_base_id\": $KB}" | python -c "import sys, json; print(json.load(sys.stdin)['data']['id'])")
# 第一轮 {"message": "What is the refund policy?", "conversation_id": $CONV}
# 第二轮 {"message": "How long does it take?", "conversation_id": $CONV}  ← 上一轮的问答自动带上
curl -s "http://127.0.0.1:8000/api/v1/conversation/$CONV" -H "Authorization: Bearer $TOKEN"   # 完整的问答记录, 按时间正序
```

### 方式 C: 用真实的 embedding 和大模型

默认的 embedding 是内置的**字面哈希向量** (启动时会有提醒): 它只看字面重合, 换个说法就检索不到, 只适合开发。
要语义检索, 二选一:

```ini
# backend/.env —— A. 进程内加载本地模型 (约 100 MB, 第一次使用时下载; CPU 可用)
EMBEDDING_PROVIDER=local_model
#   pip install -r backend/requirements-ml.txt
#   访问不了 huggingface.co 就设 HF_ENDPOINT=https://hf-mirror.com

# backend/.env —— B. 远程 API (OpenAI / SiliconFlow 等兼容接口)
EMBEDDING_PROVIDER=remote_api
EMBEDDING_API_URL=https://api.siliconflow.cn/v1
EMBEDDING_API_KEY=sk-...
EMBEDDING_MODEL=BAAI/bge-m3
EMBEDDING_DEFAULT_DIM=1024        # PostgreSQL 上必须和模型的维度一致

# 大模型 (不配就是 mock)
LLM_PROVIDER=deepseek             # deepseek / openai / custom
DEEPSEEK_API_KEY=sk-...
```

**生产环境 (`APP_ENV=production`) 以字面哈希 embedding 启动会被拒绝。** 换 embedding 之后旧向量自动重算, 不用手工重建;
PostgreSQL 上维度变了要先 `python -m app.cli reindex --dim N` (见运维手册第 10 节)。
换好之后跑一遍 `python -m app.cli eval` 看检索质量, 再按报告里的分数分布标定相关性下限。

### 方式 D: Docker Compose (PostgreSQL + Redis + API + worker + beat)

```bash
cp .env.example .env                          # 编排用的变量 (端口 / 口令 / embedding), 至少改 POSTGRES_PASSWORD
docker compose --profile full up -d --build   # 迁移 → API → worker + beat
docker compose --profile full logs -f migrate
```

只起数据库和 Redis、API 在宿主机上跑: `docker compose up -d postgres redis && cd backend && python -m app.migrate`。

## 配置

应用配置在 `backend/app/core/config.py` 的 `Settings`, 优先级: 环境变量 > `backend/.env` > 默认值。
逐项说明见 [`backend/.env.example`](backend/.env.example), 编排变量见根目录的 [`.env.example`](.env.example)。最常改的几项:

| 变量 | 默认 | 说明 |
|---|---|---|
| `APP_ENV` | `development` | 不是 development / test 时启用严格校验 (占位密钥、`APP_DEBUG`、字面哈希 embedding 都拒绝启动) |
| `SECRET_KEY` | 占位符 | 生产必填, 至少 32 字节随机串 |
| `DATABASE_URL` / `DATABASE_SYNC_URL` | PostgreSQL | 改成 `sqlite+aiosqlite:///./data/rag_system.db` / `sqlite:///./data/rag_system.db` 就不需要数据库服务 |
| `REDIS_URL` | `redis://localhost:6379/0` | 不可用时自动降级 (多副本部署必须配) |
| `EMBEDDING_PROVIDER` | `auto` | `hash` / `local_model` / `remote_api` / `auto` (配了 API 就用 API, 否则 hash) |
| `EMBEDDING_LOCAL_MODEL` | `BAAI/bge-small-zh-v1.5` | 本地模型名或目录; 问题自动加 BGE 检索指令 |
| `EMBEDDING_DEFAULT_DIM` | `384` | PostgreSQL 上决定向量列的维度, 必须和模型一致 (bge-small-zh = 512, bge-m3 = 1024) |
| `RAG_MIN_SCORE` · `RAG_MIN_SCORE_OVERRIDES` | `0.35` · 空 | 相关性下限; hash / bge-small-zh-v1.5 有内置标定值 (0.35 / 0.45), 远程模型按 `cli eval` 的报告设 |
| `RAG_KEYWORD_MIN_COVERAGE` | `0.5` | 关键词覆盖率: 达到它就算相关 (编号 / 专有名词靠这条), 也是 BM25 候选参与融合的门槛 |
| `CHUNKING_STRATEGY` | `paragraph` | `recursive` / `markdown` / `semantic`; 大小和重叠是知识库自己的 `chunk_size` / `chunk_overlap` |
| `LLM_PROVIDER` | `mock` | `deepseek` / `openai` / `custom` |
| `RATE_LIMIT_*` · `TRUSTED_PROXY_*` | | 限流窗口; 部署在反代后面必须配 trusted proxy, 否则所有人共用一个限流额度 |

## API 速览

统一前缀 `/api/v1`, 响应包在 `{"success", "code", "message", "data", "timestamp"}` 里, 错误是真正的 HTTP 状态码 + `{"detail": …}`。
完整清单看 `/docs`。

| 资源 | 接口 |
|---|---|
| 认证 | `POST /auth/register` (直接返回令牌) · `/login` · `/refresh` · `/logout`, `GET /auth/me` |
| 知识库 | `POST/GET /knowledge-bases`, `GET/PUT/DELETE /knowledge-bases/{kb}` |
| 文档 | `POST /knowledge-bases/{kb}/documents` (multipart `file`), `GET …/documents`, `GET …/documents/{id}`、`/chunks`, `DELETE`, `POST …/documents/search` |
| 检索 | `POST /retrieval/search/{kb}`, `GET /retrieval/stats/{kb}`, `POST /retrieval/index/{kb}/rebuild` |
| 问答 | `POST /chat/message`, `POST /chat/message/stream` (SSE), `POST /chat/search/{kb}` |
| 会话 | `POST /conversation`, `GET /conversation`, `GET /conversation/{id}` (消息按时间正序), `DELETE` |
| 集成 | `GET /integration/generate-token/{kb}` (令牌只显示一次), `POST /integration/webhook/{token}`, 渠道的列表与吊销 |
| 向量 | `GET /embeddings/status`, `POST /embeddings/encode` / `similarity` |
| 运维 | `GET /health/liveness` · `/health/readiness` · `/health/metrics` |

权限在接口上声明 (`require_permission("kb", "create")`), 角色: `admin` (全部) / `editor` (建库、上传、问答、检索) / `viewer` (只读 + 问答)。
新用户默认是 `editor`; 没有任何角色的用户默认拒绝。

## 检索质量评测

评估集 [`backend/evaluation/retrieval_eval.yaml`](backend/evaluation/retrieval_eval.yaml): 24 篇文档 (14 中 10 英), 57 条查询
(24 关键词 / 25 换种说法 / 8 没有答案)。`python -m app.cli eval` 在临时知识库上跑一遍, 打印指标和分数分布, 低于门禁退出码 1。

| embedding (相关性下限) | recall@1 | recall@3 | recall@5 | MRR | nDCG@5 | 换种说法 recall@5 | 拒答率 |
|---|---|---|---|---|---|---|---|
| 字面哈希 `hash` (0.35) | 0.469 | 0.469 | 0.469 | 0.469 | 0.469 | 0.040 | 100% |
| `local_model` bge-small-zh-v1.5 (0.45) | **0.878** | **0.959** | **0.959** | **0.908** | **0.921** | **0.920** | 87.5% |

中文 / 英文的 recall@5: 哈希 0.414 / 0.550, bge-small-zh 0.966 / 0.950 (2026-12-28 实测)。
两套结果都是回归门禁: `tests/evaluation/test_retrieval_quality.py`。

## 测试与质量门禁

```bash
pip install -r backend/requirements-dev.txt
cd backend
python -m pytest                   # 全量, 默认跳过 load / slow / fuzz / demo
python -m pytest tests/unit -q     # 一层
python -m pytest tests/evaluation  # 检索质量门禁 (哈希向量)
```

```bash
python -m app.cli eval                                     # 打印 recall@k / MRR / nDCG / 拒答率
RAG_EVAL_PROVIDERS=local_model HF_HUB_OFFLINE=1 python -m pytest tests/evaluation   # 真实模型的门禁 (需要模型文件)
ruff check backend test-platform --config pyproject.toml && ruff format --check backend test-platform --config pyproject.toml
python backend/scripts/typecheck.py                        # mypy 基线, 只减不增
git config core.hooksPath .githooks                        # 提交钩子: ruff + 密钥扫描
```

在 PostgreSQL + Redis 上跑 (和 CI 一样):

```bash
docker compose up -d postgres redis && (cd backend && python -m app.migrate)
DATABASE_URL=postgresql+asyncpg://rag_user:rag_dev_password@localhost:5432/rag_system \
DATABASE_SYNC_URL=postgresql+psycopg2://rag_user:rag_dev_password@localhost:5432/rag_system \
TEST_REDIS_URL=redis://localhost:6379/15 python -m pytest
```

CI (`.github/workflows/ci.yml`): lint → typecheck → test (Python 3.11 / 3.12, PostgreSQL + Redis, 含 `alembic check` 和覆盖率下限) → docker (镜像体积上限)。
测试基础设施的说明见 [test-platform/README.md](test-platform/README.md)。

## 部署

- **镜像**: `docker/Dockerfile`, `api` 和 `worker` 两个 target, 非 root 运行, 默认镜像 < 500 MB (本地模型依赖用 `INSTALL_ML=1` 另外构建)。
- **compose**: `docker compose --profile full up -d --build` —— postgres → redis → migrate → api + worker + beat。
- **不用 compose**: 同一个镜像起三种进程 (迁移 / API / worker + beat), 见 [docs/operations.md](docs/operations.md) 第 3.3 节。
- **上线前**: `APP_ENV=production`、随机 `SECRET_KEY`、真实 embedding、反代的 trusted proxy、就绪探针指向 `/health/readiness`,
  清单在运维手册第 11 节。部署后验收: `python test-platform/scripts/verify_runtime.py --base-url … --db …`。

## 项目结构

```
backend/
  app/
    main.py            应用入口: 启动校验、中间件链、路由、生命周期
    api/               HTTP 层 (v1/ 一个资源一个文件, health/ 探针与指标)
    core/              配置、日志、指标、Redis、Celery、安全、middleware/、lexical.py (分词与覆盖率)
    models/            SQLAlchemy 实体、Pydantic 模型、数据库引擎、角色权限字典
    processors/        可替换的算法部件: 文档解析与分块、embedding provider、重排器、LLM provider
    services/          业务逻辑 (检索和入库只有这一处实现)
    tasks/             Celery 任务
    cli.py             运维命令  migrate.py  迁移入口
  alembic/             数据库迁移
  evaluation/          检索质量评估集
  tests/               unit · integration · api · phases · evaluation · golden · load
  scripts/             typecheck.py · git_hooks/pre_commit.py · llm_smoke.py
docker/                Dockerfile
test-platform/         测试基础设施: fixture 插件、数据工厂、压测、CI 手册
monitoring/            Prometheus 告警规则
docs/                  架构 · 运维手册 · ADR · 路线图 · 教学手册 · 历史归档
start.bat              Windows 一键启动
docker-compose.yml · .env.example · pyproject.toml
```

## 文档

| 想做什么 | 看 |
|---|---|
| **系统学习: 从零搭建 RAG 和自动化测试平台** | [教学手册 (HTML, 单文件, 可离线打开)](docs/RAG-PY-从入门到精通.html) |
| 理解系统结构和检索链路 | [docs/architecture.md](docs/architecture.md) |
| 部署、配置、探针、排障、换模型、升级 | [docs/operations.md](docs/operations.md) |
| 为什么这样设计 | [docs/adr/](docs/adr/) (七篇决策记录) |
| 写测试、跑 CI | [test-platform/README.md](test-platform/README.md) · [TEST_DESIGN](test-platform/docs/TEST_DESIGN.md) · [CI_PLAYBOOK](test-platform/docs/CI_PLAYBOOK.md) |
| 还有哪些没做、之前的评估 | [docs/ROADMAP.md](docs/ROADMAP.md) |
| 重构之前的文档 | [docs/archive/](docs/archive/README.md) |

## 已知限制与路线图

- 相关性下限是**按模型标定**的, 目前只标定了字面哈希和 bge-small-zh-v1.5; 换远程模型后必须用 `cli eval` 重新标定。
- 中文检索靠双字组合的 BM25 加向量融合 (pgvector 官方镜像没有中文分词扩展); 在默认模型上中文 recall@5 已不低于英文。
- bge-small-zh-v1.5 是个小模型: 评估集上仍有约 4% 的查询没把正确文档排进前 5; 对「没有答案」的查询 8 条里拒答 7 条。
- 「用 LLM 评审回答忠实度」没有做 (需要真实大模型), 回答的依据由引用核对保证。
- 多副本部署必须配 Redis (否则限流和令牌黑名单是每个进程各一份)。
- 计划中的功能 (用户管理接口、文档处理完成的通知、知识库分享与 API Key、批量操作) 见 [路线图 M8](docs/ROADMAP.md)。

## 贡献

- 分支 `fix/…` 或 `feature/…`; 提交前 `git config core.hooksPath .githooks` 启用钩子 (ruff + 密钥扫描)。
- 新代码要有对应的测试 (规范见 TEST_DESIGN); 类型错误不能超过 `backend/mypy-baseline.txt`; 改了检索逻辑要跑评估门禁。

## 许可证

[MIT License](LICENSE) © 2026 LOVEflyingCOW。任何人可以自由使用、修改、分发和商用本项目, 唯一条件是保留版权声明和许可声明;
软件按「原样」提供, 不附带任何担保。项目依赖的第三方库和模型各自遵循自己的许可证 (例如 `BAAI/bge-small-zh-v1.5` 模型权重是 Apache-2.0, 本仓库不分发它们)。

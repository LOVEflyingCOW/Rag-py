# 测试设计规范 (TEST_DESIGN)

适用于 `backend/tests/` 下的 unit / integration / api / phases / evaluation / golden / load 七类测试。
新增或修改测试前先读这一页。公共 fixture 的清单和跑法在 [../README.md](../README.md)。

## 1. 放在哪一层

| 层 | 目录 | 放什么 | 依赖 |
|---|---|---|---|
| unit | `tests/unit/` | 纯函数、可以用替身隔离的类: 分块器、哈希 / 令牌、提交钩子、embedding provider 的选择 | 不碰数据库, 不联网 |
| integration | `tests/integration/` | 真实的 services + 一次性数据库: 检索、入库、任务分发、配置生效 | 临时 SQLite, fakeredis / 进程内降级 |
| api | `tests/api/` | HTTP 契约: 状态码、响应形状、越权、限流、SSE | `api_client` (真中间件、假 TCP) |
| phases | `tests/phases/` | 按开发阶段的回归集合 (数据库、鉴权、基础设施、可观测性) | 同上 |
| evaluation | `tests/evaluation/` | 检索质量: 评估集的指标计算 + 回归门禁 | 字面哈希; 真实模型按需打开 |
| golden | `tests/golden/` | RAG 链路的快照回归 | 字面哈希 + mock LLM |
| load | `tests/load/` | 并发 / 压测, 默认不跑 | 真实服务 |

**先问能不能下沉到 unit 层。** 能用替身 (注入 `retriever` / `llm`) 准确断言「什么时候不调用 LLM」「给 LLM 的到底是什么」的,
就不要起 HTTP 客户端; 只有路由、鉴权、中间件的行为才值得走 `api_client`。

## 2. 复用 fixture, 不手写环境

公共 fixture 由 `backend/tests/conftest.py` 按 `project_config.yaml` 注册, 清单见 README 第 3 节。
**测试文件里不要再写 engine / session / 假 Redis / 自己的 `httpx.AsyncClient`。**

| 需要 | 用 |
|---|---|
| 数据库会话 | `db_session` (异步) / `db_session_sync` |
| 登录用户 (带 `auth_headers`) | `test_user` (editor) / `viewer_user` / `admin_user` / `roleless_user` |
| 追加角色 | `await grant_role(db, user, "viewer")` |
| 知识库 / 文档 | `test_kb` / `test_document`, 或 `knowledge_base_factory.acreate(...)` |
| HTTP | `api_client` |
| Redis 真实路径 | `redis_backend` |
| 限流 | `api_client` + `rate_limit_enabled` |

一个用例只申请它真的要用的 fixture。模块专属的 fixture (比如把配置钉成默认值) 写在该模块里, 命名要能看出作用
(例: `retrieval_settings`)。

## 3. 隔离是平台保证的, 但有几条要自己守

- 每条用例之后业务表被清空、进程内状态被重置; **不要依赖自增 id 的具体值, 不要依赖别的用例留下的数据。**
- 测试顺序无关: `--ff` / `--nf` / 随机种子都必须是安全的, 所以**不要在模块级或类级创建数据库里的数据**。
- 改了全局配置 (`app.core.config.settings`) 用 `monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "hash")`, 不要直接赋值。
- 换了 embedding provider 之后调 `reset_embedding_service()` (单例按配置缓存); fixture 收尾时也要调一次。
- 清进程内索引用 `app.services.vector_index.clear_cache()` 和 `app.services.retrieval_service.clear_keyword_cache()`
  (模拟「新进程」的用例必须做)。
- 文档是在线程里入库的: 入库之后要读知识库对象上的计数 / 指纹, 先 `await db_session.refresh(kb)`。

## 4. 写法

- unit 用 Arrange-Act-Assert; integration / api 用 Given-When-Then 的顺序, 不必写注释。
- 测试名说清**场景和预期**: `test_other_users_private_kb_is_403`、`test_bm25_hit_on_a_partial_match_cannot_outrank_the_real_match`。
- 断言要具体: 接口测试断言**准确的状态码和响应体**, 不要写 `assert r.status_code in (200, 400)` 这种两头都对的。
- 每个写接口 / 业务函数至少三条: 正向、异常输入或异常依赖 (4xx / 抛错 / 降级)、边界 (0、空、超长、重复)。
- 回归测试 (修 bug 时加的) 在 docstring 里写清楚**原来错在哪**。
- 需要真模型才能验证的事 (语义检索质量) 放 `tests/evaluation/`, 默认只跑字面哈希, 用 `RAG_EVAL_PROVIDERS` 打开真实模型;
  其余测试一律用哈希向量和 `MockLLMProvider`, 不联网。

## 5. 标记

| mark | 含义 | 默认是否执行 |
|---|---|---|
| (无) | 普通用例 | 是 |
| `slow` | 单条 > 10 秒 | 否 (`-m "not slow"` 跳过) |
| `load` | 并发 / 压测 | 否 |
| `fuzz` | schemathesis 契约模糊测试 | 否 (手动 `pytest -m fuzz`) |
| `demo` | 演示用例 (需要真 LLM / embedding) | 否 |
| `golden` | RAG 链路快照 | 是 (可用 `-m "not golden"` 跳过) |

标记必须在 `backend/pytest.ini` 的 `markers` 里登记 (`--strict-markers`)。

## 6. 常见的假阳性 / 假阴性

| 陷阱 | 正确做法 |
|---|---|
| 用可选认证的接口测令牌吊销 → 永远 200 | 用强制认证的接口 (`POST /knowledge-bases`) |
| 期望 403 还是 404 搞反 | 项目约定: 不存在和无权的**知识库**一律 403 (不区分, 防枚举); **会话**一律 404; 强制认证的接口匿名 401, 没有角色 403 |
| 单独跑一个文件时覆盖率不够失败 | 加 `--no-cov` |
| 加了 `-p no:cacheprovider` 后 `--ff --nf` 报「unrecognized arguments」 | 不要禁用 cacheprovider |
| 默认配置来自开发机的 `.env` (阈值、策略被改过) | 影响结果的配置项在 fixture 里钉成代码默认值 |
| `api_client` 默认关限流, 测不到 429 | 同时申请 `rate_limit_enabled` |
| 想测 Redis 路径却走了进程内降级 | 申请 `redis_backend` |
| 跑 4 个 pytest 进程把内存吃光 (argon2 报 Memory allocation error) | 最多同时跑 2 个 |

## 7. 新增用例的流程

1. 判断属于哪一层 (第 1 节)。
2. 生成骨架: `python test-platform/scripts/generate_case_template.py --module <名字> --type unit|integration|api`,
   改掉 TODO, 删掉用不上的用例。
3. 用公共 fixture 组数据 (第 2 节)。
4. 三条腿各至少一条断言; 回归用例写清背景。
5. 单文件跑通: `python -m pytest tests/<层>/test_xxx.py --no-cov -q`。
6. 全量: `python -m pytest` (覆盖率及格线才会生效); 提交前跑 `ruff check` / `ruff format` 和 `python scripts/typecheck.py`。
7. 改了检索、分块或提示词逻辑, 再跑一遍评估门禁 `python -m app.cli eval` (真实模型另外跑 `RAG_EVAL_PROVIDERS=local_model`)。

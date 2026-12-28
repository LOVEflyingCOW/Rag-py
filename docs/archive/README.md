# 历史文档归档

这里的文档描述的是 **2026-12 重构之前** 的 RAG-PY。它们记录了项目是怎么一步步走到今天的，
对了解「为什么这样设计」有用，但其中的代码走读、目录结构和模块名（`VectorStoreManager`、`PgVectorStore`、
FAISS 索引文件、`document_pipeline`、PostgreSQL 全文检索等）都已经不存在了。

**要看当前系统是怎么工作的，请读 [../architecture.md](../architecture.md) 和 [../operations.md](../operations.md)。**

| 文件 | 内容 | 期间 |
|---|---|---|
| `architecture_pre_refactor.md` | 重构前的架构文档（逐文件阅读源码后写的） | 2026-08 |
| `code_walkthrough_pre_refactor.md` | 重构前的代码走读（backend 源码逐段解释，3542 行；原 `backend/docs/code_walkthrough.md`） | 2026-08 |
| `code_walkthrough_by_patterns.md` | 重构前的代码走读（按重复代码模式归纳，9119 行；原根目录的 `CODE_WALKTHROUGH.md`） | 2026-08 |
| `design_v2_phase_plan.md` | 「工业级升级」设计方案，Phase 1–6 的计划 | 2026-08-14 |
| `work_log_phase1-4.md` | Phase 1–4 完整工作记录 | 2026-08-14 |
| `PHASE3_4_COMPLETION.md` | Phase 3 / 4 的缺口补全记录 | 2026-08-14 |
| `PHASE4_WORK_LOG.md` | Phase 4 工作记录 | 2026-08-14 |
| `PHASE5_WORK_LOG.md` | Phase 5 工作记录 | 2026-08-14 |
| `PHASE6_WORK_LOG.md` | Phase 6 工作记录 | 2026-08 |
| `PHASE7_PLATFORM_ITERATION_LOG.md` | test-platform 第 7 轮迭代日志 | 2026-08 |
| `test_platform_hub.md` | 测试平台总览（功能清单 + 路线图），已被 `test-platform/README.md` 取代 | 2026-08 |
| `test_design_v1.md` | 旧版测试设计规范，已被 `test-platform/docs/TEST_DESIGN.md` 取代 | 2026-08 |
| `00_从零开始学自动化测试平台.md` | 逐行讲解早期 test-platform 代码的教程；fixture 和目录结构已变，以现在的 README 为准 | 2026-08 |
| `bugfixes_and_optimization_log.md` | 24 类 Bug 的根因与修复记录（基于旧的 `test_full.py`） | 2026-08 |

说明：

- 这些文档里的链接是按作者当年的本机路径写的（`file:///c:/Users/...`），在别的机器上点不开是正常的。
- 归档意味着不再维护。发现和当前代码不一致的地方，以代码为准，不回来改这些文件。

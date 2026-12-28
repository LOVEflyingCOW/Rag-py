# ADR-0003: 固定 Python 3.11 + pydantic v1

- 状态: 已采纳 (2026-12)

## 背景

pydantic v2 (2023 年中发布) 是不兼容的大版本: `orm_mode` → `from_attributes`, `parse_obj` → `model_validate`,
`validator` → `field_validator`, `BaseSettings` 搬到了 `pydantic-settings` 等等。
项目的每个 schema、每个 settings 调用都受影响, 而 FastAPI 0.104 同时支持 v1 和 v2。
celery 5.5.3 在 Python 3.11 和 3.12 下都能导入并跑完全量测试; 项目依赖是按 Python 3.11 锁定的。

## 决策

**留在 pydantic 1.10.x 和 Python 3.11** (锁定文件里是 `pydantic==1.10.27`), 在服务层代码里用 v1 的写法;
Python 3.12 可以跑测试, 但生产镜像和依赖锁定文件 (`requirements-linux.txt`) 以 3.11 为准 (`requires-python = ">=3.11,<3.13"`)。

升级到 pydantic v2 是一次独立的迁移, 不和功能开发混在一起做。

## 备选方案

- **现在就升 v2**: 要改的调用点很多, 收益 (校验更快) 对这个项目不明显; 而且会打断正在进行的正确性修复。
- **用 `pydantic.v1` 兼容层**: 引入两套 API 并存, 读代码的人要时刻分辨自己在哪一层。

## 影响

- 依赖锁定在 pydantic 1.10.27; 新 schema 用 `models/schemas/_compat.py` 的兼容入口 (`ORMBaseModel`、`field_validator`),
  它们在 v1 和 v2 下都能工作 —— 真要升级时, 从 `_compat.py` 和 `core/config.py` 的 `BaseSettings` 导入开始, 不用逐个改 schema。
- 服务层里 `.dict()` / `parse_obj` 这类 v1 写法在升级时要一起换, 升级是一次独立的迁移。
- 依赖升级时不要顺手把 pydantic 带到 2.x。

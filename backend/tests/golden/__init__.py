"""Golden Set RAG Snapshot 回归测试包。

包含:
  - golden_dataset.yaml:   固定语料 + 期望（6 篇文档 / 8 条查询）+ 检索参数
  - golden_dataset.py:     YAML loader（加载时校验数据）
  - golden_runner.py:      建库（真实入库链路）+ 测量（RetrievalService / RAGPipeline）→ snapshot 记录
  - snapshot_utils.py:     通用的 snapshot 序列化 / hash / diff 工具（项目无关）
  - test_rag_snapshot.py:  主测试文件（设计说明见模块 docstring）

运行方式:
  cd backend
  python -m pytest tests/golden                                      # 和已提交的基线比对
  python -m pytest tests/golden --update-golden-snapshots            # 重新生成基线（跳过比对）

snapshot 基线: tests/snapshots/golden_rag_snapshot.json
"""

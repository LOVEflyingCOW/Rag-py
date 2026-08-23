"""Golden Set RAG Snapshot 回归测试包。

包含:
  - golden_dataset.py: 固定语料 + 期望（6 文档 / 8 查询）
  - snapshot_utils.py: 通用 Snapshot 比对工具（项目无关）
  - test_rag_snapshot.py: 主测试文件

运行方式:
  cd backend
  ..\\venv\\Scripts\\python.exe -m pytest tests/golden/test_rag_snapshot.py -v

首次运行 / 更新基线:
  ..\\venv\\Scripts\\python.exe -m pytest tests/golden/test_rag_snapshot.py \\
      -v --update-golden-snapshots
"""

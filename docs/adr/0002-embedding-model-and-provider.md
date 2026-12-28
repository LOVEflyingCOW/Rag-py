# ADR-0002: embedding 用可替换的 provider, 默认本地模型 bge-small-zh-v1.5

- 状态: 已采纳 (2026-12-28)
- 相关: [ADR-0001](0001-vectors-in-postgresql.md)、[ADR-0004](0004-hybrid-retrieval-fusion.md)

## 背景

项目原来只有一个「字符 n-gram 哈希」向量实现: 不联网、不装模型, 但它衡量的只是字面重合, 没有语义 ——
「怎么付款」和「支持哪些支付方式」在它看来毫不相关。在 57 条查询的评估集上 recall@5 只有 0.47, 换种说法的查询 96% 答不上。
它却顶着「本地 embedding」的名字被当成正式实现在用。

## 决策

**三个 provider, 一个开关 (`EMBEDDING_PROVIDER`), 每个知识库只能有一套 embedding。**

| provider | 用途 |
|---|---|
| `hash` | 原来的哈希实现, 改名说明「没有语义, 只适合开发和测试」; 生产环境以它启动被拒绝 (`EMBEDDING_ALLOW_HASH=true` 显式放行) |
| `local_model` | sentence-transformers 在进程内加载真实模型, 默认 `BAAI/bge-small-zh-v1.5` (中文, 512 维, ~100 MB, CPU 可用) |
| `remote_api` | OpenAI 兼容的 HTTP API, 给不想在进程里跑模型的部署 |

配套的决定:

1. **问题和文档分开编码**: BGE 系列规定问题前面要加一句检索指令, 文档不加。实测 (bge-small-zh-v1.5) 加了指令之后
   命中项和第二名的差距从约 0.1 拉大到约 0.2, 无关问题的最高分从 0.53 降到 0.44。
2. **知识库记 embedding 指纹** (`knowledge_bases.embedding_model` = `provider/模型`): 入库和检索前都核对,
   换了 embedding 之后旧向量自动清空重算, 不需要人工重建, 也不会出现新旧向量混在一个库里。
3. **相关性下限按 embedding 标定** (`RAG_MIN_SCORE` / `RAG_MIN_SCORE_OVERRIDES`): hash 0.35, bge-small-zh-v1.5 0.45,
   用 `python -m app.cli eval` 在评估集上量出来。沿用给哈希标定的 0.35 时, 真实模型对「没有答案」的查询一半没有拒答。

## 评估结果 (2026-12-28, `backend/evaluation/retrieval_eval.yaml`)

| | recall@1 | recall@5 | MRR | nDCG@5 | 换种说法 recall@5 | 拒答率 |
|---|---|---|---|---|---|---|
| hash (0.35) | 0.469 | 0.469 | 0.469 | 0.469 | 0.040 | 100% |
| bge-small-zh-v1.5 (0.45) | 0.878 | 0.959 | 0.908 | 0.921 | 0.920 | 87.5% |

中文和英文的 recall@5: 0.966 / 0.950。这两个模型各有回归门禁 (`tests/evaluation/test_retrieval_quality.py`)。

## 备选方案

- **只保留哈希实现, 调阈值**: 阈值救不了没有语义的向量。
- **只接远程 API**: 内网 / 不想按调用付费的部署用不了; 且必须先有网络才能跑起来。
- **更大的本地模型 (bge-base / bge-m3)**: 质量再高一点, 但 bge-m3 是 1024 维、2 GB 以上, 加载和推理都慢得多;
  小模型在这个评估集上的召回已经够用, 需要时改 `EMBEDDING_LOCAL_MODEL` 即可。

## 影响

- `local_model` 需要 `requirements-ml.txt` (镜像用 `INSTALL_ML=1` 构建), 第一次使用要下载模型。
- 换模型会触发全量重算: 第一次检索 / 入库时那个知识库会慢一次。
- 相关性下限是模型相关的, 换远程模型后必须重新标定。

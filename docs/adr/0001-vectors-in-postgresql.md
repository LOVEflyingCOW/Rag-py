# ADR-0001: 向量存在 PostgreSQL 的 `chunks.embedding` 里

- 状态: 已采纳 (2026-12 重构中确立)
- 相关: [ADR-0002](0002-embedding-model-and-provider.md)、[ADR-0004](0004-hybrid-retrieval-fusion.md)

## 背景

重构前向量放在独立的向量库 / 索引文件里 (FAISS 文件、`PgVectorStore`), 和业务表 (`chunks`) 各存一份。
两边靠应用代码同步, 于是出现了一整类缺陷: 删了文档向量还在 (检索出已删除的内容)、重建索引期间两边不一致、
换 embedding 后旧向量没人清、四条检索路径各读各的。

## 决策

**向量是 chunk 的派生数据, 和 chunk 存在同一行**: PostgreSQL 上 `chunks.embedding` 是 `vector(n)` (HNSW 索引, 余弦距离),
SQLite 上是 JSON 列 (测试与本地开发, 在内存里算)。不引入独立的向量数据库或索引文件。

推论:

- 删除文档 = 删除 chunk 行 = 删除向量, 一个事务, 没有同步问题。
- 向量可以从正文重算, 所以「清空重建」永远是安全的恢复手段。
- 知识库上记一个 embedding 指纹, 对不上就清空重算 (见 ADR-0002)。

## 备选方案

- **独立向量库 (Milvus / Qdrant / pgvector 单独的库)**: 要维护两套数据的一致性和两套部署; 项目规模 (单库百万级以内)
  用不上它们的分片能力。
- **FAISS 索引文件**: 和数据库不同步的问题正是要解决的; 多副本部署时文件还得共享。
- **PostgreSQL 全文检索 + zhparser 做中文检索**: 官方 `pgvector/pgvector` 镜像不带中文分词扩展, 要自建镜像。
  现在用应用侧的 BM25 加融合解决 (ADR-0004)。

## 影响

- 需要pgvector 扩展; 维度是列类型的一部分, 换了维度的模型要先改列 (`python -m app.cli reindex --dim N`)。
- 检索时回表是免费的 (向量就在同一行), 融合前可以直接核对 chunk 是否还存在。

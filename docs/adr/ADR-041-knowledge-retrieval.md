# ADR-041: 知识检索——黑话用 llm-wiki + BM25，剧情与人物用 RAG + 摘要导航

**状态**: 已决策（未实施；黑话与剧情部分由 [ADR-044](ADR-044-knowledge-base.md) 修订）
**日期**: 2026-11-29
**决策者**: Laplace
**关联**: [讨论稿](../architecture-discussions/ADR-041-knowledge-retrieval.md)、ADR-022、ADR-035；细化讨论中：[ADR-044 讨论稿](../architecture-discussions/ADR-044-mooncell-knowledge-base.md)（2026-11-29 调研：剧情来源应为官方剧本，Mooncell 无剧情梗概）

## 决策

1. 黑话：同步 Mooncell「FGO黑话·梗·成句」原文（L1，按修订号增量），由模型整理为结构化词条（L3，带出处与版本号），BM25 检索；可规则化的词条反哺 L3 配置。
2. 剧情与人物：RAG（BM25 + 向量混合，元数据过滤）为主，llm-wiki 摘要页为导航层；回答必须引用出处。
3. 官方游戏文本只在本地建索引、少量引用，不进仓库；Mooncell 内容遵守 CC BY-NC-SA 4.0。
4. 整理页面由模型生成，必须保留原文并定期核对一致性，回答以原文为准。

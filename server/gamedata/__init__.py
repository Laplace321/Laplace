"""Laplace 游戏数据层（重构原型）。

与游戏原生结构对齐：实体 → 技能/宝具版本 → 函数 → Buff → 数值轴 + 作用对象 + 条件。
效果语义由效果目录（catalog）统一解释，查询端只用通用接口，不再按效果拆分 Skill。

模块：
- targets: FuncTargetType 原生语义（受益者、可选性、玩家可见性）
- model: 不可变事实对象
- ingest: Atlas 原始快照 → 事实
- catalog: Schema Mirror + overlay + 单位表 → 效果目录
- store: SQLite 事实库（含快照来源与效果标签）
- query: 通用效果查询 find_entities
- snapshot: Atlas 快照下载与变更检测
"""

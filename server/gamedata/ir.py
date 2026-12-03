"""查询中间语言（Query IR，ADR-037）。

大模型只输出这份结构化查询；字段名与取值都是玩家用语（中文），不含任何内部枚举。
程序负责校验（Pydantic）、词汇解析（L3）与确定性编译（ir_exec，调用 L4）。

扩展位置（第一版只校验、不执行，执行时明确回复「暂不支持」）：
- 受益者 / 对方为实体引用（「给千子村正增伤」「特攻某关卡敌人」）
- 效果分组（「增伤」「生存」）
- 意图「推荐」（组队，交给 L5 搜索与计算）
"""

from __future__ import annotations

import copy
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from server.gamedata.catalog import EffectCatalog
from server.gamedata.naming import Naming

IR_VERSION = 1

TargetKind = Literal["从者", "礼装", "关卡", "活动", "卡池", "道具"]
Intent = Literal["列表", "计数", "详情", "对比", "推荐", "计算"]
BeneficiaryWord = Literal["不限", "自身", "其他队友", "全体队友", "敌方"]
SourceWord = Literal["技能", "宝具", "职阶技能", "附加技能", "礼装效果"]
SectionWord = Literal["基础", "技能", "宝具", "职阶技能", "附加技能", "素材", "掉落", "用途", "敌人", "商店"]

ENTITY_KINDS = ("从者", "礼装")
MAX_LIMIT = 50


class _M(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)


class EntityRef(_M):
    """指向一个具体对象（预留：关系型问题）。"""

    servant: str | None = Field(None, alias="从者")
    enemy: str | None = Field(None, alias="敌人")
    quest: str | None = Field(None, alias="关卡")

    @model_validator(mode="after")
    def _one(self) -> EntityRef:
        if sum(v is not None for v in (self.servant, self.enemy, self.quest)) != 1:
            raise ValueError("实体引用必须且只能填写「从者」「敌人」「关卡」之一")
        return self


class EffectCond(_M):
    name: str | None = Field(None, alias="名称", description="效果名或玩家说法，如「NP增加」「自充」「攻击力提升」")
    group: str | None = Field(None, alias="效果分组", description="预留：如「增伤」「生存」")
    beneficiary: BeneficiaryWord | EntityRef | None = Field(
        None, alias="受益者", description="谁受益；不填按玩家说法默认（如「自充」为自身）"
    )
    opponent: EntityRef | None = Field(None, alias="对方", description="预留：效果针对的敌人或关卡")
    min_value: float | None = Field(None, alias="最小值", description="百分比效果填百分数，如 50 表示 50%")
    max_value: float | None = Field(None, alias="最大值")
    sources: list[SourceWord] | None = Field(None, alias="来源")
    aggregate: Literal["取最大", "多项相加"] | None = Field(None, alias="合计")
    include_triggered: bool = Field(True, alias="含条件触发")

    @model_validator(mode="after")
    def _check(self) -> EffectCond:
        if (self.name is None) == (self.group is None):
            raise ValueError("效果条件必须且只能填写「名称」或「效果分组」之一")
        if self.min_value is not None and self.max_value is not None and self.min_value > self.max_value:
            raise ValueError("最小值不能大于最大值")
        return self


NPCardWord = Literal["蓝卡", "红卡", "绿卡"]
NPTargetWord = Literal["全体", "单体", "辅助"]


class NPCond(_M):
    np_card: NPCardWord | None = Field(None, alias="宝具卡色")
    np_target: NPTargetWord | None = Field(None, alias="宝具范围")
    effects: list[EffectCond] = Field(
        default_factory=list, alias="效果", description="同一宝具必须满足的所有效果；不写来源"
    )

    @model_validator(mode="after")
    def _check(self) -> NPCond:
        if not (self.np_card or self.np_target or self.effects):
            raise ValueError("「同一宝具」至少填写卡色、范围、效果之一")
        if any(e.sources is not None for e in self.effects):
            raise ValueError("「同一宝具」内的效果来源已限定为宝具，请删除「来源」")
        return self


class AttrCond(_M):
    class_name: str | None = Field(None, alias="职阶", description="如「剑阶」「裁定者」")
    rarity: int | None = Field(None, alias="稀有度", ge=0, le=5)
    np_card: NPCardWord | None = Field(None, alias="宝具卡色")
    np_target: NPTargetWord | None = Field(None, alias="宝具范围", description="「辅助」仅指辅助宝具，不是从者定位")
    min_np_forms: int | None = Field(
        None,
        alias="最少可切换宝具数",
        ge=2,
        description="按同一从者符合本属性条件的可用宝具形态计数，含切色、变身和灵基切换，排除被强化替代的旧版",
    )
    attribute: Literal["天", "地", "人", "星", "兽"] | None = Field(None, alias="属性")
    gender: Literal["男性", "女性", "其他"] | None = Field(None, alias="性别")
    traits: list[str] = Field(default_factory=list, alias="特性", description="全部满足，如「龙」「王」")

    @model_validator(mode="after")
    def _non_empty(self) -> AttrCond:
        if not any(v not in (None, []) for v in self.model_dump().values()):
            raise ValueError("属性条件至少填写一项；不需要属性条件时请删除这一项")
        return self


class Clause(_M):
    """条件树节点：必须且只能填写一个键。"""

    effect: EffectCond | None = Field(None, alias="效果")
    attr: AttrCond | None = Field(None, alias="属性")
    np: NPCond | None = Field(None, alias="同一宝具", description="存在一个宝具同时满足其中的所有条件")
    all_of: list[Clause] | None = Field(None, alias="全部满足", min_length=1)
    any_of: list[Clause] | None = Field(None, alias="任一满足", min_length=1)
    none_of: list[Clause] | None = Field(None, alias="排除", min_length=1)

    @model_validator(mode="after")
    def _one(self) -> Clause:
        if sum(v is not None for v in (self.effect, self.attr, self.np, self.all_of, self.any_of, self.none_of)) != 1:
            raise ValueError("每个条件必须且只能填写「效果」「属性」「同一宝具」「全部满足」「任一满足」「排除」之一")
        return self

    def effects(self) -> list[EffectCond]:
        """按出现顺序列出所有效果条件（排除分支中的不计入排序依据）。"""
        if self.effect is not None:
            return [self.effect]
        if self.np is not None:
            return self.np.effects
        return [e for c in (self.all_of or self.any_of or []) for e in c.effects()]


class Params(_M):
    level: int = Field(10, alias="技能等级", ge=1, le=10)
    np_level: int = Field(1, alias="宝具等级", ge=1, le=5)
    overcharge: Literal[100, 200, 300, 400, 500] = Field(100, alias="充能")
    version: Literal["强化后", "强化前"] = Field("强化后", alias="版本")
    ascension: int | None = Field(None, alias="灵基", ge=0, le=4, description="从者灵基阶段上限；不填为满灵基")
    mlb: bool | None = Field(None, alias="满破", description="礼装是否满破；不填为满破")
    region: Literal["国服", "日服"] = Field("国服", alias="区服")
    cn_unreleased: bool = Field(
        False,
        alias="国服未实装",
        description="只列日服已有、国服尚未实装的对象（区服自动按日服）；玩家问「日服有国服没有的」时用",
    )


class Sort(_M):
    by: Literal["效果数值", "图鉴编号", "稀有度"] = Field(alias="按")
    order: Literal["降序", "升序"] | None = Field(None, alias="方向", description="不填时图鉴编号升序，其余降序")


class TimeFilter(_M):
    ongoing: bool | None = Field(None, alias="进行中")
    month: str | None = Field(None, alias="月份", pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="YYYY-MM")

    @model_validator(mode="after")
    def _one(self) -> TimeFilter:
        if (self.ongoing is not None) == (self.month is not None):
            raise ValueError("时间条件必须且只能填写「进行中」或「月份」之一")
        return self


class MemberCondition(_M):
    source: Literal["全队", "自备", "好友助战"] = Field("全队", alias="来源")
    servant: str | None = Field(None, alias="从者", pattern=r"\S")
    role: Literal["辅助"] | None = Field(None, alias="职责")
    minimum: int = Field(1, alias="最少", ge=0, strict=True)
    maximum: int | None = Field(None, alias="最多", ge=0, strict=True)

    np_level: int | None = Field(
        None, alias="宝具等级", ge=1, le=5, strict=True, description="同一成员槽位记录的确切宝具等级"
    )

    @model_validator(mode="after")
    def _check(self) -> MemberCondition:
        if self.servant is None and self.role is None:
            raise ValueError("成员条件至少填写「从者」或「职责」之一")
        if self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("成员数量下限不能高于上限")
        return self


class PlayerServant(_M):
    servant: str = Field(alias="从者", pattern=r"\S")
    ownership: Literal["持有", "未持有", "未知"] = Field("未知", alias="持有状态")
    np_level: int | None = Field(None, alias="宝具等级", ge=1, le=5, strict=True)
    bond: int | None = Field(None, alias="羁绊等级", ge=0, le=15, strict=True)
    quote: str = Field(alias="原话", pattern=r"\S")


class MemberPreference(_M):
    servant: str = Field(alias="从者", pattern=r"\S")
    source: Literal["全队", "自备", "好友助战"] = Field("全队", alias="来源")
    direction: Literal["优先使用", "尽量回避"] = Field(alias="方向")
    quote: str = Field(alias="原话", pattern=r"\S")


class Recommend(_M):
    """组队推荐：只声明目标与约束，由 L5 求解器执行。「羁绊最大」（ADR-038）；「通关」：周回本 3T 配队（ADR-039）。"""

    goal: Literal["羁绊最大", "通关"] | None = Field(
        None, alias="目标", description="「羁绊最大」：挂羁绊配队；「通关」：给关卡推荐能 3T（一回合一面）的编队"
    )
    quest: str | None = Field(None, alias="关卡")
    event: str | None = Field(
        None, alias="活动", description="活动名或简称（玩家原话）；不给关卡时取该活动的最终周回本（等级最高的周回本）"
    )
    quest_level: str | None = Field(
        None, alias="关卡等级", description="与「活动」连用：如 90++、90+，取该活动对应等级的周回本"
    )
    turns: int | None = Field(None, alias="回合数", ge=1, le=10)
    must_use: list[str] = Field(default_factory=list, alias="必须使用")
    exclude: list[str] = Field(
        default_factory=list,
        alias="不使用",
        description="通关推荐：不想用的从者（如「不用梅林」）；共享队伍中含这些从者的不推荐",
    )
    member_conditions: list[MemberCondition] = Field(default_factory=list, alias="成员条件")
    player_servants: list[PlayerServant] = Field(default_factory=list, alias="玩家从者信息")
    preferences: list[MemberPreference] = Field(default_factory=list, alias="成员偏好")
    team_scope: Literal["全关", "已展示"] | None = Field(None, alias="队伍范围", description="追问重筛上一轮关卡的范围")
    no_bond_ce: list[str] = Field(
        default_factory=list,
        alias="不带羁绊礼装",
        description="羁绊最大：这些必带从者不带羁绊礼装（礼装位留给 NP 礼装等，如「村正不带羁绊礼装」）；需同时写进「必须使用」",
    )
    bond_scope: Literal["当前关卡", "全部匹配", "已展示", "范围待确认"] | None = Field(
        None,
        alias="比较共享队伍羁绊",
        description="指定关卡时可在该关卡收录队伍中比较单场羁绊；追问可指定上一轮全部匹配或已展示",
    )
    explain: bool = Field(False, alias="解释打法", description="明确问打法原因、能否替换成员或要求分析时为真")
    owned_only: bool = Field(False, alias="仅持有")
    cost_cap: int | None = Field(None, alias="COST上限", ge=1, le=200)
    teapot: bool = Field(False, alias="茶壶")


class Calc(_M):
    """计算：羁绊（ADR-038）——单场羁绊与升级所需场次；首回合NP（R6.2）——主力首回合出卡前能攒多少 NP；
    伤害（R6.3）——主力宝具的伤害，给了关卡则逐波判断能否打穿；周回（ADR-039）——给定编队能否在关卡 3T。"""

    kind: Literal["羁绊", "首回合NP", "伤害", "周回"] = Field(alias="类型")
    quest: str | None = Field(
        None, alias="关卡", description="羁绊、周回计算必填（周回也可用「活动」代替）；伤害计算可选（逐波判断能否打穿）"
    )
    event: str | None = Field(None, alias="活动", description="周回：活动名或简称，取该活动的最终周回本")
    servants: list[str] = Field(
        default_factory=list,
        alias="从者",
        max_length=6,
        description="按编队顺序：前 3 名为前排，其余为后排；同一从者带两名就写两次",
    )
    ces: list[str] = Field(default_factory=list, alias="礼装", max_length=6, description="依次对应从者；不带写空字符串")
    bond_equipment_followup: Literal["待确认礼装", "改礼装"] | None = Field(
        None,
        alias="比较上轮羁绊",
        description="沿用上一轮单场羁绊计算仅换礼装。未说明具体礼装或佩戴对象时用待确认礼装；已说明时填写礼装",
    )
    current_level: int | None = Field(None, alias="当前羁绊", ge=0, le=15)
    target_level: int | None = Field(None, alias="目标羁绊", ge=1, le=15)
    teapot: bool = Field(False, alias="茶壶")
    attacker: str | None = Field(None, alias="主力", description="首回合NP：要开宝具的从者；不填为第一名")
    mystic_code: str | None = Field(None, alias="魔术礼装")
    mystic_code_level: int = Field(10, alias="魔术礼装等级", ge=1, le=10)
    append2_level: int | None = Field(
        None, alias="附加技能2", ge=0, le=10, description="「魔力装填」等级；不填视为未解放"
    )
    skill_level: int = Field(10, alias="技能等级", ge=1, le=10)
    np_level: int = Field(1, alias="宝具等级", ge=1, le=5, description="伤害：主力宝具等级（几宝）")
    overcharge: int = Field(1, alias="OC", ge=1, le=5, description="伤害：宝具 OC 阶段")
    fou: int | None = Field(None, alias="芙芙", ge=0, le=2000, description="伤害：主力 ATK 芙芙；不填按 1000")
    level: int | None = Field(None, alias="等级", ge=1, le=120, description="伤害：主力等级；不填按自然满级")
    enemy_class: str | None = Field(None, alias="敌人职阶", description="伤害：不给关卡时可指定敌人职阶")
    class_board: bool = Field(
        False, alias="职阶星图满树", description="伤害 / 周回：玩家说「满树」「星图点满」时为 true；默认不满树"
    )
    grand: str | None = Field(
        None,
        alias="冠位从者",
        description="伤害 / 周回：玩家指明作为冠位从者的从者（冠位强化盘点满并加冠位 ATK）；冠位戴冠战关卡会自动判断",
    )
    defeated: int | None = Field(
        None,
        alias="已击破柱数",
        ge=0,
        le=7,
        description="伤害：第二部终章决断战（「终章柱子战」）已击破的柱子数；玩家没说就不填（自动对比 0 / 4 / 7 柱）",
    )

    @model_validator(mode="after")
    def _check(self) -> Calc:
        if self.bond_equipment_followup and self.kind != "羁绊":
            raise ValueError("「比较上轮羁绊」只用于羁绊计算")
        if not self.servants and not self.bond_equipment_followup:
            raise ValueError("计算需要填写「从者」")
        if self.kind == "羁绊" and not (self.quest or self.bond_equipment_followup):
            raise ValueError("羁绊计算需要填写「关卡」")
        if self.kind == "周回" and not (self.quest or self.event):
            raise ValueError("周回计算需要填写「关卡」或「活动」")
        return self


class Query(_M):
    version: int = Field(IR_VERSION, alias="版本号")
    target_kind: TargetKind = Field(alias="对象")
    intent: Intent = Field(alias="意图")
    standalone_public: bool = Field(
        False, alias="独立公开查询", description="问题可独立回答，只查公开游戏数据，且无个性化、时间相对词或上下文依赖"
    )
    names: list[str] = Field(
        default_factory=list, alias="名称", description="详情 / 对比的对象名，或按名称检索的关键词"
    )
    conditions: Clause | None = Field(None, alias="条件")
    verify_servant: str | None = Field(
        None,
        alias="核对从者",
        min_length=1,
        description="列出或计数从者时，另外核对点名的一位从者是否满足条件；不缩小列表",
    )
    params: Params = Field(default_factory=Params, alias="参数")
    sort: Sort | None = Field(None, alias="排序")
    limit: int = Field(10, alias="数量", ge=1, le=MAX_LIMIT)
    sections: list[SectionWord] | None = Field(None, alias="输出范围")
    time: TimeFilter | None = Field(None, alias="时间")
    featured: str | None = Field(None, alias="UP从者", description="卡池：按 UP 从者检索")
    event_kind: Literal["活动", "宣传", "全部"] | None = Field(
        None, alias="活动类型", description="活动：默认只列可参与的活动关卡；「宣传」为登录奖励、体力减半等"
    )
    phase: int | None = Field(None, alias="阶段", ge=1, description="关卡阶段；不填取最后一个有敌人明细的阶段")
    recommend: Recommend | None = Field(None, alias="推荐")
    quest_category: str | None = Field(
        None,
        alias="类别",
        description="关卡类别（对象为关卡时）：周回本、自由本、活动本、日常本、种火本、讨伐本、90++、90+、高难等玩家用语",
    )
    calc: Calc | None = Field(None, alias="计算")

    @model_validator(mode="after")
    def _check(self) -> Query:
        if self.recommend and (self.recommend.member_conditions or self.recommend.team_scope):
            if self.intent != "推荐" or self.recommend.goal != "通关":
                raise ValueError("成员条件与队伍范围只用于通关推荐")
        if self.intent == "计算" and self.calc is None:
            raise ValueError("「计算」需要填写「计算」字段")
        if self.calc is not None and self.intent != "计算":
            raise ValueError("「计算」字段只用于「意图：计算」")
        if self.version != IR_VERSION:
            raise ValueError(f"不支持的版本号 {self.version}，当前为 {IR_VERSION}")
        if self.conditions is not None and self.target_kind not in ENTITY_KINDS:
            raise ValueError("只有从者与礼装支持「条件」")
        if self.verify_servant is not None and (self.target_kind != "从者" or self.intent not in ("列表", "计数")):
            raise ValueError("「核对从者」只用于从者列表或计数")
        if self.intent == "详情" and len(self.names) != 1:
            raise ValueError("「详情」需要在「名称」中给出且只给出一个对象")
        if self.intent == "对比" and not 2 <= len(self.names) <= 4:
            raise ValueError("「对比」需要在「名称」中给出 2–4 个对象")
        if self.intent == "对比" and self.target_kind not in ENTITY_KINDS:
            raise ValueError("「对比」只支持从者与礼装")
        if (
            self.intent in ("列表", "计数")
            and self.target_kind in ENTITY_KINDS
            and self.conditions is None
            and not self.params.cn_unreleased
            and self.sort is None
        ):
            raise ValueError(
                "列出从者或礼装时需要至少一个「条件」（或「参数」中「国服未实装」），或给出「排序」（如最新的几个）"
            )
        if self.sort is not None and self.sort.by == "效果数值":
            if self.conditions is None or not self.conditions.effects():
                raise ValueError("按「效果数值」排序时，条件中必须包含效果")
        if self.featured is not None and self.target_kind != "卡池":
            raise ValueError("「UP从者」只用于卡池")
        if self.event_kind is not None and self.target_kind != "活动":
            raise ValueError("「活动类型」只用于活动")
        if self.time is not None and self.target_kind not in ("活动", "卡池"):
            raise ValueError("「时间」只用于活动与卡池")
        return self


# ── 校验错误（给大模型修复用，中文） ─────────────────────────────

_ERROR_TEXT = {
    "missing": "缺少必填字段",
    "extra_forbidden": "不认识的字段（请只使用说明中的字段）",
    "literal_error": "取值不在允许范围内",
    "int_parsing": "应为整数",
    "int_type": "应为整数",
    "float_parsing": "应为数字",
    "bool_parsing": "应为是 / 否（true / false）",
    "string_type": "应为文字",
    "list_type": "应为列表",
    "greater_than_equal": "数值过小",
    "less_than_equal": "数值过大",
    "too_short": "至少需要一项",
    "string_pattern_mismatch": "格式不正确",
    "model_type": "应为对象",
    "value_error": "",
}


_BRANCH_TAGS = ("literal[", "function-", "union[", "list[", "nullable[")
_TYPE_TAGS = {"str", "int", "float", "bool", "EntityRef", "Clause", "EffectCond", "AttrCond", "NPCond"}


def _loc_text(loc: tuple) -> str:
    parts = [str(p) for p in loc if not str(p).startswith(_BRANCH_TAGS) and str(p) not in _TYPE_TAGS]
    return "．".join(parts) or "整体"


def explain_errors(exc: ValidationError) -> list[str]:
    """把校验错误转成中文说明：「位置：原因（允许的取值）」。

    联合类型（如受益者 = 词语或实体引用）会对每个分支各报一条错误；同一位置已有取值类错误时，
    省略「应为对象」类的分支错误，避免误导大模型。
    """
    errors = exc.errors(include_url=False)
    literal_locs = {_loc_text(e["loc"]) for e in errors if e["type"] == "literal_error"}
    lines = []
    for err in errors:
        loc = _loc_text(err["loc"])
        if err["type"] in ("model_type", "model_attributes_type") and loc in literal_locs:
            continue
        ctx = err.get("ctx") or {}
        if err["type"] == "value_error":
            reason = str(ctx.get("error") or err["msg"]).removeprefix("Value error, ")
        else:
            reason = _ERROR_TEXT.get(err["type"]) or "格式不正确"
        expected = ctx.get("expected")
        if expected and err["type"] == "literal_error":
            allowed = expected.replace("'", "").replace(" or ", ", ").split(", ")
            reason += "，允许：" + "、".join(a.strip() for a in allowed if a.strip())
        for bound, word in (("ge", "不小于"), ("le", "不大于")):
            if bound in ctx:
                reason += f"（{word} {ctx[bound]}）"
        lines.append(f"{loc}：{reason}")
    for err in errors:  # 字段写错位置：指出它属于哪个对象
        key = str(err["loc"][-1]) if err["loc"] else ""
        if err["type"] == "extra_forbidden" and key in _FIELD_OWNERS:
            lines.append(f"「{key}」应写在{_FIELD_OWNERS[key]}中，不能写在这里")
    if any(e["type"] == "extra_forbidden" and str(e["loc"][-1]).isascii() for e in errors):
        lines.append(
            "字段名必须使用中文，例如「对象」「意图」「名称」「条件」「效果」「属性」「受益者」，不要使用英文字段名"
        )
    return list(dict.fromkeys(lines))


def _field_owners() -> dict[str, str]:
    places = {
        Params: "「参数」",
        Sort: "「排序」",
        TimeFilter: "「时间」",
        EffectCond: "「效果」条件",
        AttrCond: "「属性」条件",
    }
    owners: dict[str, str] = {}
    for model, place in places.items():
        for name, info in model.model_fields.items():
            owners.setdefault(info.alias or name, place)
    return owners


def parse_query(data: dict | str) -> Query:
    """解析大模型输出（dict 或 JSON 字符串）；失败抛 ValidationError（用 explain_errors 转中文）。"""
    if isinstance(data, str):
        return Query.model_validate_json(data)
    return Query.model_validate(data)


_FIELD_OWNERS = _field_owners()


# ── JSON Schema（结构化输出用；小词表写入枚举） ────────────────


def effect_vocabulary(catalog: EffectCatalog) -> list[str]:
    """效果名词表：精选效果的中文名与别名 + 查询预设（不含原生兜底效果）。"""
    words: list[str] = []
    for eff in catalog.effects.values():
        if eff.native or eff.value_kind == "reference":
            continue
        words.extend([eff.name_zh, *eff.aliases_zh])
        if eff.display_name:
            words.append(eff.display_name)
    words.extend(catalog.presets)
    return sorted({w for w in words if w and (not w.isascii() or w in catalog.presets)})


def class_vocabulary(naming: Naming, class_keys: set[str]) -> list[str]:
    return sorted({n for n in (naming.class_name(k) for k in class_keys) if n})


def query_json_schema(
    catalog: EffectCatalog, naming: Naming, class_keys: set[str], *, with_vocabulary: bool = True
) -> dict:
    """生成 IR 的 JSON Schema。

    with_vocabulary=True 时把效果名、职阶写成枚举（离线校验、MCP 等）；规划节点已在 Prompt 中给出词表，
    传 False 只约束字段结构——结构化输出的 Schema 计入输入 token，重复词表会使每次调用多出数千 token。
    """
    schema = copy.deepcopy(Query.model_json_schema(by_alias=True))
    schema["description"] = (
        "Laplace 查询中间语言（中文字段）。只描述玩家要查什么，不要编造效果名；"
        "实体名写玩家原话，由程序解析，一词多义时程序会追问玩家。"
    )
    if not with_vocabulary:
        return schema
    defs = schema.get("$defs", {})
    eff_name = defs["EffectCond"]["properties"]["名称"]
    eff_name["anyOf"] = [{"type": "string", "enum": effect_vocabulary(catalog)}, {"type": "null"}]
    cls = defs["AttrCond"]["properties"]["职阶"]
    cls["anyOf"] = [{"type": "string", "enum": class_vocabulary(naming, class_keys)}, {"type": "null"}]
    return schema


# ── 字段说明（写进规划 Prompt；由模型定义生成，避免与 Schema 漂移） ─────────


def _type_text(annotation) -> str:
    from typing import get_args, get_origin

    args = get_args(annotation)
    origin = get_origin(annotation)
    if origin is Literal:
        return "「" + "」「".join(map(str, args)) + "」之一"
    if args:
        parts = [_type_text(a) for a in args if a is not type(None)]
        return " 或 ".join(dict.fromkeys(p for p in parts if p))
    names = {str: "文字", int: "整数", float: "数字", bool: "是 / 否"}
    if annotation in names:
        return names[annotation]
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return f"对象（见「{_MODEL_TITLES.get(annotation.__name__, annotation.__name__)}」）"
    return ""


_MODEL_TITLES = {
    "Query": "查询",
    "Clause": "条件",
    "EffectCond": "效果条件",
    "AttrCond": "属性条件",
    "NPCond": "同一宝具条件",
    "EntityRef": "实体引用",
    "Params": "参数",
    "Sort": "排序",
    "TimeFilter": "时间",
    "Recommend": "推荐",
    "MemberCondition": "成员条件",
    "Calc": "计算",
}


def field_guide() -> str:
    """各对象的中文字段、取值与说明（列表形式），供规划 Prompt 使用。"""
    blocks = []
    for model in (
        Query,
        Clause,
        EffectCond,
        AttrCond,
        NPCond,
        EntityRef,
        Params,
        Sort,
        TimeFilter,
        Recommend,
        MemberCondition,
        Calc,
    ):
        lines = [f"【{_MODEL_TITLES[model.__name__]}】"]
        for name, info in model.model_fields.items():
            if model is Query and name == "version":
                continue
            text = f"- {info.alias or name}：{_type_text(info.annotation)}"
            if info.annotation is not None and "list[" in str(info.annotation):
                text += "（列表）"
            if info.description:
                text += f"；{info.description}"
            lines.append(text)
        blocks.append("\n".join(lines))
    return "\n".join(blocks)

"""
Laplace — 链路分类器的结构化输出契约（AGENTS.md §4）。
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ClassifierResponse(BaseModel):
    """Stage 0 分类器输出：判断用户查询应走哪条链路。

    Task 4 Batch A 新增 ``turn_type`` 字段：标识本轮相对上一轮的关系。
    分类器尚未学会输出该字段时默认 ``MAJOR``（全新查询，等价于无多轮），
    业务侧 Batch B 接入时会调整 prompt 显式输出。
    """

    model_config = ConfigDict(extra="ignore")

    pipeline: Literal["A", "B", "C", "FALLBACK"] = Field(
        description=(
            "目标链路：A=从者/礼装结构化查询, B=游戏事实知识问答, "
            "C=攻略/评价/主观推荐, FALLBACK=问候/超出范围（直接走预置模板回复）"
        ),
    )
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description="分类置信度，0.0~1.0。低于阈值时走 fallback",
    )
    turn_type: Literal["MAJOR", "MINOR", "CORRECTION"] = Field(
        default="MAJOR",
        description=(
            "本轮相对上一轮的关系："
            "MAJOR=全新查询（清空多轮状态）；"
            "MINOR=在上一轮结果上追加过滤/切换回复粒度（如「其中弓阶的」「详细说说」）；"
            "CORRECTION=修正上一轮关键参数（如「我说的是Alter版」）。"
            "无多轮上下文时默认为 MAJOR。"
        ),
    )
    fallback_code: Literal["greeting", "out_of_scope"] | None = Field(
        default=None,
        description=(
            "仅当 pipeline=FALLBACK 时使用："
            "greeting=问候/能力咨询（如「你好」「你能做什么」）；"
            "out_of_scope=与 FGO 无关的问题（如「明天天气」「推荐充电器」）。"
            "其他 pipeline 必须保持 null。"
        ),
    )


def classifier_response_json_schema() -> dict:
    """Return the JSON schema for Stage 0 classifier response_format."""
    return ClassifierResponse.model_json_schema()


def parse_classifier_response(content: str | dict) -> dict:
    """Parse and validate a Stage 0 classifier response from LLM.

    可作为 chat_completion 的 response_validator 参数使用。
    """
    import json

    from pydantic import ValidationError

    from server.llm import extract_json_object

    raw = content if isinstance(content, dict) else json.loads(extract_json_object(content))
    try:
        parsed = ClassifierResponse.model_validate(raw)
    except ValidationError as e:
        raise ValueError(f"Classifier response validation failed: {e}") from e
    return parsed.model_dump()


# ============================================================
# Task 4 Batch B：MINOR/CORRECTION delta 抽取 Schema
# ============================================================

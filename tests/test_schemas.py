"""
Schema 单元测试。

测试链路分类器输出（ClassifierResponse）的序列化 / 反序列化与校验。
"""

import json

import pytest

from server.schemas import (
    ClassifierResponse,
    classifier_response_json_schema,
    parse_classifier_response,
)

# ============================================================
# SkillCall 测试
# ============================================================


# ============================================================
# FallbackReason 测试
# ============================================================


# ============================================================
# RoutingResponse 测试
# ============================================================


# ============================================================
# JSON Schema 生成测试
# ============================================================


# ============================================================
# parse_routing_response 测试
# ============================================================


# ============================================================
# RoutingResponse 独立验证测试
# ============================================================


# ============================================================
# Clarification 机制测试
# ============================================================


# ============================================================
# ClassifierResponse 测试（Stage 0 分类器, ADR-024）
# ============================================================


class TestClassifierResponse:
    """Stage 0 分类器 Schema 测试。"""

    def test_basic_creation(self):
        resp = ClassifierResponse(pipeline="A", confidence=0.95)
        assert resp.pipeline == "A"
        assert resp.confidence == 0.95

    def test_all_pipelines(self):
        for pipeline in ("A", "B", "C"):
            resp = ClassifierResponse(pipeline=pipeline, confidence=0.8)
            assert resp.pipeline == pipeline

    def test_confidence_boundary_values(self):
        resp_zero = ClassifierResponse(pipeline="A", confidence=0.0)
        assert resp_zero.confidence == 0.0
        resp_one = ClassifierResponse(pipeline="B", confidence=1.0)
        assert resp_one.confidence == 1.0

    def test_confidence_out_of_range_raises(self):
        with pytest.raises(Exception):
            ClassifierResponse(pipeline="A", confidence=1.5)
        with pytest.raises(Exception):
            ClassifierResponse(pipeline="A", confidence=-0.1)

    def test_invalid_pipeline_raises(self):
        with pytest.raises(Exception):
            ClassifierResponse(pipeline="D", confidence=0.5)

    def test_extra_fields_ignored(self):
        resp = ClassifierResponse(pipeline="C", confidence=0.7, extra_field="ignored")
        assert resp.pipeline == "C"

    def test_serialization_roundtrip(self):
        original = ClassifierResponse(pipeline="B", confidence=0.85)
        dumped = original.model_dump()
        restored = ClassifierResponse.model_validate(dumped)
        assert restored.pipeline == "B"
        assert restored.confidence == 0.85

    def test_from_json_string(self):

        data = json.loads('{"pipeline": "A", "confidence": 0.92}')
        resp = ClassifierResponse.model_validate(data)
        assert resp.pipeline == "A"
        assert resp.confidence == 0.92


class TestClassifierJsonSchema:
    """Stage 0 分类器 JSON Schema 测试。"""

    def test_schema_has_required_fields(self):
        schema = classifier_response_json_schema()
        props = schema.get("properties", {})
        assert "pipeline" in props
        assert "confidence" in props

    def test_pipeline_enum_values(self):
        schema = classifier_response_json_schema()
        pipeline_prop = schema["properties"]["pipeline"]
        # ADR-032：FALLBACK 链路加入 Stage 0 输出枚举
        assert set(pipeline_prop.get("enum", [])) == {"A", "B", "C", "FALLBACK"}

    def test_fallback_code_enum_values(self):
        """ADR-032：fallback_code 字段的合法枚举为 greeting / out_of_scope / null。"""
        schema = classifier_response_json_schema()
        props = schema["properties"]
        assert "fallback_code" in props
        # Pydantic 把 Optional[Literal[...]] 表示为 anyOf；提取 enum 值
        prop = props["fallback_code"]
        enum_values: set[str] = set()
        for branch in prop.get("anyOf", []):
            enum_values.update(branch.get("enum", []) or [])
        assert {"greeting", "out_of_scope"}.issubset(enum_values)


class TestParseClassifierResponse:
    """Stage 0 分类器解析函数测试。"""

    def test_parse_valid_json_string(self):
        result = parse_classifier_response('{"pipeline": "A", "confidence": 0.95}')
        assert result["pipeline"] == "A"
        assert result["confidence"] == 0.95

    def test_parse_dict_input(self):
        result = parse_classifier_response({"pipeline": "B", "confidence": 0.8})
        assert result["pipeline"] == "B"

    def test_parse_with_fenced_json(self):
        content = '```json\n{"pipeline": "C", "confidence": 0.7}\n```'
        result = parse_classifier_response(content)
        assert result["pipeline"] == "C"

    def test_parse_invalid_json_raises(self):
        with pytest.raises(ValueError):
            parse_classifier_response("not json")

    def test_parse_invalid_schema_raises(self):
        with pytest.raises(ValueError):
            parse_classifier_response('{"pipeline": "X", "confidence": 0.5}')

    def test_parse_missing_field_raises(self):
        with pytest.raises(ValueError):
            parse_classifier_response('{"pipeline": "A"}')


# ============================================================
# 执行层 Clarification 测试
# ============================================================

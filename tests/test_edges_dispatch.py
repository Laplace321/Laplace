"""条件边路由（v1.0：数据问题只走查询中间语言）。"""

from __future__ import annotations

from server.edges import after_classify, after_query_ir, after_share_link
from server.graph.state import PipelineState


def _state(pipeline: str = "A", confidence: float = 0.9, message: str = "千子村正") -> PipelineState:
    s = PipelineState(user_message=message, trace_id="t")
    s.classified_pipeline = pipeline
    s.classifier_confidence = confidence
    return s


def test_data_questions_go_to_query_ir_even_with_low_confidence():
    """低置信度也交给规划器（听不懂会请玩家换个说法），不再走已下线的 agent 兜底。"""
    for p, c in (("A", 0.9), ("B", 0.9), ("A", 0.3), ("B", 0.3)):
        assert after_classify(_state(p, c)) == "query_ir"


def test_guide_and_fallback_routes():
    assert after_classify(_state("C")) == "guide"
    s = _state("FALLBACK")
    s.extras["fallback_code"] = "out_of_scope"
    assert after_classify(s) == "template_fallback"
    assert s.extras["routing_result"]["fallback"]["code"] == "out_of_scope"


def test_share_link_wins_over_classification():
    s = _state("C", message="帮我看看 https://chaldea.center/laplace/share?data=GH4sIA")
    assert after_classify(s) == "share_link"


def test_bail_out_dispatch():
    s = _state()
    assert after_query_ir(s) == "generate"
    s.extras["bail_out"] = "clarification"
    assert after_query_ir(s) == "clarify"
    s2 = _state()
    s2.extras["bail_out"] = "routing_failed"  # 事实库不可用 / 模型服务全部失败
    assert after_share_link(s2) == "template_fallback"
    assert s2.extras["routing_result"]["fallback"]["code"] == "unavailable"

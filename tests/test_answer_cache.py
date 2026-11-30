from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from server import answer_cache, pipeline
from server.gamedata.ir_exec import Outcome
from server.graph.checkpointer import InMemoryCheckpointer
from server.graph.session import SessionStore
from server.graph.state import PipelineState
from server.nodes import classify, query_ir


@pytest.fixture
def cache_files(tmp_path, monkeypatch):
    cn, jp, teams = (tmp_path / name for name in ("CN", "JP", "teams"))
    for path in (cn, jp, teams):
        path.write_text("original")
    monkeypatch.setattr(answer_cache, "query_data_files", lambda: (cn, jp, teams))
    monkeypatch.setattr(answer_cache, "_entries", answer_cache.OrderedDict())
    monkeypatch.delenv("LAPLACE_USERDATA_IMPORT", raising=False)
    return cn, jp, teams


@pytest.mark.asyncio
async def test_public_answer_hit_across_endpoints_with_new_snapshot(cache_files, monkeypatch):
    store = SessionStore(InMemoryCheckpointer())
    monkeypatch.setattr(pipeline, "_SESSION_STORE", store)
    classifier = AsyncMock(side_effect=lambda **kwargs: {"pipeline": "A", "turn_type": "MAJOR", "confidence": 0.99})
    monkeypatch.setattr(classify, "chat_completion", classifier)
    monkeypatch.setattr(query_ir, "get_query_context", object)
    ir = {"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", "关卡": "术阶戴冠战"}, "独立公开查询": True}
    display = {"类型": "共享队伍", "结论": "共有 30 支共享队伍", "匹配队伍数": 30}
    reference = {"region": "CN", "matched": ["private"], "shown": ["private"]}
    plan = AsyncMock(return_value=(ir, Outcome("结果", display, display=display, reference=reference), []))
    monkeypatch.setattr(query_ir, "_plan", plan)

    question = "术阶戴冠战组队攻略"
    first = await pipeline.handle_skill_mode(question, "cold", session_id="original")
    assert first.display == display and first.model != "cache"
    events = [part async for part in pipeline.stream_chat_events(question, session_id="new")]
    done = json.loads(events[-1].splitlines()[1].removeprefix("data: "))
    assert done["model"] == "cache" and done["traceId"] != "cold"
    assert any(item.startswith("event: result") for item in events)
    assert "private" not in "".join(events)
    assert store.load_prev_turn("new").query["result_reference"] == reference
    assert plan.await_count == 1 and classifier.await_count == 1

    same_thread = await pipeline.handle_skill_mode(question, "same", session_id="new")
    assert same_thread.model != "cache"
    confirmation = await pipeline.handle_skill_mode(question, "confirmed", confirmation_context="确认")
    assert confirmation.model != "cache"
    assert plan.await_count == 3

    cache_files[2].write_text("new shared-team dataset")
    refreshed = await pipeline.handle_skill_mode(question, "updated", session_id="updated")
    assert refreshed.model != "cache" and plan.await_count == 4


def test_cache_invalidates_on_both_regions_and_expiry(cache_files, monkeypatch):
    state = PipelineState(user_message="  千子村正的技能  ")
    now = [10.0]
    monkeypatch.setattr(answer_cache.time, "monotonic", lambda: now[0])
    key = answer_cache.request_key(state)
    answer = answer_cache.CachedAnswer("公开详情", 1, {}, None, None, "", False)
    answer_cache.put(key, answer)
    assert answer_cache.request_key(PipelineState(user_message=state.user_message.strip())) == key
    assert answer_cache.get(key) == answer
    for data in cache_files[:2]:
        previous = answer_cache.request_key(state)
        data.write_text("new")
        assert answer_cache.request_key(state) != previous
    latest = answer_cache.request_key(state)
    assert answer_cache.get(latest) is None
    answer_cache.put(latest, answer)
    now[0] += answer_cache._TTL_SECONDS
    assert answer_cache.get(latest) is None
    monkeypatch.setenv("LAPLACE_USERDATA_IMPORT", "true")
    assert answer_cache.request_key(state) is None


def test_cache_eligibility_skips_personal_time_and_missing_results():
    detail = {"对象": "从者", "意图": "详情", "独立公开查询": True}
    assert answer_cache.is_eligible(detail, {}, shared_summary=False)
    assert not answer_cache.is_eligible(detail, {"总数": 0}, shared_summary=False)
    assert not answer_cache.is_eligible(detail | {"独立公开查询": False}, {}, shared_summary=False)
    assert not answer_cache.is_eligible(detail | {"时间": {"进行中": True}}, {}, shared_summary=False)
    rec = {"目标": "通关", "必须使用": ["千子村正"]}
    assert not answer_cache.is_eligible(detail | {"推荐": rec}, {}, shared_summary=True)

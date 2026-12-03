import pytest

from server.gamedata.quality_eval import _baseline_issues, _replay, check_turn


def team(*members, evidence=()):
    return {"编队": list(members), "匹配依据": list(evidence)}


def member(name, support=False):
    return {"从者": name, **({"来源": "助战"} if support else {})}


def test_regressions_are_detected_independently_of_text():
    aesc = member("雨之魔女梣")
    support = member("雨之魔女梣", True)
    matching = team(support, evidence=["自备辅助：梅林"])
    spec = {"borrow": "雨之魔女梣"}
    assert check_turn(spec, {"推荐编队": [matching]}, "借一名水梣") == []
    assert check_turn(spec, {"推荐编队": [team(aesc, support)]}, "借一名水梣")
    assert check_turn({"named": "出云阿国"}, {"推荐编队": [matching]}, "出云阿国")
    assert check_turn({"named": "出云阿国"}, {"结论": "出云阿国无共享队伍"}, "她打不过")
    bad = team(evidence=["满足优先使用 · 自备卡斯特"])
    assert check_turn({"avoid": "卡斯特"}, {"推荐编队": [bad]}, "尽量回避自备卡斯特")


def test_baseline_refuses_different_data_and_incomplete_replay():
    params = dict(fixtures="fixed", inputs={"db": "1"}, providers=[], cases=["QA-14"], repeat=1)
    baseline = params | {"profile": "live", "results": [{"status": "pass"}]}
    assert _baseline_issues(params, baseline) == []
    assert _baseline_issues(params | {"inputs": {"db": "2"}}, baseline)
    assert _baseline_issues(params, baseline | {"results": [{"status": "invalid"}]})


@pytest.mark.asyncio
async def test_multiturn_selects_current_option_and_preserves_session(monkeypatch):
    requests = []

    async def turn(client, params):
        requests.append(dict(params))
        done = {"traceId": "test", "model": "fake"}
        if len(requests) == 1:
            return {"done": done, "clarification": {"options": [{"label": "卡斯特（术阶）", "id": "pick-1"}]}}, "", 0, 0
        return {"done": done, "result": {"类型": "从者"}}, "卡斯特", 0, 0

    monkeypatch.setattr("server.gamedata.quality_eval._turn", turn)
    cases = [{"id": "pick", "turns": [{"message": "卡斯特", "choose": "术阶"}, {"text": ["卡斯特"]}]}]
    rows = await _replay(None, cases, 1, None)
    assert [r["status"] for r in rows] == ["pass", "pass"]
    assert requests[1] == requests[0] | {"confirmation_id": "pick-1"}

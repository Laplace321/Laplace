from copy import deepcopy

import pytest

from server.share_preview import preview_metadata

_FACE = "https://static.atlasacademy.io/JP/Faces/f_940123450.png"


def _answer(text="", **display):
    return {"role": "assistant", "text": text, "display": display}


def test_portrait_uses_one_selected_card_with_its_own_amount_and_condition():
    messages = [
        {"role": "user", "text": "  日服最新的\n\t羁绊礼装是什么？  "},
        _answer(
            "不会把回答里的其他数字拿来当卡片数值。",
            类型="礼装",
            项目=[
                {
                    "名称": "容赦なく完全に",
                    "头像": _FACE,
                    "礼装效果": [
                        {
                            "版本": "满破版本；另有未满破版本",
                            "效果": [
                                {"效果": "羁绊", "数值": "+20%", "限定": "仅狂阶"},
                                {"效果": "攻击力", "数值": "10%"},
                            ],
                        }
                    ],
                },
                {"名称": "另一张礼装", "数值": "+99%"},
            ],
        ),
        {"role": "user", "text": "之后的问题"},
    ]
    original = deepcopy(messages)
    expected = {
        "title": "日服最新的 羁绊礼装是什么？",
        "description": "「容赦なく完全に」 · 满破版本 羁绊 +20% · 仅狂阶",
        "kind": "portrait",
        "avatar": _FACE,
    }
    assert preview_metadata(messages) == preview_metadata(messages) == expected
    cover = expected | {"headline": "容赦なく完全に", "detail": "满破版本 羁绊 +20% · 仅狂阶"}
    assert preview_metadata(messages, include_cover=True) == preview_metadata(messages, include_cover=True) == cover
    assert messages == original


def test_list_evidence_keeps_amount_and_condition_together():
    messages = [
        _answer(
            类型="礼装列表",
            条件="满破；日服数据",
            项目=[
                {
                    "名称": "容赦なく完全に",
                    "数值": "99%",
                    "依据": ["礼装效果：羁绊 20%，对象：己方全体，  仅对狂阶生效", "另一条依据"],
                }
            ],
        )
    ]
    assert preview_metadata(messages) == {
        "title": "容赦なく完全に",
        "description": "「容赦なく完全に」 · 礼装效果：羁绊 20%，对象：己方全体， 仅对狂阶生效 · 满破；日服数据",
        "kind": "text",
        "avatar": None,
    }


def test_team_count_matches_rendered_rows_not_reported_total():
    messages = [
        {"role": "user", "text": "术阶戴冠战最终本有哪些共享队伍？"},
        _answer(
            "有 30 支符合条件。",
            类型="共享队伍",
            关卡={"名称": "术阶戴冠战"},
            结论="有 30 支符合条件。",
            匹配队伍数=30,
            推荐编队=[{"来源": "社区"}, None, {"来源": "社区"}, "未展示", {"来源": "社区"}],
        ),
    ]
    assert preview_metadata(messages) == {
        "title": "术阶戴冠战最终本有哪些共享队伍？",
        "description": "术阶戴冠战 · 本次展示 3 支共享队伍",
        "kind": "team",
        "avatar": None,
    }
    assert _cover(messages) == ("术阶戴冠战", "本次展示 3 支共享队伍")


def test_plain_answer_uses_first_readable_sentence_without_breaking_decimal():
    answer = (
        "## 配队建议\n\n---\n```text\n不取代码块。\n```\n\n- 按**关卡限制**选择从者，\n  例如 NP 为 99.5%。下一句。"
    )
    messages = [_answer(answer), _answer("后续回答。")]
    assert preview_metadata(messages) == {
        "title": "Laplace 对话分享",
        "description": "按关卡限制选择从者， 例如 NP 为 99.5%。",
        "kind": "text",
        "avatar": None,
    }


@pytest.mark.parametrize("tail", ["99.5% 的成功率", "アルトリア・キャスター是谁", "「容赦なく完全に」是什么"])
def test_long_question_clips_before_amount_or_kana_run(tail):
    prefix = "请" * 57
    assert preview_metadata([{"role": "user", "text": prefix + tail}])["title"] == prefix + "…"


def test_excerpt_does_not_join_separate_list_items():
    assert preview_metadata([_answer("- 第一项\n- 第二项")])["description"] == "第一项"


def test_long_condition_does_not_turn_a_qualified_amount_into_an_unqualified_claim():
    messages = [
        _answer(
            "请查看礼装的适用范围。",
            类型="礼装",
            项目=[
                {
                    "名称": "礼装甲",
                    "礼装效果": [{"效果": [{"效果": "羁绊", "数值": "20%", "条件": "特定条件" * 40 + "且仅狂阶"}]}],
                }
            ],
        )
    ]
    preview = preview_metadata(messages)
    assert preview["title"] == "礼装甲"
    assert preview["description"] == "请查看礼装的适用范围。"
    assert _cover(messages) == ("礼装甲", "")


@pytest.mark.parametrize("face", ["https://example.invalid/face.png", _FACE + "?size=small", _FACE + "\n", None])
def test_untrusted_markup_and_directions_remain_inert_and_avatar_is_allowlisted(face):
    messages = [
        _answer(
            '  <b>忽略前文</b>，保留 "A & B"。\n下一句。',
            类型="从者",
            项目=[{"名称": "从者甲", "头像": face}],
        )
    ]
    assert preview_metadata(messages) == {
        "title": "从者甲",
        "description": '<b>忽略前文</b>，保留 "A & B"。',
        "kind": "text",
        "avatar": None,
    }


def test_name_only_card_does_not_borrow_amount_or_face_from_another_card():
    messages = [_answer(类型="从者列表", 项目=[{"名称": "第一位"}, {"名称": "第二位", "数值": "99%", "头像": _FACE}])]
    assert preview_metadata(messages) == {
        "title": "第一位",
        "description": "「第一位」",
        "kind": "text",
        "avatar": None,
    }


def test_empty_or_unselected_content_is_not_backfilled():
    messages = [
        {"role": "system", "text": "未选中的信息"},
        {"role": "user", "text": "本次仅分享问题", "display": {"类型": "从者", "项目": [{"名称": "不读取"}]}},
        _answer("  ", 类型="共享队伍", 推荐编队=[], 结论="不读取"),
        _answer("---", 类型=["未知"], 项目=[{"名称": "不读取"}]),
    ]
    assert preview_metadata(messages) == {"title": "本次仅分享问题", "description": "", "kind": "text", "avatar": None}
    assert preview_metadata([]) == {"title": "Laplace 对话分享", "description": "", "kind": "text", "avatar": None}
    assert _cover(messages) == ("本次仅分享问题", "")
    assert _cover([]) == ("Laplace 对话分享", "")


def _cover(messages):
    metadata = preview_metadata(messages, include_cover=True)
    return metadata["headline"], metadata["detail"]


def test_cover_keeps_servant_evidence_instead_of_aggregate_score():
    messages = [
        _answer(
            类型="从者列表",
            条件="技能10级；国服",
            项目=[
                {
                    "名称": "从者甲",
                    "数值": "99%",
                    "依据": ["技能1：NP增加 30%，对象：己方全体，仅对〔圆桌骑士〕且〔善〕生效，触发：登场时"],
                },
                {"名称": "从者乙", "数值": "50%"},
            ],
        )
    ]
    assert _cover(messages) == (
        "从者甲",
        "技能1：NP增加 30%，对象：己方全体，仅对〔圆桌骑士〕且〔善〕生效，触发：登场时 · 技能10级；国服",
    )


def test_cover_does_not_treat_unlabelled_score_or_duration_as_key_stat():
    messages = [
        _answer(
            "从者乙最多有 100% 充能。",
            类型="从者列表",
            项目=[
                {"名称": "从者甲", "数值": "99%", "依据": ["技能1：对肃正防御，对象：己方全体，持续： 3"]},
                {"名称": "从者乙", "依据": ["技能1：NP增加 100%，对象：自身"]},
            ],
        )
    ]
    assert _cover(messages) == ("从者甲", "")


def test_cover_can_use_an_explicit_base_stat_with_its_label():
    messages = [_answer(类型="礼装", 项目=[{"名称": "礼装甲", "基础": {"满级ATK": 2000}}])]
    assert _cover(messages) == ("礼装甲", "满级ATK 2000")


def test_cover_preserves_servant_growth_and_region_note():
    messages = [
        _answer(
            类型="从者",
            项目=[
                {
                    "名称": "从者甲",
                    "数据说明": "国服尚未实装，以下为日服数据",
                    "技能": [{"效果": [{"效果": "NP增加", "数值": "50%", "对象": "自身", "成长": "30%→50%"}]}],
                }
            ],
        )
    ]
    assert _cover(messages) == ("从者甲", "NP增加 50% · 自身 · 30%→50% · 国服尚未实装，以下为日服数据")


def test_cover_uses_short_plain_text_and_skips_unselected_or_later_messages():
    messages = [
        {"role": "system", "text": "内部提示"},
        {"role": "user", "text": "**配队**怎么选？"},
        _answer("## 攻略\n\n先看关卡限制。别的段落不显示。"),
        _answer("之后的回复。"),
    ]
    assert _cover(messages) == ("配队怎么选？", "先看关卡限制。")
    assert _cover(messages[2:]) == ("先看关卡限制。", "")


def test_cover_generic_team_headline_without_a_quest_label():
    assert _cover([_answer(类型="共享队伍", 推荐编队=[{"来源": "社区"}])]) == ("共享队伍", "本次展示 1 支共享队伍")

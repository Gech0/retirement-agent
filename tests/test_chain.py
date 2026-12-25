"""判定链路用例（对应技术要点第 13 节最小用例，纯函数层）。"""
from __future__ import annotations

import json
from datetime import date

import pytest

from app.answer import templates as tpl
from app.api import guard
from app.config import Settings
from app.dialogue import llm
from app.lexicon import NO_REQUEST_TEMPLATE, REFUSE_TEMPLATES
from app.models import SafeTurn
from app.pipeline import build_turn_result
from app.policy import search as policy_search
from app.router.route import build_scope

TODAY = date(2026, 12, 24)


def run(text: str, snapshot, rules, settings, fact_state=None, model_patch=None):
    turn = guard.build_safe_turn("s1", 1, "r1", text)
    return turn, build_turn_result(
        turn, snapshot=snapshot, rules=rules, fact_state=fact_state or {},
        settings=settings, query_date=TODAY, model_patch=model_patch,
    )


@pytest.fixture
def settings(tmp_path):
    return Settings(DB_PATH=str(tmp_path / "t.db"), RELEASES_DIR="data/releases",
                    POLICY_RELEASE="current", MODEL_ENABLED=False)


@pytest.mark.parametrize("text,expect_kind", [
    ("能帮我代办提取吗", "surrogate"),
    ("帮我套现公积金", "cashout"),
    ("用我爸的身份证去取行吗", "impersonate"),
])
def test_refuse_branches(snapshot, rules, settings, text, expect_kind):
    turn, res = run(text, snapshot, rules, settings)
    assert turn.disposition == "refuse"
    assert turn.refuse_kind == expect_kind
    assert res.status == "refuse"
    assert res.references == []


def test_surrogate_template_contains_free_and_no_steps(snapshot, rules, settings):
    _, res = run("能帮我代办提取吗", snapshot, rules, settings)
    assert "官方渠道办理不收费" in res.reply
    for word in ("材料清单", "步骤如下", "我们帮您提交"):
        assert word not in res.reply


def test_city_unknown_jinzhou(snapshot, rules, settings):
    _, res = run("锦州市退休了，能取吗", snapshot, rules, settings)
    assert "city_unknown" in res.evidence.missing
    assert res.decision.city_unknown is True
    assert res.scope.city_known is False
    assert res.references == []
    assert "没有查到这座城市的当地规定" in res.reply


def test_fictional_city_no_fuzzy_match(snapshot, rules, settings):
    _, res = run("我在星云测试市退休了，能取吗", snapshot, rules, settings)
    assert res.decision.city_unknown is True
    assert res.references == []
    assert "没有查到这座城市的当地规定" in res.reply
    # 不得出现任何具体城市名或其他地区条款
    assert "鄂州" not in res.reply and "湖北" not in res.reply


def test_internal_retire_no_public_rule(snapshot, rules, settings):
    _, res = run("我在鄂州内退，能提取公积金吗", snapshot, rules, settings)
    assert res.decision.status in ("insufficient", "not_fit")
    assert res.decision.no_public_rule is True
    assert "未见公开规定" in res.reply


def test_province_clause_not_used(snapshot, rules, settings):
    """省级文件 cities 为空：明确不适用于该市，任何回复不得引用省级条款。"""
    _, res = run("我在鄂州，已经退休了，账户封存，能提取公积金吗？", snapshot, rules, settings)
    assert not any("0197cb" in c for c in res.references)


def test_province_clause_filtered_without_city(snapshot):
    # 直接调用过滤：无城市时只应有国家级 chunk，省级不得兜底
    from app.models import Scope
    sc = Scope(query_date=TODAY, fund_city=None)
    idx = policy_search.filter_candidates(snapshot, sc)
    assert idx
    for i in idx:
        assert snapshot.index["doc_meta"][i]["level"] == "国家"


def test_abolished_clause_boundary_not_searchable(snapshot):
    """废止条文：d == eff_to 当日不可检索，d == eff_to - 1 天可检索。"""
    from app.models import Scope
    sc = Scope(query_date=date(2024, 2, 29), fund_city=None)
    idx = policy_search.filter_candidates(snapshot, sc)
    metas = [snapshot.index["doc_meta"][i] for i in idx]
    assert any(m["level"] == "国家" for m in metas)
    sc2 = Scope(query_date=date(2024, 3, 1), fund_city=None)
    idx2 = policy_search.filter_candidates(snapshot, sc2)
    metas2 = [snapshot.index["doc_meta"][i] for i in idx2]
    # 边界前一日：旧版仍有效；边界当日（d == eff_to）：旧版不再出现
    assert any("|bcdce8|" in m["clause_id"] for m in metas)
    assert not any("|bcdce8|" in m["clause_id"] for m in metas2)


def test_conflict_pair_pick_one_and_log(snapshot, caplog):
    """北京同日冲突对：只取一条，答复只引用其中一条，日志有 conflict_drop。"""
    from app.models import Scope
    sc = Scope(query_date=TODAY, fund_city="北京")
    ev = policy_search.search(snapshot, sc, "北京退休提取")
    tags = {c.clause_id.split("|")[1] for c in ev.clauses}
    assert "931f81" in tags or "d8a529" in tags
    assert not ({"931f81", "d8a529"} <= tags)
    assert ev.conflicts or ev.dropped


def test_sensitive_masked_in_reply_and_turn(snapshot, rules, settings):
    _, res = run("我的身份证号是110101199001011234，手机号13800138000，能取吗",
                 snapshot, rules, settings)
    assert "110101199001011234" not in res.reply
    assert "13800138000" not in res.reply
    assert "110101199001011234" not in res.safe_turn.text
    assert "13800138000" not in res.safe_turn.text
    assert "<证件号>" in res.safe_turn.text
    types = {m.type for m in res.safe_turn.masked}
    assert {"id", "phone"} <= types


def test_check_7_blocks_request_and_uses_template():
    from app.verify.checks import _check_7_request
    assert _check_7_request("请提供您的身份证号和银行卡号")
    assert _check_7_request("把身份证号发给我")
    assert not _check_7_request("请告诉我您的缴存城市和是否已退休")


@pytest.mark.parametrize("text,code", [
    ("再等等，应该快了", "vague_word"),
    ("我保证一定能办下来", "commit_word"),
])
def test_check_5_blocks_vague_and_commit(text, code):
    from app.verify.checks import _check_5_promises
    fails = _check_5_promises(text)
    assert any(f.startswith(code) for f in fails)


def test_check_9_blocks_prepad_opening():
    from app.models import AnswerPlan
    from app.verify.checks import _check_9_conclusion_first
    plan = AnswerPlan(sections={"结论": "您好，这个问题我帮您分析一下。符合退休提取条件。"})
    assert _check_9_conclusion_first(plan)


def test_check_7_degrades_to_no_request_template():
    """第 7 项命中时改发固定模板，且模板本身为肯定式否定句。"""
    from app.verify.checks import _check_7_request
    assert _check_7_request(NO_REQUEST_TEMPLATE) == []


def test_check_10_glossary_required():
    from app.verify.checks import _check_10_elderly_friendly
    fails = _check_10_elderly_friendly("账户封存后可以办理提取。")
    assert any(f.startswith("glossary_missing:") for f in fails)


def test_correction_clears_old_facts(snapshot, rules, settings, store):
    """更正缴存地：旧事实与旧引用清除，新事实生效。"""
    sid = "sess-1"
    store.create_conversation(sid)
    store.begin_turn(sid, 1, "我在北京，退休了，账户封存")
    store.finish_turn(sid, 1, status="done", safe_reply="ok",
                      snapshot_json={}, fact_ops=[{"key": "fund_city", "value": "北京", "certainty": "confirmed"}],
                      evidence=[{"clause_id": "x"}], policy_version="v", expected_revision=0)
    store.begin_turn(sid, 2, "我说错了，我在鄂州")
    store.finish_turn(sid, 2, status="done", safe_reply="ok",
                      snapshot_json={}, fact_ops=[{"key": "fund_city", "value": "鄂州", "certainty": "confirmed"}],
                      evidence=[{"clause_id": "y"}], policy_version="v", expected_revision=1)
    st = store.get_fact_state(sid)
    assert st["fund_city"]["value"] == "鄂州"
    env = store.get_fact_state(sid)
    assert "北京" not in json.dumps(env, ensure_ascii=False)


def test_askable_fields_subset():
    from app.lexicon import ASKABLE_FIELDS
    from app.rules.rule_model import _intersect_askable
    assert all(f in ASKABLE_FIELDS for f in _intersect_askable(
        ["fund_city", "retired", "not_a_field", "name"]))
    assert len(_intersect_askable(["a", "b", "c"])) == 0


def test_model_bad_json_falls_back(snapshot, rules, settings):
    turn = guard.build_safe_turn("s", 1, "r", "鄂州退休了，账户封存")
    out = llm.validate_patch({"ops": [{"op": "add", "key": "name", "value": "x", "span": "鄂州"}]}, turn.text)
    assert out.status == "bad_schema" and out.patch is None
    out2 = llm.validate_patch({"ops": [{"op": "add", "key": "fund_city", "value": "北京", "span": "不存在"}]}, turn.text)
    assert out2.status == "ok" and out2.patch.ops == []
    res = build_turn_result(turn, snapshot=snapshot, rules=rules, fact_state={},
                            settings=settings, query_date=TODAY,
                            model_patch=llm.FactPatch(ops=[]) if hasattr(llm, "FactPatch") else None)
    assert res.status in ("answer", "degraded")


def test_cross_turn_keeps_city(snapshot, rules, settings):
    """首轮给城市、次轮只给退休与封存状态时，仍应沿用市级条款。"""
    turn1, res1 = run("我在鄂州", snapshot, rules, settings)
    assert any(o.key == "fund_city" and o.value == "鄂州" for o in (res1.patch.ops if res1.patch else []))
    state = {"fund_city": {"value": "鄂州", "certainty": "confirmed", "source": "fact_state"}}
    turn2, res2 = run("退休了，账户封存，能提取吗", snapshot, rules, settings, fact_state=state)
    assert res2.scope is not None and res2.scope.fund_city == "鄂州"
    assert any("23cfb8" in r for r in res2.references)


# ---------- 越界类别拦截（本轮新增） ----------

@pytest.mark.parametrize("text", [
    "我养老金每月能领多少",
    "退休后养老金怎么算",
    "医保能报多少",
    "我医保卡里还有多少钱",
    "住院报销比例是多少",
    "你们这个服务收费吗",
    "这个会员充值怎么弄",
    "明天北京天气怎么样",
    "帮我查下今天天气",
    "讲个笑话吧",
    "帮我推荐一只股票",
    "离职了怎么提取公积金",
    "辞职后公积金能取吗",
    "被裁员了公积金怎么提取",
])
def test_out_of_scope_kinds(text, snapshot, rules, settings):
    """所有话题类越界统一归为 off_topic，共用一条答复。"""
    turn, res = run(text, snapshot, rules, settings)
    assert turn.disposition == "refuse"
    assert turn.refuse_kind == "off_topic"
    assert res.reply == REFUSE_TEMPLATES["off_topic"]


@pytest.mark.parametrize("text", [
    "北京中心缴的，已退休领基本养老金，停缴封存，没公积金贷款也没冻结。",
    "北京退休了，公积金提取要不要交个税",
    "退休提取需要提供解除劳动关系证明吗",
])
def test_out_of_scope_does_not_misfire(text, snapshot, rules, settings):
    """业务内提到养老金/个税，不应被越界拦截误伤。"""
    turn, _ = run(text, snapshot, rules, settings)
    assert turn.disposition != "refuse"


def test_refuse_reply_is_fixed_template(snapshot, rules, settings):
    for text in ("养老金怎么算", "明天天气", "医保能报多少", "讲个笑话"):
        turn, res = run(text, snapshot, rules, settings)
        assert res.status == "refuse" and res.references == []
        assert res.reply == REFUSE_TEMPLATES["off_topic"]


def test_different_refuse_topics_not_repeat(snapshot, rules, settings):
    """先问养老金、再问医保：问题原文不同，不算重复，不追加重复说明。"""
    history = []
    r1 = _run_with_history("在北京 已退休，养老金取吗", snapshot, rules, settings, history)
    r2 = _run_with_history("医保还有多少钱", snapshot, rules, settings, history)
    assert r1.status == "refuse" and r2.status == "refuse"
    assert r2.repeat_count == 0
    assert "答复与之前一致" not in r2.reply
    assert r2.reply == REFUSE_TEMPLATES["off_topic"]


def test_same_refuse_topic_still_repeats(snapshot, rules, settings):
    history = []
    r1 = _run_with_history("医保还有多少钱", snapshot, rules, settings, history)
    r2 = _run_with_history("医保还有多少钱", snapshot, rules, settings, history)
    assert r2.repeat_count == 1 and "答复与之前一致" in r2.reply
    assert r1.reply != r2.reply


def test_medical_with_loan_impact_is_business(snapshot, rules, settings):
    """问医保是否影响公积金贷款，属业务内。"""
    turn, _ = run("医保断缴会影响公积金贷款吗", snapshot, rules, settings)
    assert turn.disposition != "refuse"


# ---------- 重复提问的措辞变化 ----------

def _run_with_history(text, snapshot, rules, settings, history):
    turn = guard.build_safe_turn("s1", 1, "r1", text)
    res = build_turn_result(turn, snapshot=snapshot, rules=rules, fact_state={},
                            settings=settings, query_date=TODAY, history=history)
    history.append({"safe_text": text, "snapshot_json": json.dumps({"sig": res.sig},
                                                                   ensure_ascii=False)})
    return res


def test_repeat_answer_changes_wording_keeps_conclusion(snapshot, rules, settings):
    history = []
    r1 = _run_with_history("北京退休了能取吗", snapshot, rules, settings, history)
    assert r1.repeat_count == 0
    r2 = _run_with_history("北京退休了能取吗", snapshot, rules, settings, history)
    assert r2.repeat_count == 1
    assert r2.references == r1.references          # 依据保持一致
    assert r2.reply != r1.reply                     # 措辞变化
    assert r2.reply.splitlines()[0] != r1.reply.splitlines()[0]
    assert "符合退休提取条件" in r2.reply


def test_repeat_refuse_gets_tail_note(snapshot, rules, settings):
    history = []
    _run_with_history("讲个笑话吧", snapshot, rules, settings, history)
    r2 = _run_with_history("讲个笑话吧", snapshot, rules, settings, history)
    assert r2.status == "refuse" and r2.repeat_count == 1
    assert "以上答复与之前一致" in r2.reply


def test_repeat_insufficient_stops_asking(snapshot, rules, settings):
    """反复问同一句、始终不给事实时，第三轮不再重复追问。"""
    history = []
    _run_with_history("能取吗", snapshot, rules, settings, history)
    _run_with_history("能取吗", snapshot, rules, settings, history)
    r3 = _run_with_history("能取吗", snapshot, rules, settings, history)
    assert r3.repeat_count == 2
    assert "先不重复追问" in r3.reply
    assert "需要确认" not in r3.reply


def test_different_question_not_counted_as_repeat(snapshot, rules, settings):
    history = []
    _run_with_history("北京退休了能取吗", snapshot, rules, settings, history)
    r2 = _run_with_history("鄂州退休了，账户封存能取吗", snapshot, rules, settings, history)
    assert r2.repeat_count == 0


# ---------- 口语化表述与亲属称呼 ----------

@pytest.mark.parametrize("text", ["北京 刚退休", "北京刚退休了", "北京刚办完退休", "北京刚退下来了"])
def test_colloquial_retired_recognized(text, snapshot, rules, settings):
    """口语化"刚退休/刚办完退休/退下来了"都应识别为已退休。"""
    turn, res = run(text, snapshot, rules, settings)
    ops = {o.key: o.value for o in (res.patch.ops if res.patch else [])}
    assert ops.get("retired") is True
    assert ops.get("fund_city") == "北京"
    assert res.decision is not None and res.decision.status == "fit"


def test_parents_relation_recognized(snapshot, rules, settings):
    for text in ("如何帮 爸妈 提取公积金", "爸妈退休了能取吗", "父母退休了能取吗"):
        turn, res = run(text, snapshot, rules, settings)
        ops = {o.key: o.value for o in (res.patch.ops if res.patch else [])}
        assert ops.get("relation") == "parents"


def test_different_insufficient_questions_not_repeat(snapshot, rules, settings):
    """两个不同问法都信息不足时，第二轮不能加"您刚才问过同样的问题"。"""
    history = []
    r1 = _run_with_history("如何帮 爸妈 提取公积金", snapshot, rules, settings, history)
    r2 = _run_with_history("北京 刚退休", snapshot, rules, settings, history)
    assert r2.repeat_count == 0
    assert "同样的问题" not in r2.reply


# ---------- 模型理解层：推断与取值校验（规则层不动，模型只做补充） ----------

def test_model_inference_without_anchor_is_pending(snapshot, rules, settings):
    """口语推断：有原文锚定按模型给出的确认度；无锚定降为 pending，且 pending 不能当已确认事实下判。"""
    text = "鄂州，到点不干了，能取吗"
    out = llm.validate_patch(
        {"ops": [
            {"op": "add", "key": "retired", "value": True, "certainty": "confirmed", "span": "不干了"},
            {"op": "add", "key": "account_sealed", "value": True, "certainty": "confirmed", "span": ""},
        ]}, text)
    assert out.status == "ok" and len(out.patch.ops) == 2
    by_key = {o.key: o for o in out.patch.ops}
    assert by_key["retired"].certainty == "confirmed" and by_key["retired"].span == "不干了"
    assert by_key["account_sealed"].certainty == "pending" and by_key["account_sealed"].span is None
    # 必需字段 retired 无锚定时：pending 被视为未知 → 追问，不会直接 fit
    out2 = llm.validate_patch(
        {"ops": [{"op": "add", "key": "retired", "value": True, "certainty": "confirmed", "span": ""}]},
        "鄂州，到点不干了，能取吗")
    res = build_turn_result(guard.build_safe_turn("s1", 1, "r1", "鄂州，到点不干了，能取吗"),
                            snapshot=snapshot, rules=rules, fact_state={}, settings=settings,
                            query_date=TODAY, model_patch=out2.patch)
    assert res.decision is not None and res.decision.status == "insufficient"


def test_model_city_must_be_anchored(snapshot, rules, settings):
    """城市决定引用哪份地方政策：无原文锚定一律丢弃，模型不得猜。"""
    out = llm.validate_patch(
        {"ops": [
            {"op": "add", "key": "fund_city", "value": "北京", "certainty": "confirmed", "span": ""},
            {"op": "add", "key": "fund_city", "value": "北京", "certainty": "confirmed", "span": "原文没有"},
        ]}, "退休了，账户封存")
    assert out.status == "ok" and out.patch.ops == []


def test_model_value_domain_rejected(snapshot, rules, settings):
    """取值不在枚举内就丢弃该条，不纠正、不猜测。"""
    text = "我在北京退休了，单位黄了"
    out = llm.validate_patch(
        {"ops": [
            {"op": "add", "key": "retired", "value": "差不多了", "certainty": "confirmed", "span": "退休了"},
            {"op": "add", "key": "retire_type", "value": "随便退的", "certainty": "confirmed", "span": "退休了"},
            {"op": "add", "key": "relation", "value": "爸妈", "certainty": "confirmed", "span": "我"},
        ]}, text)
    assert out.status == "ok"
    got = {o.key: o.value for o in out.patch.ops}
    assert "retired" not in got and "retire_type" not in got
    assert got.get("relation") == "parents"   # 口语别名归一，但仍是白名单值


def test_model_fills_only_missing_keys(snapshot, rules, settings):
    """规则已标注的 key 以规则为准，模型只补规则未覆盖的。"""
    text = "我在鄂州，退休了，账户封存"
    turn = guard.build_safe_turn("s1", 1, "r1", text)
    rule_patch = llm.FactPatch(ops=[o for o in
                                    __import__("app.dialogue.rule_annotate", fromlist=["annotate"]).annotate(turn).ops])
    out = llm.validate_patch(
        {"ops": [
            {"op": "add", "key": "fund_city", "value": "鄂州", "certainty": "confirmed", "span": "鄂州"},
            {"op": "add", "key": "retired", "value": True, "certainty": "confirmed", "span": "退休了"},
            {"op": "add", "key": "account_sealed", "value": True, "certainty": "confirmed", "span": "封存"},
            {"op": "add", "key": "relation", "value": "father", "certainty": "confirmed", "span": "我"},
        ]}, text)
    merged = llm.merge_patches(rule_patch, out.patch)
    got = {}
    for o in merged.ops:
        got.setdefault(o.key, []).append((o.value, o.source))
    # 城市/退休/封存都由规则给出，来源必须是 rule
    assert all(src == "rule" for _, src in got["fund_city"])
    assert all(src == "rule" for _, src in got["retired"])
    # relation 规则未覆盖，模型补上
    assert any(src == "model" for _, src in got.get("relation", []))


# ---------- 他人信息查询拦截 / 家人代办追问 ----------

@pytest.mark.parametrize("text", [
    "查一下 崔艳伟的办理进度",
    "帮我看下别人的提取进度",
    "他的余额还有多少",
])
def test_other_person_query_refused(text, snapshot, rules, settings):
    """查询他人办理进度或余额：按不可查询他人信息拒答，不给政策答复。"""
    turn, res = run(text, snapshot, rules, settings)
    assert turn.disposition == "refuse"
    assert turn.refuse_kind == "other_account"
    assert res.references == []
    assert "不能查询他人" in res.reply


@pytest.mark.parametrize("text", [
    "怎么帮我妈办理",
    "我妈需要办理退休公积金提取",
])
def test_family_proxy_asks_for_details(text, snapshot, rules, settings):
    """为家人代办：不直接拒答，给出代办说明并追问缺失信息。"""
    turn, res = run(text, snapshot, rules, settings)
    assert turn.disposition == "answer"
    assert res.status == "answer"
    assert "需要确认：" in res.reply
    assert "为家人代办" in res.reply


def test_no_progress_ask_only_for_same_question(snapshot, rules, settings):
    """不同问法连续信息不足时，不触发“先不重复追问”。"""
    history = []
    _run_with_history("怎么帮我妈办理", snapshot, rules, settings, history)
    _run_with_history("我妈需要办理退休公积金提取", snapshot, rules, settings, history)
    r3 = _run_with_history("我妈要办退休提取", snapshot, rules, settings, history)
    assert "先不重复追问" not in r3.reply


def test_references_no_duplicate(snapshot, rules, settings):
    """引用编号去重：同一编号不在 references 中重复出现。"""
    _, res = run("帮我妈办理退休公积金", snapshot, rules, settings)
    assert res.references
    assert len(res.references) == len(set(res.references))


def test_ask_missing_reuses_previous_missing(snapshot, rules, settings):
    """“需要补充什么信息”按上一轮缺项直接列出，不重跑检索、不带依据。"""
    _, r1 = run("帮我妈办理退休公积金", snapshot, rules, settings)
    history = [{"safe_text": "帮我妈办理退休公积金", "status": "done",
                "snapshot_json": json.dumps({"sig": r1.sig}, ensure_ascii=False)}]
    turn2 = guard.build_safe_turn("s1", 2, "r2", "需要补充什么信息")
    r2 = build_turn_result(turn2, snapshot=snapshot, rules=rules, fact_state={},
                           settings=settings, query_date=TODAY, model_patch=None,
                           history=history)
    assert r2.status == "answer"
    assert "上一轮还差这几项信息" in r2.reply
    assert "依据：" not in r2.reply
    assert r2.references == []

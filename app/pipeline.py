"""单轮编排：安全分流 → 理解 → 路由 → 检索 → 规则判定 → 答复 → 校验。"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date

from app.answer import templates as tpl
from app.answer.templates import MAX_ASK
from app.api import guard
from app.config import Settings
from app.dialogue import llm, repeat, rule_annotate
from app.lexicon import ASKABLE_FIELDS, NO_REQUEST_TEMPLATE, REFUSE_TEMPLATES
from app.models import (
    AnswerPlan,
    Decision,
    EvidenceSet,
    FactPatch,
    SafeTurn,
    Scope,
    Reason,
)
from app.policy import search as policy_search
from app.policy.snapshot import Snapshot
from app.router.route import build_scope
from app.rules import money
from app.rules.rule_model import Rule, compose_rule, decide, select_rule
from app.verify.checks import CheckResult, run_checks

log = logging.getLogger("pipeline")


@dataclass
class TurnResult:
    safe_turn: SafeTurn
    reply: str
    reply_sections: dict[str, str] = field(default_factory=dict)
    status: str = "answer"          # answer | partial | refuse | degraded
    decision: Decision | None = None
    evidence: EvidenceSet | None = None
    scope: Scope | None = None
    patch: FactPatch | None = None
    checks: dict = field(default_factory=dict)
    rule_id: str | None = None
    references: list[str] = field(default_factory=list)   # clause_id 列表
    repeat_count: int = 0
    sig: dict = field(default_factory=dict)
    model_status: str = "off"       # off | ok | timeout | bad_json | bad_schema | error


INTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("materials", re.compile(
        r"(什么材料|哪些材料|材料清单|要带什么|带什么|带哪些|准备什么|准备哪些|需要哪些证件|什么证件|什么手续)")),
    ("amount", re.compile(
        r"(能取多少|能提多少|可以取多少|能领多少|能拿多少|取多少钱|提多少钱|多少钱|取多少|提多少)")),
    ("timeline", re.compile(
        r"(多久|多长时间|几天|什么时候到账|到账时间|多久办完|时限)")),
    ("channel", re.compile(
        r"(怎么办理|如何办理|怎么申请|如何申请|在哪里办|在哪办|哪儿办|去哪办|怎么提取|怎么操作|网上办|线上办)")),
]


def _detect_intent(text: str) -> str | None:
    body = text or ""
    for name, pat in INTENT_PATTERNS:
        if pat.search(body):
            return name
    return None


ASK_MISSING_RE = re.compile(
    r"(需要补充|还要补充|还缺|缺什么|缺哪些|需要提供|还需要什么|补什么|补充什么|补充哪些)"
)
ASK_LEAD = "上一轮还差这几项信息："


def _last_missing(history: list[dict] | None) -> list[str] | None:
    """取最近一轮已完成答复的缺项清单；没有则返回 None。"""
    for h in reversed(history or []):
        raw = h.get("snapshot_json")
        if not raw:
            continue
        try:
            snap = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        sig = snap.get("sig") or {}
        if isinstance(sig, dict) and "missing" in sig:
            return list(sig.get("missing") or [])
    return None


def _ask_missing_result(turn: SafeTurn, history: list[dict] | None) -> TurnResult | None:
    """用户问“需要补充什么信息”：按上一轮缺项直接列出，不重新检索、不重复给依据。"""
    if not ASK_MISSING_RE.search(turn.text or ""):
        return None
    missing = _last_missing(history)
    if missing is None:
        return None
    labels = [tpl.ASK_LABEL.get(f) or ASKABLE_FIELDS.get(f) or f for f in missing]
    labels = [x for x in dict.fromkeys(labels)][:MAX_ASK]
    if not labels:
        reply = "上一轮没有需要补充的信息，您可以直接继续提问。"
        sections = {"结论": reply}
    else:
        lines = [ASK_LEAD + "；".join(labels) + "。", "只要告诉我这些，我就能继续判断是否符合退休提取条件。"]
        reply = "\n".join(lines)
        sections = {"结论": lines[0], "待确认": lines[1]}
    res = TurnResult(safe_turn=turn, reply=reply, reply_sections=sections, status="answer",
                     decision=Decision(status="insufficient", missing_facts=list(missing)),
                     evidence=EvidenceSet(missing=[]), scope=None, references=[])
    return res


def _refuse_result(turn: SafeTurn, reason: str | None, text_override: str | None = None) -> TurnResult:
    if text_override is not None:
        reply = text_override
    elif turn.disposition == "partial" and turn.segments:
        head = guard.refuse_reply(reason)
        tail = "您还可以继续问：" + "；".join(turn.segments[:2])
        reply = head + "\n" + tail
    else:
        reply = guard.refuse_reply(reason) if reason else REFUSE_TEMPLATES["off_topic"]
    return TurnResult(safe_turn=turn, reply=reply, status=turn.disposition,
                      reply_sections={"结论": reply})


def _fact_state_to_state(fact_state: dict[str, dict]) -> dict:
    """fact_state 结构：{key: {value, certainty, source}} → 判定用 state。"""
    return dict(fact_state or {})


def build_turn_result(
    turn: SafeTurn,
    *,
    snapshot: Snapshot,
    rules: dict[str, Rule],
    fact_state: dict[str, dict],
    settings: Settings,
    query_date: date,
    model_patch: FactPatch | None = None,
    extra_allowed_numbers: list[str] | None = None,
    history: list[dict] | None = None,
) -> TurnResult:
    """公开入口：核心链路 + 重复提问/追问不推进的收口。"""
    ask = _ask_missing_result(turn, history)
    if ask is not None:
        ask.sig = repeat.sig_of(ask)
        count = repeat.count_repeat(history, turn.text, ask.sig)
        ask.repeat_count = count
        if count > 0:
            repeat.vary(ask, count)
        return ask
    res = _core_turn_result(
        turn, snapshot=snapshot, rules=rules, fact_state=fact_state, settings=settings,
        query_date=query_date, model_patch=model_patch,
        extra_allowed_numbers=extra_allowed_numbers,
    )
    if turn.masked and turn.disposition == "answer" and res.status != "refuse":
        # 个人信息已屏蔽，但仍按政策问题作答：在答复末尾说明
        note = "您发来的个人信息已在系统中屏蔽，本助手不保存。"
        res.reply = res.reply.rstrip("\n") + "\n" + note
        secs = dict(res.reply_sections or {})
        if secs.get("下一步"):
            secs["下一步"] = secs["下一步"].rstrip("\n") + "\n" + note
        else:
            secs["提示"] = note
        res.reply_sections = secs
    res.sig = repeat.sig_of(res)
    count = repeat.count_repeat(history, turn.text, res.sig)
    res.repeat_count = count
    if repeat.no_progress_ask(history, res.sig, turn.text):
        # 同一缺项已连续追问两轮：停止重复追问，改给官方核实路径
        note = "同一项信息您已多次未补充，先不重复追问。"
        if res.decision is not None:
            res.decision.missing_facts = []
            sections = dict(res.reply_sections or {})
            if "说明" in sections:
                # 知识型答复：保留通用规则说明，只去掉重复追问段
                sections.pop("待确认", None)
                sections["下一步"] = tpl.SELF_SERVICE_ENTRY
                res.reply_sections = sections
                res.reply = "\n".join(v for v in sections.values() if v)
            else:
                plan = tpl.assemble(res.scope, res.decision, res.evidence)
                res.reply = plan.text
                res.reply_sections = plan.sections
        res.reply = note + "\n" + res.reply
        res.reply_sections = {"结论": note + "\n" + res.reply_sections.get("结论", ""),
                              **{k: v for k, v in res.reply_sections.items() if k != "结论"}}
        return res
    if count > 0:
        repeat.vary(res, count)
    return res


def _core_turn_result(
    turn: SafeTurn,
    *,
    snapshot: Snapshot,
    rules: dict[str, Rule],
    fact_state: dict[str, dict],
    settings: Settings,
    query_date: date,
    model_patch: FactPatch | None = None,
    extra_allowed_numbers: list[str] | None = None,
) -> TurnResult:
    """核心链路：安全 → 理解 → 路由 → 检索 → 判定 → 答复 → 校验。"""
    # 0. 安全分流
    if turn.disposition in ("refuse", "partial"):
        if turn.refuse_kind == "acct_credentials":
            return _refuse_result(turn, "acct_credentials")
        # 部分违规：拒答片段 + 继续答可答片段
        if turn.disposition == "refuse":
            return _refuse_result(turn, turn.refuse_kind)
        # partial：保留可答片段文本继续后续链路，最终在答复前拼接拒答段
        work_text = "。".join(turn.segments) or turn.text
        turn = turn.model_copy(update={"text": work_text})

    # 1. 规则层标注（不依赖模型）
    rule_patch = rule_annotate.annotate(turn, query_date=query_date)
    # 2. 模型补充（可关；规则优先）
    patch = llm.merge_patches(rule_patch, model_patch)

    # 3. 路由 → Scope
    city_whitelist = snapshot.cities if snapshot.loaded_ok else set()
    scope = build_scope(turn, fact_state, patch, query_date, city_whitelist)

    # 4. 检索
    selected, conflicts = select_rule(rules, scope) if rules else (None, [])
    evidence = policy_search.search(snapshot, scope, turn.text, selected.source_ids if selected else ())
    evidence = _supplement_evidence(snapshot, evidence, turn.text, query_date)
    if "city_unknown" in evidence.missing:
        scope = scope.model_copy(update={"city_known": False})
        decision = Decision(status="insufficient", city_unknown=True,
                            missing_facts=[],
                            no_public_rule=False)
        plan = tpl.assemble(scope, decision, evidence)
        res = _finish(plan, scope, decision, evidence, turn, settings, extra_allowed_numbers)
        res.scope = scope
        res.patch = _storable_patch(patch)
        return res

    # 5. 规则选取与判定
    state = _fact_state_to_state(fact_state)
    # 把本轮 patch 应用到判定 state（与 build_scope 口径一致）
    for op in patch.ops:
        if op.key in ("fund_city", "retired", "account_state", "loan_clear",
                      "account_sealed", "loan_unsettled", "court_frozen",
                      "retire_type", "relation", "handle_city"):
            if op.op == "retract":
                state.pop(op.key, None)
            else:
                state[op.key] = {"value": op.value, "certainty": op.certainty,
                                 "source": op.source}

    rule, conflicts = select_rule(rules, scope) if rules else (None, [])
    if rule is None:
        decision = Decision(status="insufficient", no_public_rule=True,
                            missing_facts=[f for f in ("fund_city", "retired")
                                           if state.get(f) is None][:2],
                            conflicts=conflicts)
        plan = tpl.assemble(scope, decision, evidence)
        res = _finish(plan, scope, decision, evidence, turn, settings, extra_allowed_numbers)
        res.scope = scope
        res.patch = _storable_patch(patch)
        return res

    # 规则组合：层级只决定选哪条主规则，上下位规则的条件与禁止情形须叠加
    rule_eff = compose_rule(rule, rules, scope)
    decision = decide(rule_eff, state, scope, evidence)
    # 内部退养不等同退休：规则无明文 premise 时走"未见公开规定"，不自行判定
    rt = state.get("retire_type") or {}
    if rt.get("value") == "internal" and not any(
            p.get("field") == "retire_type" for p in rule_eff.premises):
        decision = Decision(status="insufficient", no_public_rule=True,
                            missing_facts=[], rule_id=rule.rule_id,
                            template_id=rule.template_id)
    decision.conflicts = conflicts
    if conflicts:
        decision = Decision(status="insufficient", conflicts=conflicts, reasons=[Reason(code="conflict", text="现有规定存在版本冲突，请向缴存中心核实。")])
    decision = _apply_planned_retire(decision, patch)
    decision = _fill_allowed_numbers(decision, rule_eff, evidence)

    # 6. 答复：识别“材料/金额/时限/办理渠道”小问，按意图直答；
    #    缺个人事实（insufficient）时走知识通道：先答一般规定，再列待确认
    intent = _detect_intent(turn.text)
    if "结息" in (turn.text or ""):
        # 结息时点/到账类提问按知识型答复，不套用“办理时限”意图
        intent = None
    topics = tpl._knowledge_topics(turn.text or "")
    if topics and topics[0] in tpl.EXPLAIN_TOPICS and decision.status == "insufficient":
        # 知识讲解类问题（区别、税费、驳回、异地、单位不配合、丢卡、封存等）先答一般规定
        intent = None
    if intent and rule.paths:
        plan = tpl.assemble_intent(scope, decision, evidence, intent, list(rule.paths))
    elif decision.status == "insufficient" and not (decision.city_unknown or decision.no_public_rule or decision.conflicts):
        evidence = _supplement_topic(snapshot, evidence, topics, scope, query_date)
        plan = tpl.assemble_knowledge(
            scope, decision, evidence, turn.text,
            paths=list(rule.paths),
            premises=list(rule_eff.premises),
            exceptions=list(rule_eff.exceptions),
            close_note=rule.post_close_state,
        )
    else:
        plan = tpl.assemble(scope, decision, evidence)

    # 7. 出站校验
    res = _finish(plan, scope, decision, evidence, turn, settings, extra_allowed_numbers)
    if any(op.key == "_assumed" and op.value for op in patch.ops):
        res.reply = "以下仅按您的假设说明，尚未改变实际条件。\n" + res.reply
    res.scope = scope
    res.rule_id = rule.rule_id
    res.patch = _storable_patch(patch)
    if res.status == "partial" and turn.refuse_kind:
        res.reply = guard.refuse_reply(turn.refuse_kind) + "\n" + res.reply
        res.reply_sections = {"结论": guard.refuse_reply(turn.refuse_kind), **res.reply_sections}
    return res


def _apply_planned_retire(decision: Decision, patch: FactPatch) -> Decision:
    """用户说“某年才退休/明年退休”：阻碍原因换成明确说明目前尚未办理退休手续。"""
    label = next((op.value for op in patch.ops if op.key == "_planned_retire"), None)
    if not label or decision.status != "not_fit":
        return decision
    reasons: list[Reason] = []
    hit = False
    for r in decision.reasons:
        if r.code == "blocked:retired":
            hit = True
            reasons.append(r.model_copy(update={
                "text": f"您计划{label}退休，目前尚未办理退休手续，现在还不能办理退休提取。"}))
        else:
            reasons.append(r)
    if not hit:
        return decision
    return decision.model_copy(update={"reasons": reasons})


def _fill_allowed_numbers(decision: Decision, rule: Rule, evidence: EvidenceSet) -> Decision:
    nums: list[str] = list(decision.allowed_numbers or [])
    base = money.allowed_numbers(decision, evidence)
    for n in base:
        if n not in nums:
            nums.append(n)
    decision.allowed_numbers = nums
    return decision


INTEREST_RE = re.compile(r"(利息|利率|计息)")
INTEREST_KEY = "按照国家规定的利率计息"

# 知识话题 → 需定向补入的条款（doc_tag, clause_id 第三段编号）；仅取现行有效、地域符合者
KNOWLEDGE_SUPPLEMENT_CLAUSES: dict[str, tuple[tuple[str, str], ...]] = {
    "benefit_compare": (("e145f0", "三"), ("e145f0", "二十四")),
    "compare": (("e145f0", "二十四"), ("66d85f", "一")),
    "tax": (("e145f0", "三"),),
    "deadline": (("e145f0", "二十五"),),
    "rejected": (("e145f0", "二十五"), ("66d85f", "六"), ("39294e", "五")),
    "transfer": (("85dd95", "一"), ("85dd95", "二"), ("e145f0", "三十一")),
    "unit_refuse": (("e145f0", "二十五"), ("e81534", "三十一"), ("e81534", "二十七")),
    "lost_card": (("66d85f", "六"),),
    "sealed_quit": (("66d85f", "一"), ("2a05aa", "一")),
    "settlement_interest": (("7bc637", "一"), ("7bc637", "二"), ("e145f0", "二十一")),
}


def _supplement_topic(snapshot: Snapshot, evidence: EvidenceSet, topics: list[str],
                      scope: Scope, query_date: date) -> EvidenceSet:
    """知识话题答复：按 doc_tag+编号定向补入依据条款；只补有效且地域相符的条款。"""
    pairs: list[tuple[str, str]] = []
    for t in topics:
        pairs.extend(KNOWLEDGE_SUPPLEMENT_CLAUSES.get(t, ()))
    if not pairs:
        return evidence
    meta = snapshot.index.get("doc_meta", [])
    have = {c.clause_id for c in list(evidence.clauses) + list(evidence.must_clauses)}
    added: list = []
    for tag, no in pairs:
        for m in meta:
            cid = str(m.get("clause_id") or "")
            parts = cid.split("|")
            if len(parts) < 3 or parts[1] != tag or parts[2] != no:
                continue
            if cid in have:
                break
            if snapshot.exclude_sample and cid in snapshot.sample_clause_ids:
                break
            city = m.get("city")
            if city and city != scope.fund_city:
                break
            if not policy_search.is_effective(m, query_date):
                break
            c = snapshot.clause(cid)
            if c is not None:
                added.append(c)
                have.add(cid)
            break
    if not added:
        return evidence
    return evidence.model_copy(update={"clauses": list(evidence.clauses) + added})


def _supplement_evidence(snapshot: Snapshot, evidence: EvidenceSet, question: str,
                         query_date: date) -> EvidenceSet:
    """问利息时，若检索未带回“计息”条款，补入现行有效的全国性法规原文。"""
    if not INTEREST_RE.search(question or ""):
        return evidence
    have = list(evidence.clauses) + list(evidence.must_clauses)
    if any("利率计息" in (c.text or "") for c in have):
        return evidence
    for cid, raw in (snapshot.chunks or {}).items():
        if raw.get("level") != "国家":
            continue
        if INTEREST_KEY not in (raw.get("text") or ""):
            continue
        eff_from, eff_to = raw.get("eff_from"), raw.get("eff_to")
        try:
            if eff_from and date.fromisoformat(str(eff_from)[:10]) > query_date:
                continue
            if eff_to not in (None, "unknown") and date.fromisoformat(str(eff_to)[:10]) <= query_date:
                continue
        except ValueError:
            continue
        c = snapshot.clause(cid)
        if c is None:
            continue
        return evidence.model_copy(update={"clauses": list(evidence.clauses) + [c]})
    return evidence


def _finish(
    plan: AnswerPlan,
    scope: Scope,
    decision: Decision,
    evidence: EvidenceSet,
    turn: SafeTurn,
    settings: Settings,
    extra_allowed_numbers: list[str] | None,
) -> TurnResult:
    allowed = money.allowed_numbers(
        decision, evidence,
        extra=[n for n in money.NUM_RE.findall(turn.text or "")] + list(extra_allowed_numbers or []),
    )
    allowed = sorted(set(allowed) | set(decision.allowed_numbers or []))
    chk: CheckResult = run_checks(plan, scope, decision, evidence, allowed,
                                  scope.fund_city if scope.city_known else None)
    refs = list(dict.fromkeys(c.clause_id for c in list(evidence.clauses) + list(evidence.must_clauses)))
    checks = {"ok": chk.ok, "failed": chk.failed}
    if chk.ok:
        return TurnResult(safe_turn=turn, reply=chk.text or plan.text, status="answer",
                          reply_sections=plan.sections, decision=decision, evidence=evidence,
                          checks=checks, references=refs)
    # 校验失败：不重试模型，直接降级模板
    log.info("verify_failed failed=%s -> degrade", chk.failed)
    if any(f.startswith("request_sensitive") for f in chk.failed):
        return TurnResult(safe_turn=turn, reply=NO_REQUEST_TEMPLATE, status="degraded",
                          reply_sections={"结论": NO_REQUEST_TEMPLATE}, decision=decision,
                          evidence=evidence, checks=checks, references=[])
    fallback = tpl.degrade_template(scope, decision, evidence)
    return TurnResult(safe_turn=turn, reply=fallback.text, status="degraded",
                      reply_sections=fallback.sections, decision=decision, evidence=evidence,
                      checks=checks, references=[])


def no_request_reply() -> str:
    return NO_REQUEST_TEMPLATE


STORABLE_FACT_KEYS = {
    "fund_city", "retired", "account_state", "loan_clear", "account_sealed",
    "loan_unsettled", "court_frozen", "retire_type", "relation", "handle_city",
}


def _storable_patch(patch: FactPatch) -> FactPatch:
    """只保留可落库的事实键；内部标记（_assumed/_correction）与提示类不进 fact_state。"""
    if any(op.key == "_assumed" and op.value for op in patch.ops):
        return FactPatch()
    return FactPatch(ops=[op for op in patch.ops if op.key in STORABLE_FACT_KEYS and op.certainty == "confirmed"])

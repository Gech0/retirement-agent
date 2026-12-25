"""规则层：规则结构、加载期校验、仲裁、三态判定函数链（要点第 7 节）。"""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator

from app.lexicon import ASKABLE_FIELDS
from app.models import Clause, Decision, EvidenceSet, LEVEL_RANK, Level, PathInfo, Reason, Scope

log = logging.getLogger("rules")


class RulePath(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: Literal["online", "offline", "cross_province"]
    applies_when: str = ""
    materials: list[str] = []
    steps: list[str] = []
    timeline: str = "以受理中心告知为准"
    after_close_note: str = ""


class Settlement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule: str = ""
    timing: str = ""
    timing_city_diff: str = ""


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule_id: str
    scope: dict[str, Any] = {}
    level: Literal["国家", "省", "市"]
    publish_date: str | None = None
    eff_from: str
    eff_to: str | None = None
    premises: list[dict[str, Any]] = []
    exceptions: list[dict[str, Any]] = []
    required_fields: list[str] = []
    effect: str = "fit"
    paths: list[RulePath] = []
    settlement: Settlement | None = None
    post_close_state: str = ""
    source_ids: list[str] = []
    template_id: str = "default"
    business: str = "retire_withdraw"
    replaces: list[str] = []
    repealed_by: str | None = None

    @field_validator("required_fields")
    @classmethod
    def _check_askable(cls, v: list[str]) -> list[str]:
        bad = [f for f in v if f not in ASKABLE_FIELDS]
        if bad:
            raise ValueError(f"required_fields 越界（不在 ASKABLE_FIELDS 内）: {bad}")
        return v


def load_rules(release_dir: Path, all_clause_ids: set[str],
               cities: set[str] | None = None) -> dict[str, Rule]:
    """加载期校验：source_ids 必须存在；日期合法；rule_id 不重复；required_fields 必须可问。"""
    p = Path(release_dir) / "rules" / "rules.json"
    if not p.exists():
        return {}
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise SystemExit("rules.json 必须是数组")
    rules: dict[str, Rule] = {}
    for item in raw:
        r = Rule.model_validate(item)
        if r.rule_id in rules:
            raise SystemExit(f"rule_id 重复: {r.rule_id}")
        for sid in r.source_ids:
            if sid not in all_clause_ids:
                raise SystemExit(f"rule {r.rule_id} 的 source_ids 不存在: {sid}")
        d1 = date.fromisoformat(r.eff_from)
        if r.eff_to and r.eff_to != "unknown":
            d2 = date.fromisoformat(r.eff_to)
            if d2 <= d1:
                raise SystemExit(f"rule {r.rule_id} 日期区间非法: {r.eff_from} ~ {r.eff_to}")
        rules[r.rule_id] = r
    return rules


# ---------------- 仲裁 ----------------

def _level_rank(level: str) -> int:
    return LEVEL_RANK.get(level, 0)


def _within(r: Rule, d: date) -> bool:
    f = date.fromisoformat(r.eff_from)
    if d < f:
        return False
    if r.eff_to == "unknown":
        return False
    if r.eff_to is None:
        return True
    return d < date.fromisoformat(r.eff_to)


def _applicable(r: Rule, scope: Scope) -> bool:
    return (
        r.business == scope.business
        and _within(r, scope.query_date)
        and (r.scope.get("city") in (None, scope.fund_city))
        and (scope.fund_city or r.level == "国家")
        and (r.scope.get("city") is None or r.scope.get("city") == scope.fund_city)
        and (r.level != "省" or not scope.fund_city
             or scope.fund_city in (r.scope.get("cities") or []))
    )


def _repealed_ids(rules: dict[str, Rule], scope: Scope) -> set[str]:
    """被仍在有效期内的高优先级规则替代/明确废止的规则 id。"""
    live = [r for r in rules.values() if _applicable(r, scope)]
    live_ids = {r.rule_id for r in live}
    out: set[str] = set()
    for r in live:
        for old in (r.replaces or []):
            if old != r.rule_id and old in rules:
                out.add(old)
        if r.repealed_by and r.repealed_by in live_ids:
            out.add(r.rule_id)
    return out


def select_rule(rules: dict[str, Rule], scope: Scope) -> tuple[Rule | None, list[dict]]:
    """仲裁：剔除被现行规则替代/废止者；level_rank 最大者优先；
    同级取 publish_date 最新；同级同日且都有效 → conflict。"""
    cand = [r for r in rules.values() if _applicable(r, scope)]
    repealed = _repealed_ids(rules, scope)
    if repealed:
        cand = [r for r in cand if r.rule_id not in repealed]
    if not cand:
        return None, []
    cand.sort(key=lambda r: (_level_rank(r.level), r.publish_date or "", r.rule_id))
    best = cand[-1]
    same_rank = [r for r in cand if _level_rank(r.level) == _level_rank(best.level)
                 and (r.publish_date or "") == (best.publish_date or "")]
    conflicts: list[dict] = []
    if len(same_rank) > 1:
        others = [r.rule_id for r in same_rank if r.rule_id != best.rule_id]
        conflicts.append({
            "left": best.rule_id, "right": others[0],
            "level": best.level, "reason": "same_level_same_publish_date",
        })
    return best, conflicts


RULE_MERGE_FIELDS = ("premises", "exceptions")


def compose_rule(best: Rule, rules: dict[str, Rule], scope: Scope) -> Rule:
    """规则组合：在选中规则上并入更高效力层级规则的 premises/exceptions（按 field 去重）。

    层级只决定“选哪条主规则”，上下位规则的条件与禁止情形仍需叠加，不能互相覆盖。
    """
    merged: dict[str, list[dict]] = {k: list(getattr(best, k)) for k in RULE_MERGE_FIELDS}
    seen: dict[str, set[str]] = {
        k: {str(p.get("field")) for p in merged[k]} for k in RULE_MERGE_FIELDS
    }
    higher = [
        r for r in rules.values()
        if r.rule_id != best.rule_id and _applicable(r, scope)
        and _level_rank(r.level) < _level_rank(best.level)
        and r.rule_id not in _repealed_ids(rules, scope)
    ]
    higher.sort(key=lambda r: (-_level_rank(r.level), r.rule_id))
    for r in higher:
        for k in RULE_MERGE_FIELDS:
            for p in getattr(r, k):
                f = str(p.get("field"))
                if f in seen[k]:
                    continue
                seen[k].add(f)
                merged[k].append(dict(p))
    if not higher:
        return best
    return best.model_copy(update={
        "premises": merged["premises"],
        "exceptions": merged["exceptions"],
        "source_ids": list(dict.fromkeys(
            list(best.source_ids) + [sid for r in higher for sid in r.source_ids]
        )),
    })


# ---------------- 三态判定函数链 ----------------

def _val(state: dict, key: str) -> tuple[Any, str]:
    v = state.get(key)
    if not v:
        return None, "unknown"
    return v.get("value"), v.get("certainty", "unknown")


def _premise_hit(premise: dict, state: dict) -> bool | None:
    """返回 True/False/None(未知)。"""
    key = premise.get("field")
    want = premise.get("equals")
    val, cert = _val(state, key)
    if val is None:
        # 兼容：retired / account_state / loan_clear / handle_city 与规则字段名的映射
        aliases = {
            "account_sealed": "account_state",
            "loan_unsettled": "loan_clear",
        }
        alt = aliases.get(key)
        if alt and state.get(alt) is not None:
            val, cert = _val(state, alt)
            if key == "account_sealed":
                val = {"sealed": True, "normal": False}.get(str(val), val)
            if key == "loan_unsettled":
                val = {"unsettled": True, "clear": False}.get(str(val), val)
        if val is None:
            return None
    if cert != "confirmed":
        return None
    return val == want


def decide(rule: Rule, state: dict, scope: Scope,
           evidence: EvidenceSet) -> Decision:
    """判定顺序 1–6（硬编码函数链，不靠 prompt）。"""
    labels = {"retired": "尚未确认办妥退休手续", "account_sealed": "账户尚未封存",
              "loan_unsettled": "仍有未结清的公积金贷款", "court_frozen": "账户被冻结或限制"}
    reasons = []
    missing = []
    for prem in rule.premises:
        hit = _premise_hit(prem, state)
        key = prem.get("field", "")
        if hit is None:
            missing.append(key)
        elif (hit if prem.get("blocker") else not hit):
            reasons.append(Reason(code="blocked:" + key,
                text=prem.get("text") or labels.get(key, "尚未满足" + key), source_ids=rule.source_ids))
    for exc in rule.exceptions:
        hit = _premise_hit(exc, state)
        if hit is None:
            missing.append(exc.get("field", ""))
        elif hit:
            reasons.append(Reason(code="exception", text=exc.get("text") or labels.get(exc.get("field"), "存在限制情形"), source_ids=rule.source_ids))
    # Explicit obstacles are useful even when other independent facts are missing.
    if reasons:
        return Decision(status="not_fit", reasons=reasons, rule_id=rule.rule_id)
    for key in rule.required_fields:
        value, certainty = _val(state, key)
        if value is None or certainty != "confirmed":
            missing.append(key)
    if missing:
        return Decision(status="insufficient", missing_facts=_intersect_askable(list(dict.fromkeys(missing)))[:2],
                        reasons=[Reason(code="missing_facts", text="还缺少关键信息，暂不能判断。", source_ids=rule.source_ids)],
                        rule_id=rule.rule_id)
    return Decision(status="fit", reasons=[Reason(code="fit", text="初步判断符合申请条件，需以经办机构审核为准。", source_ids=rule.source_ids)],
                    next_steps=_to_path_infos(rule.paths), rule_id=rule.rule_id)


def _to_path_infos(paths) -> list[PathInfo]:
    out: list[PathInfo] = []
    for p in paths:
        if isinstance(p, PathInfo):
            out.append(p)
        elif hasattr(p, "model_dump"):
            out.append(PathInfo.model_validate(p.model_dump()))
        elif isinstance(p, dict):
            out.append(PathInfo.model_validate(p))
    return out


def _intersect_askable(fields: list[str]) -> list[str]:
    return [f for f in fields if f in ASKABLE_FIELDS]

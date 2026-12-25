"""金额：Decimal 精确计算、ROUND_HALF_UP、无利率或天数不出利息、数字白名单（要点第 7 节）。"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.models import Decision, EvidenceSet

NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def to_decimal(v) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def round_money(v: Decimal, places: int = 2) -> Decimal:
    q = Decimal(1).scaleb(-places)
    return v.quantize(q, rounding=ROUND_HALF_UP)


def interest(principal, annual_rate, days: int) -> Decimal | None:
    """无利率或无天数不生成利息；利率按年化、按日折算 365 天。"""
    p = to_decimal(principal)
    r = to_decimal(annual_rate)
    if p is None or r is None or days is None or days <= 0:
        return None
    return round_money(p * r * Decimal(days) / Decimal(365))


def fmt_money(v: Decimal | None) -> str:
    if v is None:
        return ""
    return f"{v:.2f}"


def allowed_numbers(decision: Decision, evidence: EvidenceSet,
                    extra: list[str] | None = None) -> list[str]:
    """答复中允许出现的数字：来自规则给出的数字、条款号/日期、用户提问已出现的数字。"""
    allowed: set[str] = set(extra or [])
    allowed.update(decision.allowed_numbers or [])
    # 条款号（中文数字不参与数字白名单，这里只收数字型条款号与日期）
    for c in list(evidence.clauses) + list(evidence.must_clauses):
        for m in NUM_RE.findall(c.text or ""):
            allowed.add(m)
        for d in (c.eff_from, c.eff_to):
            if d is not None and not isinstance(d, str):
                allowed.update(NUM_RE.findall(str(d)))
        if c.clause_no:
            allowed.update(NUM_RE.findall(c.clause_no))
    return sorted(allowed)


def check_numbers(text: str, allowed: list[str]) -> list[str]:
    """返回不在白名单内的数字串（空列表即通过）。"""
    bad: list[str] = []
    for m in NUM_RE.findall(text or ""):
        tok = m.strip(".")
        if tok and tok not in allowed:
            bad.append(tok)
    # 去重保序
    seen, out = set(), []
    for b in bad:
        if b not in seen:
            seen.add(b)
            out.append(b)
    return out

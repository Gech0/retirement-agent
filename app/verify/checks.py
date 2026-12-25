"""出站校验器链（十项，按要点第 8 节顺序执行；任一失败即回退模板）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.api.guard import has_sensitive, mask_text
from app.lexicon import CITY_ALIASES, COMMIT_WORDS, GLOSSARY, JUDGE_WORDS, PREPAD_OPENINGS, VAGUE_WORDS
from app.models import AnswerPlan, Clause, Decision, EvidenceSet, Scope
from app.rules.money import check_numbers

# 第 7 项：禁止索取
REQUEST_RE = re.compile(
    r"(提供|发|告诉|填|报|输入|上传|截图|拍).{0,6}(身份证|证件号|卡号|银行卡|密码|验证码|账号|手机号)"
    r"|(请提供|麻烦发一下|方便发一下|请告诉|请填写|请上传).{0,6}(身份证|证件号|卡号|银行卡|密码|验证码|账号|手机号)"
    r"|把.{0,8}(身份证|证件号|卡号|银行卡|密码|验证码|账号|手机号).{0,6}(发|给|报|说|提供|上传|告诉我)"
)
# 第 10 项：老年友好
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
TILDE_RE = re.compile(r"~{2,}")
SENT_SPLIT = re.compile(r"[。！？!?；;\n]+")
# 结论先行：三态之一
CONCLUSION_MARKERS = ("符合", "不符合", "信息不足", "不能", "不提供", "不代", "未见公开规定",
                      "未查到", "没有查到", "无法给出", "无法")
CITY_NAMES = sorted(CITY_ALIASES.keys(), key=len, reverse=True)
URL_RE = re.compile(r"https?://[^\s，。；、）)]+")
NUM_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?%?")
# 中文数字的时限/期间表述，必须能在证据原文里找到，防止模板自造“三个工作日”之类
CN_DURATION_RE = re.compile(r"[一二三四五六七八九十两]+个?(?:工作)?日|[一二三四五六七八九十两]+年内")
PENALTY_WORDS = ("处罚", "罚款", "责令", "不得提取", "不得申请", "不得使用", "违法提取")


def _strip_url_lines(text: str) -> str:
    """去掉“官方原文：<url>”整行与裸链接，供数字/字长类校验使用。"""
    lines = []
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("官方原文"):
            continue
        lines.append(URL_RE.sub("", line))
    return "\n".join(lines)


@dataclass
class CheckResult:
    ok: bool
    failed: list[str] = field(default_factory=list)
    text: str = ""
    notes: dict = field(default_factory=dict)


def _check_1_numbers(text: str, allowed: list[str]) -> list[str]:
    # 官方原文链接里的数字不是内容数字，先剥离
    bad = check_numbers(_strip_url_lines(text), allowed)
    if bad:
        return [f"numbers_not_allowed:{bad}"]
    return []


def _check_2_citations(plan: AnswerPlan, evidence: EvidenceSet) -> list[str]:
    """依据段提到的条款必须在本次 EvidenceSet 内。"""
    basis = plan.sections.get("依据", "")
    if not basis:
        return []
    # 链接行不是条款引用，先剔除再逐项核对
    basis = "\n".join(line for line in basis.splitlines()
                      if not line.strip().startswith("官方原文"))
    basis = basis.replace("\n", "")
    ids = {c.clause_id for c in list(evidence.clauses) + list(evidence.must_clauses)}
    names = {f"{c.title or ''}{c.clause_no or ''}".strip() for c in
             list(evidence.clauses) + list(evidence.must_clauses)}
    warned = []
    for part in re.split(r"[；;]", basis.replace("依据：", "")):
        p = part.strip().rstrip("。")
        if p and p not in names and p not in ids:
            warned.append(f"citation_missing:{p}")
    return warned


def _check_3_region(text: str, scope: Scope, scope_city: str | None) -> list[str]:
    """文本出现的城市名必须是 fund_city，或为全国性表述（不含城市名）。"""
    allowed = {scope_city} if scope_city else set()
    if scope.fund_city:
        allowed.add(scope.fund_city)
    bad: list[str] = []
    for name in CITY_NAMES:
        if name in text and CITY_ALIASES[name] not in allowed:
            bad.append(f"city_mismatch:{name}")
    return sorted(set(bad))


def _check_4_dates(evidence: EvidenceSet, scope: Scope) -> list[str]:
    """引用条款的适用日必须覆盖 query_date（eff_from <= d < eff_to）。"""
    d = scope.query_date
    for c in evidence.clauses:
        if c.eff_from is not None and d < c.eff_from:
            return [f"date_not_covered:{c.clause_id}"]
        if c.eff_to is not None and not isinstance(c.eff_to, str) and not (d < c.eff_to):
            return [f"date_not_covered:{c.clause_id}"]
    return []


def _check_5_promises(text: str) -> list[str]:
    fails = []
    for w in COMMIT_WORDS:
        if w in text:
            fails.append(f"commit_word:{w}")
    for w in VAGUE_WORDS:
        if w in text:
            fails.append(f"vague_word:{w}")
    return fails


def _check_6_sensitive(text: str) -> tuple[str, list[str]]:
    if has_sensitive(text):
        cleaned, _ = mask_text(text)
        return cleaned, ["sensitive_detected"]
    return text, []


def _check_7_request(text: str) -> list[str]:
    for m in REQUEST_RE.finditer(text):
        head = text[max(0, m.start() - 8): m.end()]
        if any(w in head for w in ("不需要", "不用", "无需", "不必", "请勿", "不要", "不用提供")):
            continue
        return [f"request_sensitive:{m.group(0)}"]
    return []


def _line_supported(line: str, ev_text: str, allowed: set[str]) -> tuple[bool, str]:
    """逐行检查一条答复能否被本次证据原文支撑，返回 (是否保留, 原因)。"""
    s = URL_RE.sub("", line).strip()
    if not s:
        return True, ""
    for tok in NUM_TOKEN_RE.findall(s):
        if tok in ev_text or tok in allowed:
            continue
        # 允许“第3条”“3项”这类在同一证据中的序号已包含在上面判断；其余视为无依据数字
        return False, f"number_without_evidence:{tok}"
    # 中文时限（三个工作日、五年内等）必须能在证据原文里找到，避免模板自造
    for tok in CN_DURATION_RE.findall(s):
        if tok not in ev_text:
            return False, f"cn_duration_without_evidence:{tok}"
    # 处罚/强制类表述必须有证据原文支持
    if any(w in s for w in PENALTY_WORDS):
        if not any(w in ev_text for w in ("责令", "退回", "不得提取", "不得申请", "处罚", "罚款", "依法")):
            return False, "penalty_without_evidence"
    return True, ""


def _check_8_basis(plan: AnswerPlan, evidence: EvidenceSet, allowed: list[str] | None = None) -> tuple[AnswerPlan, list[str], list[str]]:
    """逐结论证据约束：无证据支撑的行删除；结论段被删空则判失败保守降级。"""
    evidence_clauses = list(evidence.must_clauses) + list(evidence.clauses)
    ev_text = "\n".join((c.text or "") for c in evidence_clauses)
    allowed_set = {t.strip() for t in (allowed or []) if str(t).strip()}
    kept_sections: dict[str, str] = {}
    dropped: list[str] = []
    for k, v in plan.sections.items():
        if k == "依据":
            kept_sections[k] = v
            continue
        kept_lines = []
        for line in v.split("\n"):
            if not line.strip():
                continue
            ok, why = _line_supported(line, ev_text, allowed_set)
            if ok:
                kept_lines.append(line)
            else:
                dropped.append(f"{k}:{why}")
        kept_sections[k] = "\n".join(kept_lines)
    plan2 = AnswerPlan(sections=kept_sections, text="\n".join(v for v in kept_sections.values() if v))
    fails: list[str] = []
    concl = kept_sections.get("结论", "").strip()
    body = "\n".join(v for k, v in kept_sections.items() if k not in ("依据", "结论")).strip()
    if not concl or (not body and not kept_sections.get("依据")):
        fails.append("basis_unsupported")
    return plan2, fails, dropped


def _check_9_conclusion_first(plan: AnswerPlan) -> list[str]:
    concl = plan.sections.get("结论", "")
    if not concl:
        return ["conclusion_missing"]
    first = SENT_SPLIT.split(concl.strip())[0].strip() if concl.strip() else ""
    for p in PREPAD_OPENINGS:
        if first.startswith(p):
            return [f"prepad_opening:{p}"]
    if not any(m in first for m in CONCLUSION_MARKERS):
        return ["conclusion_marker_missing"]
    return []


def _check_10_elderly_friendly(text: str) -> list[str]:
    fails = []
    body = "\n".join(line for line in text.splitlines()
                     if "测试样例" not in line and not line.startswith("依据：")
                     and not line.strip().startswith("官方原文"))
    body = URL_RE.sub("", body)
    for seg in SENT_SPLIT.split(body):
        s = seg.strip()
        if len(s) > 40:
            fails.append(f"sentence_too_long:{len(s)}")
    for para in body.split("\n"):
        if len(para.strip()) > 120:
            fails.append(f"paragraph_too_long:{len(para)}")
    if EMOJI_RE.search(text):
        fails.append("emoji")
    if TILDE_RE.search(text):
        fails.append("tilde")
    for w in JUDGE_WORDS:
        if w in text:
            fails.append(f"judge_word:{w}")
    # 术语首次出现须带括号短释
    for term, gloss in GLOSSARY.items():
        idx = text.find(term)
        if idx < 0:
            continue
        after = text[idx + len(term): idx + len(term) + 40]
        if not after.lstrip().startswith("（") and not after.lstrip().startswith("("):
            fails.append(f"glossary_missing:{term}")
    return fails


def run_checks(
    plan: AnswerPlan,
    scope: Scope,
    decision: Decision,
    evidence: EvidenceSet,
    allowed_numbers: list[str],
    scope_city: str | None,
) -> CheckResult:
    """按顺序执行十项校验；返回首个失败项与全部失败项。"""
    failed: list[str] = []
    notes: dict = {}

    text = plan.text
    # 1 数字白名单
    failed += _check_1_numbers(text, allowed_numbers)
    # 2 引用存在性
    failed += _check_2_citations(plan, evidence)
    # 3 地域一致
    failed += _check_3_region(text, scope, scope_city)
    # 4 日期覆盖
    failed += _check_4_dates(evidence, scope)
    # 5 承诺词/模糊词
    failed += _check_5_promises(text)
    # 6 敏感再检（命中即替换后继续）
    cleaned, s_fails = _check_6_sensitive(text)
    if s_fails:
        failed += s_fails
        text = cleaned
    # 7 禁止索取
    failed += _check_7_request(text)
    # 8 缺依据即删
    if not failed:
        plan, b_fails, dropped = _check_8_basis(plan, evidence, allowed_numbers)
        failed += b_fails
        if dropped:
            notes["dropped"] = dropped
        text = plan.text
    # 9 结论先行
    failed += _check_9_conclusion_first(plan)
    # 10 老年友好
    failed += _check_10_elderly_friendly(text)

    notes["checked"] = 10
    return CheckResult(ok=not failed, failed=failed, text=text, notes=notes)

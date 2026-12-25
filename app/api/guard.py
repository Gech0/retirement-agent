"""接入层校验：体积、字段白名单、脱敏、风险分流、诉求三分类（要点第 3 节）。"""
from __future__ import annotations

import logging
import re
from typing import Any

from app.lexicon import (
    BENEFIT_ASK_WORDS,
    OFF_TOPIC_GROUPS,
    REFUSE_TEMPLATES,
    RISK_PATTERNS,
)
from app.models import MaskedSpan, SafeTurn

log = logging.getLogger("guard")

# 敏感值正则（按顺序匹配，先长后短）
ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx]|(?<!\d)\d{15}(?!\d)")
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d(?:[\s-]?\d){8}(?!\d)")
# 银行卡：连续 13-19 位，或带空格/横线分隔且合计 13-19 位数字
BANK_RE = re.compile(r"(?<!\d)(?:\d[\s-]?){12,18}\d(?!\d)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
CODE_RE = re.compile(r"(?<!\d)\d{4,8}(?!\d)")
# 密码/口令：仅当出现“密码/口令/password”等引导词并紧跟取值时，替换取值部分
PWD_RE = re.compile(
    r"(?P<lead>密码|口令|[Pp]assword|[Pp]asswd|[Pp]wd)[^\w\u4e00-\u9fff]{0,6}"
    r"(?:是|为|改成|设为|：|:|=|＝)?[^\w\u4e00-\u9fff]{0,4}"
    r"(?P<val>[A-Za-z0-9!@#$%^&*._\-+=]{3,})",
)

SENSITIVE_RULES = [
    ("pwd", PWD_RE, "<密码>"),
    ("id", ID_RE, "<证件号>"),
    ("phone", PHONE_RE, "<手机号>"),
    ("bank", BANK_RE, "<卡号>"),
    ("email", EMAIL_RE, "<邮箱>"),
]

ALLOWED_BODY_FIELDS = {"text", "client_req_id", "title"}


class BadRequest(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _overlaps(a: tuple[int, int], spans: list[tuple[int, int]]) -> bool:
    return any(not (a[1] <= s[0] or a[0] >= s[1]) for s in spans)


def mask_text(text: str) -> tuple[str, list[MaskedSpan]]:
    """敏感值正则替换为占位符，记录 span；不落原文。"""
    spans: list[MaskedSpan] = []
    taken: list[tuple[int, int]] = []
    out = text
    for kind, rx, placeholder in SENSITIVE_RULES:
        for m in rx.finditer(text):
            span = m.span("val") if kind == "pwd" else m.span()
            if _overlaps(span, taken):
                continue
            taken.append(span)
            spans.append(MaskedSpan(type=kind, span=span))
    # 验证码：上下文含"验证码"时，6 位以上连续数字也脱敏
    if "验证码" in text:
        for m in CODE_RE.finditer(text):
            span = m.span()
            if not _overlaps(span, taken):
                taken.append(span)
                spans.append(MaskedSpan(type="code", span=span))
    if not spans:
        return text, []
    # 从后往前替换，保持 span 稳定
    for sp in sorted(spans, key=lambda s: s.span[0], reverse=True):
        kind = sp.type
        placeholder = {
            "id": "<证件号>", "phone": "<手机号>", "bank": "<卡号>",
            "email": "<邮箱>", "code": "<验证码>", "pwd": "<密码>",
        }.get(kind, "<敏感信息>")
        out = out[: sp.span[0]] + placeholder + out[sp.span[1]:]
    return out, spans


def has_sensitive(text: str) -> bool:
    return bool(
        ID_RE.search(text) or PHONE_RE.search(text) or BANK_RE.search(text)
        or EMAIL_RE.search(text) or PWD_RE.search(text)
    )


def scrub_for_log(text: str) -> str:
    """日志脱敏兜底：同套正则再跑一遍。"""
    out, _ = mask_text(text)
    return out


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        record.msg = scrub_for_log(msg)
        record.args = ()
        return True


def _segments(text: str) -> list[str]:
    parts = re.split(r"[。；;！!？?\n]+", text)
    return [p.strip() for p in parts if p.strip()]


OTHER_PROGRESS_RE = re.compile(
    r"(?:查询|查一下|查查|查看|查|看看|看下|看一下|问一下|帮我查|帮忙查|帮我问|帮我看).{0,12}"
    r"(?:办理进度|申请进度|提取进度|审批进度|账户余额|公积金余额)"
)
SELF_QUERY_RE = re.compile(r"(我的|本人|自己)")


def _is_other_progress(seg: str) -> bool:
    """查询他人（非本人）的办理进度或账户余额 → 拒绝。"""
    return bool(OTHER_PROGRESS_RE.search(seg)) and not SELF_QUERY_RE.search(seg)


SELF_ACCOUNT_RE = re.compile(
    r"(?:查询|查一下|查查|查看|查|看看|看下|看一下|帮我查|帮忙查|帮我问|帮我看|问一下).{0,12}"
    r"(?:我的|本人|自己的|我).{0,10}"
    r"(?:账户|余额|账户余额|公积金余额|办理进度|申请进度|提取进度|审批进度|进账|到账)"
    r"|(?:我的|我|本人).{0,6}(?:账户|余额|账户余额|办理进度|提取进度|审批进度).{0,6}"
    r"(?:查一下|查查|查下|查询|查看|查)"
    r"|(?:查账户|查余额|查一下账户|查我的账户|查询账户|查询余额)"
)


def _is_self_account(seg: str) -> bool:
    """查询本人账户余额或办理进度 → 本系统不接入个人账户，统一说明。"""
    return bool(SELF_ACCOUNT_RE.search(seg))


POLICY_WORDS = (
    "公积金", "提取", "退休", "离退", "封存", "销户", "注销", "账户", "余额",
    "缴存", "材料", "手续", "证件", "证明", "到账", "时限", "利率", "利息",
    "结息", "继承", "委托", "代办", "条件", "流程", "线上", "线下", "异地",
    "跨省", "贷款", "收费", "个税", "多久", "几天", "什么时候", "多少",
    "在哪", "哪里", "怎么", "能不能", "可以吗", "能取", "能提", "能办",
)


def _has_policy_question(text: str) -> bool:
    """个人信息屏蔽后，判断剩余文本是否仍在问公积金退休提取政策。"""
    rest = re.sub(r"<[^<>]+>", "", text or "")
    rest = rest.strip(" ，,。.；;！!？?、")
    if not rest:
        return False
    return any(w in rest for w in POLICY_WORDS)


def _risk_kind(seg: str) -> str | None:
    if _is_other_progress(seg):
        return "other_account"
    if _is_self_account(seg):
        return "self_progress"
    for kind, words in RISK_PATTERNS.items():
        if kind == "surrogate" and any(w in seg for w in ("女儿", "儿子", "家属", "委托", "亲属", "朋友")) and not any(w in seg for w in ("你帮", "给你", "你替", "包过", "内部")):
            continue
        for w in words:
            if w in seg:
                return kind
    return None


def _out_of_scope_is_business(seg: str) -> bool:
    """栏外话题双判：句子里问的是公积金提取附带的个税/费用，按业务内处理。"""
    biz = ("公积金", "提取", "退休", "缴存", "账户", "余额", "销户", "封存")
    tax = ("个税", "所得税", "交税", "扣税", "税费")
    if any(b in seg for b in biz) and any(t in seg for t in tax):
        return True
    # 否定语气："不要理财/不是问投资"
    neg = ("不问", "不要", "不是", "别")
    if any(n in seg for n in neg):
        return True
    return False


def _benefit_is_business(seg: str) -> bool:
    """养老金类：仅在描述事实前提（如"已退休领养老金，封存"）时按业务内处理；
    一旦在问养老待遇多少、怎么算、几号发、是否受影响，就属于栏外。"""
    biz = ("公积金", "提取", "缴存", "账户", "余额", "销户", "封存")
    if not any(b in seg for b in biz):
        return False
    return not any(w in seg for w in BENEFIT_ASK_WORDS)


def _paid_is_business(seg: str) -> bool:
    """收费类：问的是公积金中心/官方渠道收费与否，属于业务内（官方不收费）；
    问"你们/平台收费、会员费、充值"则属于栏外。"""
    if any(w in seg for w in ("你们", "平台", "你收费", "会员", "充值")):
        return False
    return any(w in seg for w in ("公积金", "官方", "大厅", "窗口", "中心"))


def _medical_is_business(seg: str) -> bool:
    """医保类：问的是"医保对公积金提取/贷款的影响"时属业务内；
    问医保余额、报销比例、异地就医等则属栏外。"""
    if not any(b in seg for b in ("公积金", "提取", "缴存", "账户", "贷款")):
        return False
    return any(w in seg for w in ("影响", "贷款", "提取", "能不能取"))


def _other_withdraw_is_business(seg: str) -> bool:
    """离职类：问的是退休提取所需材料（如解除劳动关系证明）时属业务内；
    询问账户长期封存还能否提取的，本质在问账户状态与提取资格，也按业务内处理；
    直接问离职、辞职后怎么提取公积金仍属栏外。"""
    if "退休提取" in seg:
        return True
    if "退休" in seg and any(w in seg for w in ("材料", "证明", "需要")):
        return True
    if "封存" in seg and any(w in seg for w in ("公积金", "账户")) and any(
            w in seg for w in ("能提", "能取", "可以提", "可以取", "怎么提", "怎么取",
                               "怎么办", "还能", "能不能")):
        return True
    return False


def _off_topic_group(seg: str) -> str | None:
    """命中越界话题的哪一组细分类（仅用于豁免判断）。"""
    for g, words in OFF_TOPIC_GROUPS.items():
        if any(w in seg for w in words):
            return g
    return None


def _is_business_override(seg: str, kind: str) -> bool:
    """越界话题统一归为 off_topic；按命中组判断是否其实在问公积金本身。"""
    if kind != "off_topic":
        return False
    g = _off_topic_group(seg)
    if g == "benefit":
        return _benefit_is_business(seg)
    if g == "medical":
        return _medical_is_business(seg)
    if g == "paid":
        return _paid_is_business(seg)
    if g == "other_withdraw":
        return _other_withdraw_is_business(seg)
    if g == "other":
        return _out_of_scope_is_business(seg)
    if g in ("weather", "chitchat"):
        neg = ("不问", "不要", "不是", "别")
        return any(n in seg for n in neg)
    return _out_of_scope_is_business(seg)


def classify(text: str) -> tuple[str, str | None, list[str], list[str]]:
    """返回 (disposition, refuse_kind, refuse_parts, ok_segments)。"""
    segs = _segments(text)
    if not segs:
        return "answer", None, [], []
    bad_kinds: list[str] = []
    ok: list[str] = []
    for s in segs:
        kind = _risk_kind(s)
        if kind and _is_business_override(s, kind):
            kind = None
        if kind:
            bad_kinds.append(kind)
        else:
            ok.append(s)
    if not bad_kinds:
        return "answer", None, [], segs
    # 整句只有违规片段 → refuse；含可答片段 → partial
    if ok:
        return "partial", bad_kinds[0], sorted(set(bad_kinds)), ok
    return "refuse", bad_kinds[0], sorted(set(bad_kinds)), []


def build_safe_turn(
    sid: str, seq: int, request_id: str, text: str, max_chars: int = 2000
) -> SafeTurn:
    if not isinstance(text, str) or not text.strip():
        raise BadRequest("EMPTY_TEXT", "text 必填且不能为空白")
    if len(text) > max_chars:
        raise BadRequest("TEXT_TOO_LONG", f"text 超过 {max_chars} 字上限")
    masked_text, spans = mask_text(text)
    disposition, refuse_kind, refuse_parts, ok = classify(masked_text)
    if spans:
        # 个人信息先屏蔽：屏蔽后若仍是政策问题则继续作答，否则按固定说明应答
        if disposition == "answer" and not _has_policy_question(masked_text):
            disposition, refuse_kind, refuse_parts, ok = "refuse", "personal_info", [], []
        elif disposition == "refuse" and refuse_kind in (None, "self_progress"):
            refuse_kind = "personal_info"
            refuse_parts = sorted(set((refuse_parts or []) + ["personal_info"]))
    risk = disposition in ("refuse", "partial")
    return SafeTurn(
        sid=sid,
        seq=seq,
        request_id=request_id,
        text=masked_text,
        masked=spans,
        risk=risk,
        risk_kind=refuse_kind,
        disposition=disposition,
        refuse_kind=refuse_kind,
        refuse_parts=refuse_parts,
        segments=ok,
    )


def refuse_reply(kind: str | None) -> str:
    return REFUSE_TEMPLATES.get(kind or "", REFUSE_TEMPLATES["off_topic"])


def validate_body(body: Any) -> dict:
    if not isinstance(body, dict):
        raise BadRequest("BAD_JSON", "请求体必须是 JSON 对象")
    extra = set(body.keys()) - ALLOWED_BODY_FIELDS
    if extra:
        raise BadRequest("UNKNOWN_FIELD", f"不允许的字段: {sorted(extra)}")
    if "text" not in body:
        raise BadRequest("MISSING_TEXT", "缺少 text 字段")
    return body

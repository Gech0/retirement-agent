"""规则层：词表标注 + 否定词 + 相对时间 + 疑问/假设标记；输出 FactPatch（不改写原文）。"""
from __future__ import annotations

import re
from datetime import date

from app.lexicon import (
    ASSUME_WORDS, CITY_ALIASES, KEYWORD_MAP, NEGATION_WORDS, RELATIVE_TIME,
    UNKNOWN_CITY_STOP_PREFIX, UNKNOWN_CITY_STOP_TAIL,
)
from app.models import FactOp, FactPatch, SafeTurn

QUESTION_WORDS = ("吗", "呢", "怎么", "如何", "能不能", "可不可以", "可以吗", "是否", "多久", "多少", "哪", "?"
                  "？")
CITY_RX = re.compile("(" + "|".join(sorted(CITY_ALIASES, key=len, reverse=True)) + ")")
UNKNOWN_CITY_RX = re.compile(r"([\u4e00-\u9fa5]{2,3})市")
RETIRED_POS = ("退休了", "已退休", "已经退休", "刚退休", "刚刚退休", "新近退休",
               "刚办完退休", "刚办退休", "办完退休", "办理了退休", "办了退休",
               "退休手续办", "退下来了", "刚退下来")
RETIRED_NEG = ("没退休", "未退休", "还没有退休", "没办退休", "没办理退休", "还没退")
RETIRE_TYPE = {"内退": "internal", "内部退养": "internal", "病退": "illness",
               "提前退休": "early", "提前退": "early", "正常退休": "normal"}
ACCOUNT_SEALED = ("封存",)
LOAN_UNSETTLED = ("未结清", "未还清", "没还清", "没有还清", "尚未还清", "没结清",
                  "贷款没还", "贷款未还", "还有贷款", "公积金贷款没", "贷款未结清")
# 明确否定贷款/已还清的表述（须先于 LOAN_UNSETTLED 判断，避免“没有未结清贷款”被反向命中）
LOAN_CLEAR_RE = re.compile(
    r"(?:没有|没|无)(?:任何)?(?:未结清|未还清|尚未还清|没还清|没有还清)?的?(?:公积金)?贷款"
    r"|(?:公积金)?贷款(?:已经|已|都|早就|全部)?(?:还清|结清|还完了|还掉了)"
    r"|(?:从来没|从没|没有|没)贷过款?"
)
COURT_FROZEN = ("查封", "冻结", "追缴", "法院")

# 未来退休时点（尚未办理退休，现在不能提取）
FUTURE_YEAR_RETIRE_RE = re.compile(
    r"(?P<year>20\d{2})\s*年(?:\s*(?P<month>\d{1,2})\s*月(?:份)?)?"
    r"[^，。；;？！?]{0,6}?(?:才|将|要|准备|计划|打算|就)?\s*(?:办理退休|办退休|退休)"
)
FUTURE_REL_RETIRE_RE = re.compile(
    r"(?P<rel>大后年|后年|明年)(?:\s*(?P<month>\d{1,2})\s*月(?:份)?)?"
    r"[^，。；;？！?]{0,6}?(?:才|将|要|准备|计划|打算)?\s*(?:办理退休|办退休|退休)"
)
FUTURE_YEARS_RETIRE_RE = re.compile(
    r"还有\s*(?P<n>\d{1,2})\s*年[^，。；;？！?]{0,6}?(?:才|就)?\s*(?:办理退休|办退休|退休)"
)
REL_YEAR_OFFSET = {"明年": 1, "后年": 2, "大后年": 3}
RELATION = {"我爸妈": "parents", "爸妈": "parents", "父母": "parents", "我父母": "parents",
            "我爸": "father", "父亲": "father", "我妈": "mother", "母亲": "mother",
            "我哥": "sibling", "我姐": "sibling", "我爷爷": "grandparent", "我奶奶": "grandparent",
            "本人": "self", "我自己": "self"}


def _negated(text: str, idx: int, word_len: int) -> bool:
    """检查词前 4 字内是否有否定词。"""
    window = text[max(0, idx - 4): idx]
    return any(n in window for n in NEGATION_WORDS)


def _planned_retire(text: str, query_date) -> tuple[str | None, str | None]:
    """解析“未来才退休”的表述，返回 (规范化拟退休时间描述, 原词)。晚于当日才算未来。"""
    m = FUTURE_YEAR_RETIRE_RE.search(text)
    if m:
        year = int(m.group("year"))
        month = m.group("month")
        try:
            d = date(year, int(month) if month else 1, 1)
        except ValueError:
            d = date(year, 1, 1)
        if query_date is None or d > query_date:
            label = f"{year}年" + (f"{int(month)}月" if month else "")
            return label, m.group(0)
    m = FUTURE_REL_RETIRE_RE.search(text)
    if m and query_date is not None:
        try:
            year = query_date.year + REL_YEAR_OFFSET[m.group("rel")]
            month = m.group("month")
            d = date(year, int(month) if month else 1, 1)
        except ValueError:
            d = None
        if d and d > query_date:
            return m.group("rel"), m.group(0)
    m = FUTURE_YEARS_RETIRE_RE.search(text)
    if m and query_date is not None:
        years = int(m.group("n"))
        if years >= 1:
            return f"约{years}年后", m.group(0)
    return None, None


def annotate(turn: SafeTurn, query_date=None) -> FactPatch:
    text = turn.text
    ops: list[FactOp] = []
    seen_keys: set[tuple[str, str]] = set()

    def add(key: str, value, certainty="confirmed", span=None, subject="self"):
        if (subject, key) in seen_keys:
            return
        seen_keys.add((subject, key))
        ops.append(FactOp(op="add", subject=subject, key=key, value=value,
                          certainty=certainty, span=span, source="rule"))

    # 关系
    for w, rel in RELATION.items():
        if w in text:
            add("relation", rel, span=w)
            break

    # 城市（只认表内别名；工作地/退休地等仅进 hints，不写 fund_city）
    hint_markers = ("工作", "上班", "总部", "现住", "住在", "退休地", "户籍")
    matches = list(CITY_RX.finditer(text))
    explicit = []
    possible = []
    for m in matches:
        before = re.split(r"[，。；,;]", text[:m.start()])[-1]
        after = re.split(r"[，。；,;]", text[m.end():])[0]
        city = CITY_ALIASES[m.group()]
        if re.search(r"(缴存|缴在|交在|公积金在|中心在|归).{0,4}$", before) or re.search(r"^(?:市)?(?:中心|缴存|交的|缴的)", after):
            explicit.append((city, m.group()))
        elif any(h in before[-6:] or h in after[:6] for h in hint_markers):
            ops.append(FactOp(op="add", key="city_hint", value=city, certainty="hint", span=m.group(), source="rule"))
        else:
            possible.append((city, m.group()))
    chosen = explicit or possible
    if len(set(c for c, _ in chosen)) == 1:
        add("fund_city", chosen[0][0], span=chosen[0][1])
    elif not matches:
        um = UNKNOWN_CITY_RX.search(text)
        if um and um.group(1)[0] not in UNKNOWN_CITY_STOP_PREFIX and um.group(1)[-1] not in UNKNOWN_CITY_STOP_TAIL:
            add("fund_city", um.group(1), span=um.group())

    # 退休状态
    planned_label, planned_span = _planned_retire(text, query_date)
    if planned_label:
        # 计划在未来退休：尚未办理退休手续，不能算“已退休”
        add("retired", False, span=planned_span)
        ops.append(FactOp(op="add", key="_planned_retire", value=planned_label,
                          certainty="confirmed", span=planned_span, source="rule"))
    elif any(w in text for w in RETIRED_NEG):
        add("retired", False, span=next(w for w in RETIRED_NEG if w in text))
    elif any(w in text for w in RETIRED_POS):
        add("retired", True, span=next(w for w in RETIRED_POS if w in text))

    # 退休类型
    for w, v in RETIRE_TYPE.items():
        if w in text:
            add("retire_type", v, span=w)
            break

    # 关键词表（只标注，不自动改写；否定词影响取值）
    for w, key in KEYWORD_MAP.items():
        if w in text:
            idx = text.index(w)
            neg = _negated(text, idx, len(w))
            if key == "account_state":
                add("account_sealed", (not neg) if w in ACCOUNT_SEALED else neg,
                    certainty="confirmed", span=w)
            elif key == "loan_clear":
                pass  # 贷款表述统一在下方解析，避免关键词表双向命中
            elif key == "court_frozen":
                add("court_frozen", not neg, span=w)
            elif key == "retire_type":
                v = RETIRE_TYPE.get(w)
                if v:
                    add("retire_type", v, span=w)
            elif key == "transfer_status":
                add("transfer_status", not neg, span=w)

    # 商业贷款不等同于公积金贷款，不据此判定公积金贷款状态
    if "商贷" not in text or "公积金贷款" in text:
        m_clear = LOAN_CLEAR_RE.search(text)
        if m_clear:
            add("loan_unsettled", False, span=m_clear.group(0))
        else:
            hit = next((w for w in LOAN_UNSETTLED if w in text), None)
            if hit:
                add("loan_unsettled", True, span=hit)

    # 单位灭失（仅标注，禁自动填 sealed）
    for w in ("工厂没了", "厂子倒了", "老厂黄了", "单位破产", "单位撤销", "单位没了", "单位灭失"):
        if w in text:
            add("unit_status", "gone", span=w)
            break

    # 假设标记
    if any(w in text for w in ASSUME_WORDS):
        ops.append(FactOp(op="infer", key="_assumed", value=True, certainty="hint",
                          span=next(w for w in ASSUME_WORDS if w in text), source="rule"))

    # 更正/撤回
    if any(w in text for w in ("刚才说错", "说错了", "更正", "改一下", "不是", "收回", "撤回")):
        # 由上层结合上下文定位被更正字段；这里打标
        ops.append(FactOp(op="correct", key="_correction", value=True, certainty="confirmed",
                          source="rule"))
        # 被更正的字段以 correct 落库，触发旧事实与旧引用清理
        corrected = {"fund_city", "retired", "account_sealed", "loan_unsettled",
                     "court_frozen", "retire_type", "relation", "handle_city"}
        for i, op in enumerate(ops):
            if op.key in corrected and op.op == "add":
                ops[i] = op.model_copy(update={"op": "correct"})

    # 相对时间
    for w, off in RELATIVE_TIME.items():
        if w in text:
            ops.append(FactOp(op="add", key="time_hint", value=w, certainty="hint",
                              span=w, source="rule"))
            break

    # 疑问
    if any(q in text for q in QUESTION_WORDS):
        ops.append(FactOp(op="add", key="_question", value=True, source="rule"))

    return FactPatch(ops=ops)

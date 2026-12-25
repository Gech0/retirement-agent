"""路由：fact_state 已确认快照 + 本轮 FactPatch → Scope。"""
from __future__ import annotations

import re
from datetime import date

from app.lexicon import CITY_ALIASES
from app.models import FactPatch, Scope, SafeTurn

COMPARE_RE = re.compile(r"(和|与|跟|对比|比较|哪个城市|两地)")
QUESTION_TYPE_MAP = {
    "提取": "withdraw", "能不能取": "withdraw", "可以取": "withdraw",
    "能取多少": "amount", "多少钱": "amount", "金额": "amount",
    "销户": "close_account", "时限": "timeline", "多久": "timeline",
    "材料": "materials", "路径": "path", "进度": "progress", "封存": "account_state",
}


def build_scope(
    turn: SafeTurn,
    fact_state: dict[str, dict],
    patch: FactPatch,
    query_date: date,
    city_whitelist: set[str],
) -> Scope:
    """地区取值优先级：显式缴存地 > 已确认 fund_city > 缺省（只答全国共性）。"""
    # 事实状态两种结构：存储层返回平铺 {key: {...}}，按主语分组时为 {"self": {key: {...}}}
    raw = {k: dict(v) for k, v in fact_state.items()}
    if isinstance(raw.get("self"), dict):
        subj_state = {k: dict(v) for k, v in raw["self"].items()}
    else:
        subj_state = raw
    # 先应用 patch 到工作快照（当前只处理本人主体）
    for op in patch.ops:
        if (op.subject or "self") != "self":
            continue
        if op.op in ("add", "correct", "infer"):
            subj_state[op.key] = {
                "value": op.value, "certainty": op.certainty, "source": op.source,
            }
        elif op.op == "retract":
            subj_state.pop(op.key, None)
    fund_city = None
    city_known = True
    for op in patch.ops:
        if op.key == "fund_city" and op.value:
            fund_city = op.value
    if not fund_city:
        v = subj_state.get("fund_city", {}).get("value")
        if v:
            fund_city = v
    if fund_city:
        fund_city = CITY_ALIASES.get(fund_city, fund_city)
        if fund_city not in city_whitelist:
            city_known = False

    text = turn.text
    hints: dict = {}
    for op in patch.ops:
        if op.key in ("city_hint", "time_hint", "unit_status"):
            hints[op.key] = op.value
    # 工作地/退休地/现住地只进 hints
    for w, city in CITY_ALIASES.items():
        if w in text and re.search(r"(工作|上班|总部|现住|住在|退休地).{0,4}" + re.escape(w), text):
            hints.setdefault("residence_city", city)

    question_type = "general"
    for k, v in QUESTION_TYPE_MAP.items():
        if k in text:
            question_type = v
            break

    dual_city = False
    if COMPARE_RE.search(text):
        cities_in_text = {CITY_ALIASES[m] for m in CITY_ALIASES if m in text}
        if len(cities_in_text) >= 2:
            dual_city = True

    # 需追问项（≤2）：由规则层与决策层共同决定，这里只做缺城提示
    clarify: list[str] = []
    for op in patch.ops:
        if op.key == "relation" and op.value and op.value != "self":
            clarify.append("relation")

    return Scope(
        subject="self",
        fund_city=fund_city,
        query_date=query_date,
        business="retire_withdraw",
        question_type=question_type,
        dual_city=dual_city,
        clarify=clarify,
        hints=hints,
        city_known=city_known,
    )

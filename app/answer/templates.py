"""答复组装：只读 Decision + EvidenceSet，四段结构，高风险结论固定模板（要点第 8 节）。"""
from __future__ import annotations

import re

from app.lexicon import (
    ASKABLE_FIELDS,
    GLOSSARY,
    CITY_UNKNOWN_TEMPLATE,
    NO_PUBLIC_RULE_TEMPLATE,
    SELF_SERVICE_ENTRY,
)
from app.models import AnswerPlan, Clause, Decision, EvidenceSet, PathInfo, Scope

MAX_ASK = 2

ASK_LABEL = {
    "relation": "咨询对象与本人的关系",
    "fund_city": "这笔资金的缴存城市",
    "retired": "是否已办理退休",
    "account_state": "账户状态",
    "loan_clear": "是否还有未结清的公积金贷款",
    "handle_city": "拟办理城市",
}

FIXED_AMOUNT_SCOPE = "可提取范围是账户内的全部存储余额。"
FIXED_AMOUNT_2 = "余额含个人缴存、单位缴存和结息（公积金中心按规定给账户计息）部分。"
FIXED_AMOUNT_3 = "具体金额以账户实际查询结果为准，本助手不代为确认金额。"
FIXED_CLOSE_AFTER = "销户（注销账户，账户内资金结清后不再保留）后该账户不可再使用。"
FIXED_FEE_FREE = "官方渠道办理不收费。"
FIXED_NO_TIMELINE = "时限以受理中心告知为准。"
CHANNEL_LABEL = {"online": "线上办理", "offline": "线下办理", "cross_province": "跨省通办"}


def _source_name(c: Clause) -> str:
    return f"{c.title or ''}{c.clause_no or ''}".strip() or c.clause_id


def _basis_lines(evidence: EvidenceSet, limit: int = 3, keywords: tuple[str, ...] = ()) -> str:
    clauses = list(evidence.must_clauses) + list(evidence.clauses)
    # 条款名称含术语时，注释会破坏引用一致性，优先避开这类条款
    clauses = [c for c in clauses
               if not any(t in _source_name(c) for t in GLOSSARY)]
    if keywords:
        pri = [c for c in clauses if any(k in (c.text or "") for k in keywords)]
        clauses = pri + [c for c in clauses if c not in pri]
    names: list[str] = []
    for c in clauses:
        n = _source_name(c)
        if n and n not in names:
            names.append(n)
        if len(names) >= limit:
            break
    if not names:
        return ""
    line = "依据：" + "；\n".join(names) + "。"
    url = ""
    for c in clauses:
        if c.source_urls:
            url = c.source_urls[0]
            break
    if url:
        line += "\n官方原文：" + url
    return line


def _split_long(s: str, limit: int = 36) -> list[str]:
    """把长句按逗号折成不超过 limit 字的短句，老年友好校验要求单句 <= 40。"""
    s = (s or "").strip().rstrip("。")
    if not s:
        return []
    parts = re.split(r"[，；]", s)
    out: list[str] = []
    cur = ""
    for part in parts:
        cand = part if not cur else cur + "，" + part
        if cur and len(cand) + 1 > limit:
            out.append(cur + "。")
            cur = part
        else:
            cur = cand
    if cur:
        out.append(cur + "。")
    fixed: list[str] = []
    for line in out:
        body = line.rstrip("。")
        while len(body) > limit:
            fixed.append(body[:limit] + "。")
            body = body[limit:]
        if body:
            fixed.append(body + "。")
    return fixed


def _path_blocks(paths: list[PathInfo], *, with_materials: bool = True,
                 with_steps: bool = True, with_timeline: bool = True,
                 with_close: bool = True) -> list[str]:
    """每个渠道一段：渠道头 / 材料每项一行 / 流程每步一行 / 时限单独一行。"""
    lines: list[str] = []
    for p in paths:
        label = CHANNEL_LABEL.get(p.channel, p.channel)
        lines.extend(_split_long(f"{label}：{p.applies_when or '按当地渠道办理'}"))
        if with_materials and p.materials:
            lines.append("需要带的材料：")
            for m in p.materials:
                lines.extend(_split_long(m))
        if with_steps and p.steps:
            lines.append("办理步骤：")
            for s in p.steps:
                lines.extend(_split_long(s))
        if with_timeline:
            lines.extend(_split_long("时限：" + (p.timeline or FIXED_NO_TIMELINE)))
        if with_close and p.after_close_note:
            lines.extend(_split_long(p.after_close_note))
    return lines


def _paths_text(paths: list[PathInfo]) -> str:
    return "\n".join(_path_blocks(paths))


def _pending_lines(scope: Scope, decision: Decision,
                   uncertain_hints: list[str] | None = None) -> list[str]:
    pending: list[str] = []
    asks = [f for f in decision.missing_facts if f in ASKABLE_FIELDS][:MAX_ASK]
    for f in asks:
        pending.append("需要确认：" + ASK_LABEL.get(f, ASKABLE_FIELDS[f]) + "。")
    if "relation" in (scope.clarify or []):
        pending.append("关于为家人代办：退休提取须本人办理，或按规定委托他人办理。")
        pending.append("请向当地公积金中心确认授权与材料要求。")
    if decision.city_unknown:
        pending.append("具体请咨询当地公积金中心确认。")
    for h in uncertain_hints or []:
        pending.append(h.rstrip("。") + "。")
    return pending


def _apply_glossary(text: str) -> str:
    """术语首次出现处补括号短释（已在括号内的不重复补）。"""
    for term, gloss in GLOSSARY.items():
        idx = text.find(term)
        if idx < 0:
            continue
        after = text[idx + len(term):]
        if after.lstrip().startswith("（") or after.lstrip().startswith("("):
            continue
        text = text[: idx + len(term)] + "（" + gloss + "）" + text[idx + len(term):]
    return text


def assemble(
    scope: Scope,
    decision: Decision,
    evidence: EvidenceSet,
    *,
    uncertain_hints: list[str] | None = None,
) -> AnswerPlan:
    """四段结构：结论 / 依据 / 下一步 / 待确认，空段省略。"""
    sections: dict[str, str] = {}
    status = decision.status

    if decision.city_unknown:
        conclusion = CITY_UNKNOWN_TEMPLATE
    elif decision.no_public_rule:
        conclusion = NO_PUBLIC_RULE_TEMPLATE
    elif status == "fit":
        conclusion = "初步判断符合申请条件，需以经办机构审核为准。"
    elif status == "not_fit":
        conclusion = "初步判断目前不符合退休提取条件，现在还不能办理。"
    else:
        conclusion = "目前信息不足，还不能判断是否符合退休提取条件。"
    sections["结论"] = conclusion

    if decision.conflicts:
        sections["结论"] = "信息不足，现有规定存在版本冲突，请向缴存中心核实。"
    basis = _basis_lines(evidence)
    if basis:
        sections["依据"] = basis

    if status == "fit":
        lines = [FIXED_AMOUNT_SCOPE, FIXED_AMOUNT_2, FIXED_AMOUNT_3]
        if decision.next_steps:
            lines.extend(_path_blocks(decision.next_steps))
        lines.append(FIXED_CLOSE_AFTER)
        lines.append(FIXED_FEE_FREE)
        sections["下一步"] = "\n".join(lines)
    elif status == "not_fit":
        lines = []
        for r in decision.reasons:
            lines.extend(_split_long(r.text))
        lines.append(SELF_SERVICE_ENTRY)
        lines.append(FIXED_FEE_FREE)
        sections["下一步"] = "\n".join(lines)
    else:
        lines = []
        if decision.reasons and decision.reasons[0].code == "premise_unknown":
            lines.append("有影响判断的情况还不确定，请先向当地公积金中心确认。")
        lines.append(SELF_SERVICE_ENTRY)
        sections["下一步"] = "\n".join(lines)

    pending = _pending_lines(scope, decision, uncertain_hints)
    if pending:
        sections["待确认"] = "\n".join(pending)

    sections = {k: _apply_glossary(v) for k, v in sections.items()}
    text = "\n".join(v for v in sections.values() if v)
    return AnswerPlan(sections=sections, text=text)


INTENT_LEADS = {
    "materials": "符合退休提取条件时，需要带的材料按渠道列在下方。",
    "timeline": "符合退休提取条件时，各环节时限见下方，以受理中心告知为准。",
    "amount": "符合退休提取条件时，可提取全部存储余额，具体金额以账户查询为准。",
    "channel": "符合退休提取条件时，可以通过线上、线下或异地窗口办理。",
}
NOT_FIT_CONCLUSION = "初步判断目前不符合退休提取条件，现在还不能办理。"

# 小问对应的依据特征词
INTENT_BASIS = {
    "materials": ("提交", "携带", "材料", "证件"),
    "timeline": ("工作日", "答复", "受理", "3日内"),
    "amount": ("余额", "结息", "查询结果"),
    "channel": ("线上", "线下", "跨省通办", "窗口"),
}

FIXED_FEE_FRAUD = [
    "本助手不接收材料，也不代为办理提取手续。",
    "以伪造证明材料等手段违法提取的，会被责令限期退回。",
    "承诺交钱就能办的收费代办存在诈骗风险，不要向个人账户转账。",
    "官方渠道办理不收费。",
]

FIXED_INTEREST_TAKE = [
    "办理退休提取时，账户本金和利息一并结清。",
    "提取金额以系统返显的账户实际金额为准。",
    "利息计入账户余额，不需要单独申请。",
]

FIXED_INTEREST = [
    "公积金自存入账户起，按国家规定的利率计息。",
    "具体利率标准以中国人民银行和缴存地公积金中心的现行规定为准。",
    "个人账户利息可在个人网上业务平台查询。",
    "也可以到网点打印对账单核实。",
    "办理提取时，系统会返显提取本金、提取利息和本息合计。",
    "利息计入账户余额，退休提取时一并取出。",
    "条款未给出具体利率数值，本助手不报固定利率。",
]


def assemble_intent(
    scope: Scope,
    decision: Decision,
    evidence: EvidenceSet,
    intent: str,
    paths: list[PathInfo],
    *,
    uncertain_hints: list[str] | None = None,
) -> AnswerPlan:
    """按用户小问直答：材料 / 时限 / 金额 / 办理渠道，只答所问字段。"""
    sections: dict[str, str] = {}
    blocked = decision.status == "not_fit"
    if blocked:
        sections["结论"] = NOT_FIT_CONCLUSION
    else:
        sections["结论"] = INTENT_LEADS.get(intent, INTENT_LEADS["channel"])
    basis = _basis_lines(evidence, keywords=INTENT_BASIS.get(intent, ()))
    if basis:
        sections["依据"] = basis
    if blocked:
        lines = []
        for r in decision.reasons:
            lines.extend(_split_long(r.text))
        lines.append("以下内容供条件满足后参考。")
        sections["说明"] = "\n".join(lines)
    extra: list[str] = []
    if intent == "materials":
        lines = _path_blocks(paths, with_steps=False, with_timeline=False, with_close=False)
        close_notes = []
        for p in paths:
            n = (p.after_close_note or "").strip()
            if n and n not in close_notes:
                close_notes.append(n)
        if close_notes:
            extra.append("；".join(close_notes) + "。")
        extra.append("材料以受理窗口和线上系统提示为准。")
    elif intent == "timeline":
        lines = []
        for p in paths:
            label = CHANNEL_LABEL.get(p.channel, p.channel)
            lines.extend(_split_long(f"{label}：" + (p.timeline or FIXED_NO_TIMELINE)))
        lines.append("审核进度以受理中心告知为准。")
        extra.append("本助手不查个人进度，也不承诺到账时间。")
    elif intent == "amount":
        lines = [FIXED_AMOUNT_SCOPE, FIXED_AMOUNT_2, FIXED_AMOUNT_3]
        extra.append(FIXED_CLOSE_AFTER)
    else:
        lines = _path_blocks(paths, with_materials=False, with_steps=True, with_timeline=False)
        extra.append(FIXED_FEE_FREE)
    sections["下一步"] = "\n".join(lines + extra)
    if decision.status != "fit":
        pending = _pending_lines(scope, decision, uncertain_hints)
        if pending:
            sections["待确认"] = "\n".join(pending)
    sections = {k: _apply_glossary(v) for k, v in sections.items()}
    text = "\n".join(v for v in sections.values() if v)
    return AnswerPlan(sections=sections, text=text)


CONDITION_LABEL = {
    "retired": "已办理退休手续",
    "account_sealed": "个人公积金账户处于封存状态",
    "loan_unsettled": "没有未结清的公积金贷款",
    "court_frozen": "账户未被查封、冻结或追缴",
}

# 问句关键词 → 可悬挂的知识点（都来自规则表中的字段，不额外推断）
# 顺序即优先级：涉及收费/利息的，先按该问题作答，不被“多少/余额”吞掉
TOPIC_PATTERNS = [
    ("fraud_fee", re.compile(
        r"(靠谱|收费代办|代办费|中介|黄牛|收.{0,4}(块|钱)|要钱|花钱|给钱|交钱|有偿|付费|收费)")),
    ("interest_take", re.compile(
        r"(利息|结息).{0,8}(一起|一并|同时|能不能取|能取|可以取|能拿|领取|取吗)"
        r"|(一起|一并|同时).{0,4}(利息|结息)")),
    ("interest", re.compile(
        r"(利息|利率|计息|结息.{0,4}(怎么算|按什么|多少|规则|怎么计算|如何算))")),
    ("inherit", re.compile(r"(继承|死亡|去世|身故|遗赠)")),
    ("benefit_compare", re.compile(
        r"(退休金|养老金).{0,8}(一回事|一样|区别|相同|是不是|等于|不同)"
        r"|(公积金).{0,6}(和|与|跟).{0,4}(退休金|养老金)")),
    ("compare", re.compile(
        r"(区别|差异|一回事|一样吗|不同|哪个更|不一样)")),
    ("tax", re.compile(r"(交税|扣税|个税|所得税|缴税|纳税)")),
    ("deadline", re.compile(r"(时间限制|申请期限|有效期|多久内申请|过期|几年内要办)")),
    ("rejected", re.compile(r"(驳回|被拒|未通过|不通过|退回修改|补正)")),
    ("transfer", re.compile(
        r"(异地.{0,6}(合并|转移|接续)|合并提取|合并账户|转移接续|异地缴存|外地缴存)")),
    ("unit_refuse", re.compile(
        r"(单位不配合|单位不给办|单位不给我办|单位不办|单位不协助|原单位不给|单位不肯|单位拒绝)")),
    ("lost_card", re.compile(
        r"(卡丢|丢了.{0,6}卡|卡遗失|丢卡|银行卡.{0,4}(丢|挂失|补办)"
        r"|公积金卡.{0,4}(丢|过期|注销)|补办)")),
    ("sealed_quit", re.compile(
        r"(离职.{0,10}封存|封存.{0,10}离职|长期封存|封存很久|封存多年"
        r"|不上班.{0,8}封存|封存.{0,8}(多年|很多年|好几年))")),
    ("settlement_interest", re.compile(
        r"(结息.{0,10}(到账|什么时候|几号|发放|时间|日期)|年度结息"
        r"|(对账|结息)单.{0,8}(查|打印|拿))")),
    ("close", re.compile(r"(注销|销户|还能用|还能再存|账户还能|账户怎么)")),
    ("amount", re.compile(r"(全部|余额|多少钱|能取多少|能提多少|取多少|提多少)")),
    ("timeline", re.compile(r"(多久|时限|时间限制|到账|几天)")),
    ("materials", re.compile(r"(材料|证件|带什么|手续)")),
    ("entrust", re.compile(r"(委托|代办|别人|家人|家属|父母|我妈|我爸|子女)")),
]

# 只讲一般规定、不追问个人资格的知识类话题（知识题不以个人资格为前置门槛）
EXPLAIN_TOPICS = {
    "benefit_compare", "compare", "tax", "deadline", "rejected", "transfer",
    "unit_refuse", "lost_card", "sealed_quit", "settlement_interest",
}

TOPIC_CONCLUSION = {
    "fraud_fee": "不能相信收费代办，官方渠道办理不收费。",
    "interest_take": "符合退休提取条件时，利息可以随本金一并提取。",
    "interest": "公积金按国家规定的利率计息，本助手不能报固定数值。",
    "inherit": "符合规定情形的，继承人或受遗赠人可以提取账户余额。",
    "close": "符合退休提取条件时，办理后该账户会注销，不能再使用。",
    "amount": "符合退休提取条件时，可提取全部存储余额，具体金额不能代为确认。",
    "timeline": "符合退休提取条件时，办理和到账时限以受理中心告知为准。",
    "entrust": "符合退休提取条件时，可由本人办理或按规定委托他人办理。",
    "compare": "退休提取和离职提取是两项不同的提取情形，不能混同。",
    "benefit_compare": "退休金和公积金不是一回事，本助手不能解答养老待遇。",
    "tax": "公积金属于职工个人所有，税费问题本助手无法给出结论。",
    "deadline": "本助手未查到统一的退休提取申请期限规定。",
    "rejected": "审核未通过的不能直接办成，需要按告知原因补正后重新提交。",
    "transfer": "异地缴存不影响退休提取，符合条件可以异地办理。",
    "unit_refuse": "单位不配合的，可以向管理中心反映，本助手不能代为督促。",
    "lost_card": "公积金卡丢了本助手不能补办，请先联系发卡银行处理。",
    "sealed_quit": "封存多年，符合退休条件仍可申请提取。",
    "settlement_interest": "结息时间以中心公告为准，本助手不能承诺到账日期。",
}

# 这些话题已能直接作答，说明段不再铺陈一般条件与不予办理情形
DIRECT_TOPICS = ({"fraud_fee", "interest", "interest_take", "timeline", "materials",
                  "entrust", "inherit"} | EXPLAIN_TOPICS)

# 各话题优先引用的条款特征词，用于让依据段对得上所回答的问题
BASIS_KEYWORDS = {
    "fraud_fee": ("欺诈", "伪造", "违法提取", "不收费"),
    "interest_take": ("结息", "余额", "本息", "一并"),
    "interest": ("利率计息", "计息", "结息"),
    "timeline": ("工作日", "答复", "受理"),
    "amount": ("余额", "结息", "查询结果"),
    "materials": ("材料", "证件", "申请"),
    "entrust": ("委托", "他人", "单位经办人", "本人"),
    "close": ("注销", "销户", "结清"),
    "inherit": ("继承", "死亡", "遗赠"),
    "compare": ("不同的提取情形", "提取情形", "离休、退休"),
    "benefit_compare": ("个人所有", "存储余额"),
    "tax": ("个人所有",),
    "deadline": ("3日内", "受理申请之日", "作出准予"),
    "rejected": ("作出准予", "不准提取的决定", "重新提交", "补充申请材料", "备注"),
    "transfer": ("跨省通办", "全程网办", "转移接续", "互信互认", "收办分离"),
    "unit_refuse": ("督促", "依职工申请办理", "代为办理", "提取证明"),
    "lost_card": ("指定", "银行账户", "银行卡"),
    "sealed_quit": ("缴存状态必须为封存", "封存手续", "已办理退休", "封存"),
    "settlement_interest": ("利率计息", "结息", "计息", "本息"),
}

# 各知识话题的说明短句：只写条文中能找到依据的内容；带“北京”字样的另列，仅在缴存地已知时输出
EXPLAIN_LINES = {
    "compare": [
        "退休提取与离职提取是两项不同的提取情形。",
        "条例把离休、退休列为可以提取的情形之一。",
        "两项业务的申请条件不同，应按本人实际情形选择对应事项。",
        "具体条件和材料请向缴存地公积金中心确认。",
        "本助手只解答退休提取相关问题。",
    ],
    "benefit_compare": [
        "住房公积金是职工和单位缴存的长期住房储金，属于职工个人所有。",
        "养老金属于基本养老保险待遇，由社保部门负责。",
        "两者性质不同，不是同一笔钱。",
        "养老金怎么算、发多少，请咨询社保经办机构。",
        "本助手只解答公积金退休提取相关问题。",
    ],
    "tax": [
        "职工个人缴存和单位缴存的公积金，都属于职工个人所有。",
        "公积金中心办理提取不收取手续费。",
        "提取环节涉及的个人所得税问题，请咨询税务部门。",
        "本助手不能代替税务部门给出纳税结论。",
    ],
    "deadline": [
        "公开规定里没有为退休提取设定统一的申请截止期限。",
        "管理中心应自受理申请之日起3日内作出是否准予提取的决定。",
        "达到退休年龄并办妥退休手续后即可申请提取。",
        "具体受理要求以缴存地公积金中心告知为准。",
    ],
    "rejected": [
        "申请提交后，管理中心会作出准予或者不准予提取的决定。",
        "管理中心应当将是否准予提取的决定通知申请人。",
        "不准予提取的，可按审核告知的原因补充材料后重新申请。",
        "审核进度以受理中心通知为准，本助手不查个人进度。",
    ],
    "transfer": [
        "正常退休提取已纳入跨省通办事项。",
        "可登录缴存地中心网上大厅、小程序或APP全程网办。",
        "也可到服务大厅跨省通办窗口提交，由两地中心联办。",
        "缴存记录全国互信互认。",
        "转移接续按两地中心规定办理。",
        "多地账户能否合并，公开规定未见统一口径，请向两地中心确认。",
    ],
    "unit_refuse": [
        "各地对提取是否由单位代办的要求不同，以缴存地规定为准。",
        "单位不予办理的，可以向缴存地公积金管理中心反映情况。",
        "管理中心受理后会在规定时限内作出是否准予提取的决定。",
        "本助手不代您联系单位，也不代办提取手续。",
    ],
    "lost_card": [
        "提取资金一般划入申请人指定的银行账户。",
        "银行卡丢失、挂失或补办，请直接联系发卡银行。",
        "补办新卡后，按受理中心或系统提示确认收款账户。",
        "本助手不办理挂失、补卡等银行业务。",
        "卡号变更是否影响在途提取，以公积金中心和银行告知为准。",
    ],
    "sealed_quit": [
        "封存只是账户状态，不代表不能提取。",
        "退休销户提取通常要求账户已处于封存状态。",
        "能否提取主要看是否已办理退休、有无未结清贷款。",
        "封存手续一般由单位在停缴后办理。",
    ],
    "settlement_interest": [
        "年度结息是把当年利息计入账户余额。",
        "办理退休提取时，本金和利息一并结清取出。",
        "结息对账单可通过缴存地公积金网上平台查询。",
        "结息规则和结息日以当地中心公告及人民银行规定为准。",
        "本助手不承诺具体到账日期。",
    ],
}
EXPLAIN_LINES_BJ = {
    "compare": [
        "北京指南明确，两项提取分别对应不同的申请条件。",
    ],
    "deadline": [
        "北京办法规定，办法中的时限按自然工作日计算。",
    ],
    "rejected": [
        "北京指南提示，审核未通过可在备注信息里查看原因。",
        "补充申请材料后，可重新提交并查看新的审核进度。",
    ],
    "unit_refuse": [
        "北京办法规定，提取一般由所在单位代为办理。",
        "单位不按规定办理的，可申请管理中心督促单位办理。",
        "经督促仍不办理的，管理中心可依职工申请办理。",
    ],
    "lost_card": [
        "北京指南提示，审核通过的资金划入申请人指定的银行账户。",
    ],
    "sealed_quit": [
        "北京指南明确，退休销户提取要求账户缴存状态为封存。",
    ],
    "settlement_interest": [
        "北京已完成2025-2026年度结息对账工作。",
        "对账单可在北京住房公积金网个人平台查询打印。",
        "对账单有异议的，可凭本人有效证件到网点核实。",
    ],
}


def _knowledge_topics(question: str) -> list[str]:
    hit = [name for name, pat in TOPIC_PATTERNS if pat.search(question or "")]
    return hit[:2]


def _condition_texts(premises: list[dict], exceptions: list[dict]) -> list[str]:
    """把规则表的前提与例外翻成条件式短句（只用规则表里已有的字段）。"""
    out: list[str] = []
    for p in premises or []:
        key = p.get("field", "")
        label = CONDITION_LABEL.get(key)
        if not label:
            continue
        out.append("一般条件：" + label + "。")
    for e in exceptions or []:
        text = (e.get("text") or "").strip()
        if text:
            out.append("不予办理的情形：" + text)
    return out


def assemble_knowledge(
    scope: Scope,
    decision: Decision,
    evidence: EvidenceSet,
    question: str,
    *,
    paths: list[PathInfo] | None = None,
    premises: list[dict] | None = None,
    exceptions: list[dict] | None = None,
    close_note: str = "",
    uncertain_hints: list[str] | None = None,
) -> AnswerPlan:
    """知识型答复：缺个人事实时先按一般规定回答，再列待确认项。"""
    paths = paths or []
    sections: dict[str, str] = {}
    topics = _knowledge_topics(question)
    lead = topics[0] if topics else ""
    conclusion = TOPIC_CONCLUSION.get(lead, "符合退休提取条件时，可以提取账户全部存储余额并注销账户。")
    sections["结论"] = conclusion

    basis = _basis_lines(evidence, keywords=BASIS_KEYWORDS.get(lead, ()))
    if basis:
        sections["依据"] = basis

    if lead in EXPLAIN_TOPICS:
        # 一般规定只按条文明释，不把个人资格当作答前置条件，也不追问个人情况
        lines: list[str] = list(EXPLAIN_LINES.get(lead, []))
        if scope.fund_city == "北京":
            lines.extend(EXPLAIN_LINES_BJ.get(lead, []))
        body = []
        for x in lines:
            if x.endswith("。") and len(x) <= 40:
                body.append(x)
            else:
                body.extend(_split_long(x))
        sections["说明"] = "\n".join(body)
        sections["下一步"] = "如您还有退休提取的其他问题，可以继续问我。"
        sections = {k: _apply_glossary(v) for k, v in sections.items() if v}
        return AnswerPlan(sections=sections, text="\n".join(v for v in sections.values() if v))

    lines = []
    # 只有问“能不能提”这类条件句时，才铺陈一般条件与不予办理情形
    if not lead or lead in ("amount", "close"):
        if not lead:
            lines.extend(_condition_texts(premises or [], exceptions or []))
    if lead == "fraud_fee":
        lines.extend(FIXED_FEE_FRAUD)
    if lead == "interest":
        lines.extend(FIXED_INTEREST)
    if lead == "interest_take":
        lines.extend(FIXED_INTEREST_TAKE)
    if "amount" in topics:
        lines.append(FIXED_AMOUNT_SCOPE)
        lines.append(FIXED_AMOUNT_2)
        lines.append(FIXED_AMOUNT_3)
    if "close" in topics:
        if close_note:
            lines.extend(_split_long(close_note))
        else:
            lines.append(FIXED_CLOSE_AFTER)
    if "materials" in topics and paths:
        first = paths[0]
        if first.materials:
            lines.append("需要带的材料：")
            for m in first.materials:
                lines.extend(_split_long(m))
    if "timeline" in topics and paths:
        for p in paths:
            label = CHANNEL_LABEL.get(p.channel, p.channel)
            lines.extend(_split_long(f"{label}：" + (p.timeline or FIXED_NO_TIMELINE)))
        lines.append("本助手不查个人进度，也不承诺到账时间。")
    if "entrust" in topics:
        lines.append("退休提取须本人办理，或按规定委托他人办理。")
        lines.append("授权与材料要求请向当地公积金中心确认。")
    if not topics:
        lines.append(FIXED_AMOUNT_SCOPE)
        lines.append(FIXED_FEE_FREE)
    body: list[str] = []
    for x in lines:
        if x.endswith("。") and len(x) <= 40:
            body.append(x)
        else:
            body.extend(_split_long(x))
    sections["说明"] = "\n".join(body)

    if lead in ("fraud_fee", "interest", "interest_take"):
        sections["下一步"] = "如您还有其他退休提取问题，可以继续问我。"
    else:
        pending = ["以上是一般规定，尚未按您本人的情况判断。"]
        pending.extend(_pending_lines(scope, decision, uncertain_hints))
        if decision.missing_facts:
            pending.append("告诉我以上信息后，我再帮您看是否符合条件。")
        sections["待确认"] = "\n".join(pending)

    sections = {k: _apply_glossary(v) for k, v in sections.items() if v}
    text = "\n".join(v for v in sections.values() if v)
    return AnswerPlan(sections=sections, text=text)


def degrade_template(scope: Scope, decision: Decision, evidence: EvidenceSet) -> AnswerPlan:
    """校验失败降级模板：只给保守结论，不做推断，不带依据。"""
    sections: dict[str, str] = {}
    if decision.city_unknown:
        sections["结论"] = CITY_UNKNOWN_TEMPLATE
        sections["下一步"] = SELF_SERVICE_ENTRY
    elif decision.no_public_rule:
        sections["结论"] = NO_PUBLIC_RULE_TEMPLATE
        sections["下一步"] = SELF_SERVICE_ENTRY
    else:
        sections["结论"] = "目前无法给出可靠答复，请以当地公积金中心告知为准。"
        sections["下一步"] = SELF_SERVICE_ENTRY + FIXED_FEE_FREE
    return AnswerPlan(sections=sections, text=_apply_glossary("\n".join(sections.values())))

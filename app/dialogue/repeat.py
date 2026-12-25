"""重复提问识别与措辞变化（对应要点 G14/G20）。

同一会话内反复问同一问题、且结论与依据未变时：
- 结论与证据保持一致，但开头措辞逐次变化，不逐字复读；
- 连续多轮仍缺同一项事实时，改为给官方核实入口，不再重复追问。
"""
from __future__ import annotations

import json
import re

PUNCT = re.compile(r"[\s，。！？、；：,.!?;:（）()“”\"'‘’\[\]【】]+")


def norm(text: str) -> str:
    return PUNCT.sub("", text or "")


def sig_of(result) -> dict:
    """本轮结果签名：用于判断"同一事实/同结论"的重复提问。"""
    d = result.decision
    if d is None:
        return {"status": result.status, "kind": result.safe_turn.refuse_kind or ""}
    sc = result.scope
    return {
        "status": d.status,
        "rule_id": result.rule_id or d.rule_id or "",
        "city": sc.fund_city if sc else None,
        "missing": sorted(d.missing_facts or []),
        "city_unknown": bool(d.city_unknown),
        "no_public_rule": bool(d.no_public_rule),
    }


def _history_sigs(history: list[dict] | None) -> list[dict]:
    out: list[dict] = []
    for h in history or []:
        raw = h.get("snapshot_json")
        if not raw:
            continue
        try:
            snap = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        sig = snap.get("sig")
        if isinstance(sig, dict):
            out.append({"safe_text": h.get("safe_text") or "", "sig": sig})
        else:
            out.append({"safe_text": h.get("safe_text") or "", "sig": None})
    return out


def count_repeat(history: list[dict] | None, text: str, sig: dict | None = None) -> int:
    """历史中与当前问题原文相同的轮次数。

    只认问题原文一致；"信息不足"的不同问法（如"如何帮爸妈提取"与"北京 刚退休"）
    即使结论签名相同，也不算重复——那由 no_progress_ask 单独处理。
    """
    hs = _history_sigs(history)
    n = norm(text)
    return sum(1 for h in hs if norm(h["safe_text"]) == n)


def _lead(count: int) -> str:
    if count >= 3:
        return f"这个问题您已问到第{count + 1}次，结论和依据与之前一致："
    if count == 2:
        return "您再次问了同样的问题，结论和依据不变："
    return "您刚才问过同样的问题，结论和依据不变："


def _note(count: int) -> str:
    if count >= 3:
        return f"这个问题您已问到第{count + 1}次，以上答复与之前一致。"
    if count == 2:
        return "您再次问了同样的问题，以上答复与之前一致。"
    return "您刚才问过同样的问题，以上答复与之前一致。"


def vary(result, count: int) -> str:
    """按重复次数调整答复措辞；结论与引用保持不变。"""
    if count <= 0:
        return result.reply
    sections = dict(result.reply_sections or {})
    if result.decision is None:
        # 拒答类：结论句放最前不动，重复说明附在末尾
        note = _note(count)
        reply = result.reply.rstrip("\n") + "\n" + note
        if "结论" in sections:
            sections["结论"] = sections["结论"].rstrip("\n") + "\n" + note
        result.reply = reply
        result.reply_sections = sections
        return reply
    lead = _lead(count)
    concl = sections.get("结论", "")
    if concl:
        new_concl = lead + concl
        reply = result.reply
        if reply.startswith(concl):
            reply = new_concl + reply[len(concl):]
        else:
            reply = new_concl + "\n" + reply
        sections["结论"] = new_concl
    else:
        reply = lead + "\n" + result.reply
        sections = {"结论": lead.rstrip("："), **sections}
    result.reply = reply
    result.reply_sections = sections
    return reply


def no_progress_ask(history: list[dict] | None, sig: dict | None, text: str = "") -> bool:
    """同一问句已连续两轮追问过同一缺项 → 不再重复追问。"""
    if not sig or sig.get("status") != "insufficient" or not sig.get("missing"):
        return False
    hs = _history_sigs(history)
    n = norm(text)
    same = sum(1 for h in hs if h["sig"] == sig and norm(h["safe_text"]) == n)
    return same >= 2

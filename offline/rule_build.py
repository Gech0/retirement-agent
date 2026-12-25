"""rule_build.py：从条款抽规则草稿（人工底稿，不自动发布）。"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from offline.common import read_jsonl, write_jsonl

PATH_KEYWORDS = {
    "online": ("网上", "线上", "掌上", "公众号", "小程序", "APP", "互联网"),
    "offline": ("窗口", "柜台", "服务大厅", "网点", "现场"),
    "cross_province": ("跨省通办", "异地", "转移接续", "跨省"),
}
MATERIAL_HINTS = ("身份证", "退休证", "银行卡", "申请表", "委托书", "关系证明", "离职证明")
TIMELINE_RE = re.compile(r"(\d+\s*(?:个)?(?:工作)?日|即时|当场|受理后[^，。]{0,8})")


def draft_rule(c: dict) -> dict:
    text = c.get("text") or ""
    paths = []
    for channel, kws in PATH_KEYWORDS.items():
        if any(k in text for k in kws):
            paths.append({"channel": channel, "evidence": c["clause_id"]})
    materials = [m for m in MATERIAL_HINTS if m in text]
    m = TIMELINE_RE.search(text)
    return {
        "draft": True,
        "source_clause_id": c["clause_id"],
        "source_ids": [c["clause_id"]],
        "level": c.get("level"), "city": c.get("city"),
        "publish_date": c.get("publish_date"),
        "eff_from": c.get("eff_from"), "eff_to": c.get("eff_to"),
        "paths": paths,
        "materials_hint": materials,
        "timeline_hint": m.group(1) if m else None,
        "status": "pending_manual_fill",
    }


def run(chunks_jsonl: Path, out_jsonl: Path) -> dict:
    chunks = read_jsonl(chunks_jsonl)
    drafts = [draft_rule(c) for c in chunks if "提取" in (c.get("text") or "")]
    write_jsonl(out_jsonl, drafts)
    return {"chunks": len(chunks), "drafts": len(drafts)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="规则草稿抽取")
    ap.add_argument("--chunks", default="build/chunks.jsonl")
    ap.add_argument("--out", default="build/rules_draft.jsonl")
    args = ap.parse_args(argv)
    s = run(Path(args.chunks), Path(args.out))
    print(f"rule_build done: drafts={s['drafts']} (仅草稿，待人工填写)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

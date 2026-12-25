"""parse_md.py：解析 front-matter 或目录层级，推 level 与字段；缺失隔离。"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

import yaml

from offline.common import detect_decode, read_jsonl, write_jsonl

LEVELS = {"国家": "国家", "省": "省", "市": "市", "city": "市", "province": "省", "national": "国家"}
DATE_RE = re.compile(r"(\d{4})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})")
DOCNO_RE = re.compile(r"[〔\[（(]\s*(\d{4})\s*[〕\]）)]\s*第?\s*(\d+)\s*号?")
ISSUER_RE = re.compile(r"(?:发布机关|发文机关|发布单位)[:：]\s*(.+)")
PROVINCE_HINTS = ("省", "自治区", "直辖市")
REQUIRED = ["level", "title", "issuer", "eff_from", "city"]


def parse_date(s: str | None) -> str | None:
    if not s:
        return None
    if isinstance(s, date):
        return s.isoformat()
    m = DATE_RE.search(str(s))
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def split_front_matter(text: str) -> tuple[dict, str]:
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            try:
                fm = yaml.safe_load(parts[1]) or {}
                if isinstance(fm, dict):
                    return fm, parts[2].lstrip("\n")
            except yaml.YAMLError:
                pass
    return {}, text


def infer_level_from_path(rel: str) -> tuple[str | None, str | None]:
    """按目录层级推 level 与城市：path 段里出现 国家/省/市 目录，或 城市名 目录。"""
    parts = Path(rel).parts[:-1]
    level: str | None = None
    city: str | None = None
    for seg in parts:
        low = seg.lower()
        if low in ("国家", "国家级", "national", "nation"):
            level = "国家"
        elif seg in ("省", "省级", "province") or seg.endswith("省"):
            level = level or "省"
        elif seg in ("市", "市级", "city") or seg.endswith("市"):
            level = "市"
            city = city or seg.replace("市", "") or seg
    return level, city


def norm_level(v) -> str | None:
    if not v:
        return None
    s = str(v).strip()
    if s in LEVELS:
        return LEVELS[s]
    if s.endswith("省"):
        return "省"
    if s.endswith("市"):
        return "市"
    return None


def parse_one(rec: dict, root: Path) -> dict:
    rel = rec["relative_path"]
    p = root / rel
    out: dict = {
        "source_path": rel, "md5": rec.get("md5"), "parseable": rec.get("parseable"),
        "level": None, "title": None, "issuer": None, "doc_no": None,
        "publish_date": None, "eff_from": None, "eff_to": None,
        "city": None, "province": None, "source_url": None, "source_url_2": None,
        "missing_fields": [], "quarantined": False,
        "quarantine_reason": None, "body": "",
    }
    if not rec.get("parseable"):
        out["quarantined"] = True
        out["quarantine_reason"] = f"scan:{rec.get('error')}"
        out["missing_fields"] = REQUIRED[:]
        return out
    raw = p.read_bytes()
    text, _ = detect_decode(raw)
    if text is None:
        out["quarantined"] = True
        out["quarantine_reason"] = "decode_failed"
        out["missing_fields"] = REQUIRED[:]
        return out
    fm, body = split_front_matter(text)
    out["body"] = body
    level = norm_level(fm.get("level")) or norm_level(fm.get("层级"))
    city = fm.get("city") or fm.get("城市")
    province = fm.get("province") or fm.get("省")
    if level is None:
        level, pcity = infer_level_from_path(rel)
        city = city or pcity
    if province is None and isinstance(city, str) and city.endswith("省"):
        province = city
    out["level"] = level
    out["city"] = (str(city).rstrip("市") if city else None) or None
    out["province"] = province
    out["title"] = fm.get("title") or _heading_title(body) or p.stem
    out["issuer"] = fm.get("issuer") or fm.get("发布机关") or _grep_field(body, ISSUER_RE)
    dno = fm.get("doc_no") or fm.get("文号")
    if not dno:
        m = DOCNO_RE.search(body[:2000])
        dno = m.group(0) if m else None
    out["doc_no"] = dno
    out["source_url"] = (fm.get("source_url") or None)
    out["source_url_2"] = (fm.get("source_url_2") or None)
    out["publish_date"] = parse_date(fm.get("publish_date") or fm.get("发布日期"))
    out["eff_from"] = parse_date(fm.get("eff_from") or fm.get("施行日期") or fm.get("生效日期"))
    eff_to_raw = fm.get("eff_to") or fm.get("失效日期") or fm.get("废止日期")
    if eff_to_raw in ("unknown", "未知"):
        out["eff_to"] = "unknown"
    else:
        out["eff_to"] = parse_date(eff_to_raw)
    if out["eff_to"] is None and eff_to_raw is None:
        out["eff_to"] = None
    missing = []
    if not out["level"]:
        missing.append("level")
    if not out["title"]:
        missing.append("title")
    if not out["issuer"]:
        missing.append("issuer")
    if not out["eff_from"]:
        missing.append("eff_from")
    if out["level"] == "市" and not out["city"]:
        missing.append("city")
    if out["level"] == "省" and not out["province"]:
        missing.append("province")
    out["missing_fields"] = missing
    # 隔离规则：eff 缺失或层级判定不了 → 隔离，不进检索
    if "eff_from" in missing or "level" in missing:
        out["quarantined"] = True
        out["quarantine_reason"] = "missing:" + ",".join(missing)
    # 市/省缺范围也隔离，避免错配
    if ("city" in missing) or ("province" in missing):
        out["quarantined"] = True
        out["quarantine_reason"] = "missing:" + ",".join(missing)
    return out


def _heading_title(body: str) -> str | None:
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    for line in body.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            return s[:80]
    return None


def _grep_field(body: str, rx: re.Pattern) -> str | None:
    m = rx.search(body[:2000])
    return m.group(1).strip() if m else None


def run(files_jsonl: Path, out_jsonl: Path, root: Path) -> dict:
    recs = read_jsonl(files_jsonl)
    parsed = [parse_one(r, root) for r in recs]
    write_jsonl(out_jsonl, parsed)
    q = sum(1 for r in parsed if r["quarantined"])
    return {"total": len(parsed), "quarantined": q, "kept": len(parsed) - q}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="解析政策 md")
    ap.add_argument("--files", default="build/files.jsonl")
    ap.add_argument("--root", required=True)
    ap.add_argument("--out", default="build/parsed.jsonl")
    args = ap.parse_args(argv)
    s = run(Path(args.files), Path(args.out), Path(args.root))
    print(f"parse done: total={s['total']} kept={s['kept']} quarantined={s['quarantined']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

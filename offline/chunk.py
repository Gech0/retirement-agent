"""chunk.py：按 ^#{1,6} 与 第X条 切片；chunk_id = version|clause_no|seg_no。"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from offline.common import md5_text, read_jsonl, write_jsonl

HEADING_RE = re.compile(r"^(#{1,6})\s*(.+?)\s*$")
CLAUSE_RE = re.compile(r"^\s*(第[一二三四五六七八九十百零〇\d]+条)[\s、.：:]*")
MIN_CHARS = 350
MAX_CHARS = 600
OVERLAP_CHARS = 60
EXCEPTION_HINT = ("不适用", "除外", "不纳入")


def _split_long(text: str) -> list[str]:
    """长条款 350–600 字试切，段边界留一段 overlap。"""
    text = text.strip()
    if len(text) <= MAX_CHARS:
        return [text] if text else []
    paras = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    out: list[str] = []
    buf = ""
    for p in paras:
        if buf and len(buf) + len(p) + 1 > MAX_CHARS:
            out.append(buf.strip())
            if OVERLAP_CHARS and len(buf) > OVERLAP_CHARS:
                buf = buf[-OVERLAP_CHARS:] + "\n" + p
            else:
                buf = p
        else:
            buf = f"{buf}\n{p}" if buf else p
        while len(buf) > MAX_CHARS * 2:
            # 极端超长段落硬切
            out.append(buf[:MAX_CHARS].strip())
            buf = buf[MAX_CHARS - OVERLAP_CHARS:].strip()
    if buf.strip():
        out.append(buf.strip())
    return out


def _extract_table_header(lines: list[str]) -> list[str]:
    for i, ln in enumerate(lines):
        if ln.strip().startswith("|") and i + 1 < len(lines) and "|" in lines[i + 1]:
            return [ln.strip(), lines[i + 1].strip()]
    return []


def chunk_doc(doc: dict, version: str) -> list[dict]:
    body = doc.get("body") or ""
    lines = body.splitlines()
    heading_path: list[str] = []
    table_header = _extract_table_header(lines)

    # 先按标题分层，收集每段正文
    blocks: list[tuple[str, list[str], str]] = []  # (heading, path, text)
    cur_head = doc.get("title") or ""
    cur_path: list[str] = []
    cur_lines: list[str] = []

    def flush():
        nonlocal cur_lines, cur_head, cur_path
        text = "\n".join(cur_lines).strip()
        if text:
            blocks.append((cur_head, list(cur_path), text))
        cur_lines = []

    for ln in lines:
        m = HEADING_RE.match(ln)
        if m:
            flush()
            lvl = len(m.group(1))
            title = m.group(2).strip()
            cur_path = cur_path[: max(lvl - 1, 0)]
            while len(cur_path) < lvl - 1:
                cur_path.append("")
            cur_path = [p for p in cur_path if p] + [title]
            cur_head = title
            continue
        cur_lines.append(ln)
    flush()

    # 再在每个标题块内按 第X条 切；标题本身带条号的，条号取标题
    out: list[dict] = []
    for head, path, text in blocks:
        parts = _split_by_clause(text)
        head_m = CLAUSE_RE.match(head)
        head_no = head_m.group(1) if head_m else None
        for idx, (clause_no, ctext) in enumerate(parts):
            no = clause_no
            if head_no and (len(parts) == 1 or (no or "").startswith("seg")):
                no = head_no
            segs = _split_long(ctext)
            for seg_i, seg in enumerate(segs, start=1):
                seg_no = idx + 1 if len(segs) == 1 else (idx + 1) * 100 + seg_i
                cid_no = (no or "p").replace("第", "").replace("条", "").strip()
                doc_tag = md5_text(doc["source_path"])[:6]
                clause_id = f"{version}|{doc_tag}|{cid_no}|{seg_no}"
                exceptions = [ln.strip() for ln in seg.splitlines()
                              if any(h in ln for h in EXCEPTION_HINT)]
                out.append({
                    "clause_id": clause_id,
                    "version": version,
                    "source_path": doc["source_path"],
                    "source_paths": doc.get("source_paths", [doc["source_path"]]),
                    "doc_md5": doc.get("md5"),
                    "clause_no": no or "",
                    "seg_no": seg_no,
                    "text": seg,
                    "heading_path": path or [doc.get("title") or ""],
                    "heading": head,
                    "exceptions": exceptions,
                    "table_header": table_header,
                    "level": doc.get("level"),
                    "city": doc.get("city"),
                    "province": doc.get("province"),
                    "issuer": doc.get("issuer"),
                    "title": doc.get("title"),
                    "doc_no": doc.get("doc_no"),
                    "publish_date": doc.get("publish_date"),
                    "eff_from": doc.get("eff_from"),
                    "eff_to": doc.get("eff_to"),
                    "source_urls": [u for u in (doc.get("source_url"), doc.get("source_url_2")) if u],
                })
    return out


def _split_by_clause(text: str) -> list[tuple[str | None, str]]:
    """按“第X条”切；首个未带条的段以 None 返回。"""
    lines = text.splitlines()
    out: list[tuple[str | None, list[str]]] = []
    cur_no: str | None = None
    cur: list[str] = []
    for ln in lines:
        m = CLAUSE_RE.match(ln)
        if m:
            if cur and "\n".join(cur).strip():
                out.append((cur_no, cur))
            cur_no = m.group(1)
            cur = [ln.strip()]
            continue
        if cur:
            cur.append(ln)
        else:
            cur = [ln]
    if cur and "\n".join(cur).strip():
        out.append((cur_no, cur))
    # 无条号的整块也给个序号
    res = []
    for i, (no, ls) in enumerate(out):
        t = "\n".join(ls).strip()
        if t:
            res.append((no or f"seg{i + 1}", t))
    return res


def run(dedup_jsonl: Path, out_jsonl: Path, version: str) -> dict:
    docs = read_jsonl(dedup_jsonl)
    chunks: list[dict] = []
    for d in docs:
        if d.get("quarantined"):
            continue
        # 文档正文去重：同 md5 的正文只切一次
        chunks.extend(chunk_doc(d, version))
    # 相同 text 的 chunk 去重（保留首个）
    seen: set[str] = set()
    uniq: list[dict] = []
    for c in chunks:
        h = md5_text(c["text"])
        if h in seen:
            continue
        seen.add(h)
        uniq.append(c)
    write_jsonl(out_jsonl, uniq)
    return {"docs": len(docs), "chunks": len(uniq)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="条款切片")
    ap.add_argument("--in", dest="inp", default="build/dedup.jsonl")
    ap.add_argument("--out", default="build/chunks.jsonl")
    ap.add_argument("--version", required=True)
    args = ap.parse_args(argv)
    s = run(Path(args.inp), Path(args.out), args.version)
    print(f"chunk done: docs={s['docs']} chunks={s['chunks']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

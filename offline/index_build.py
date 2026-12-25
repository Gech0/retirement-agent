"""index_build.py：倒排 + 文档长度表 + BM25 参数 + 向量 + sources.jsonl。"""
from __future__ import annotations

import argparse
import pickle
import sys
from collections import defaultdict
from pathlib import Path

from offline.common import md5_file, read_jsonl, write_jsonl
from offline.textops import hash_encode, term_freq, tokenize

BM25_K1 = 1.2
BM25_B = 0.75
TITLE_WEIGHT = 3.0
BODY_WEIGHT = 1.0


def build_index(chunks: list[dict], dim: int = 256) -> dict:
    """倒排 term -> [(chunk_idx, tf, field_w)]；同时建文档长度与向量。"""
    postings: dict[str, list[list]] = defaultdict(list)
    doc_lens: list[int] = []
    doc_meta: list[dict] = []
    vectors: list[list[float]] = []

    for i, c in enumerate(chunks):
        title_text = " ".join([
            c.get("title") or "", c.get("heading") or "",
            " ".join(c.get("heading_path") or []),
        ])
        body_text = c.get("text") or ""
        t_toks = tokenize(title_text)
        b_toks = tokenize(body_text)
        total_len = 0.0
        for tok, cnt in term_freq(t_toks).items():
            postings[tok].append([i, cnt, TITLE_WEIGHT])
            total_len += cnt * TITLE_WEIGHT
        for tok, cnt in term_freq(b_toks).items():
            postings[tok].append([i, cnt, BODY_WEIGHT])
            total_len += cnt * BODY_WEIGHT
        doc_lens.append(int(total_len) or 1)
        doc_meta.append({
            "clause_id": c["clause_id"], "version": c["version"],
            "level": c.get("level"), "city": c.get("city"),
            "province": c.get("province"), "eff_from": c.get("eff_from"),
            "eff_to": c.get("eff_to"), "business": c.get("business", "retire_withdraw"),
            "source_ids": c.get("source_ids") or [c["clause_id"]],
            "title": c.get("title"), "clause_no": c.get("clause_no"),
            "source_path": c.get("source_path"),
            "source_urls": c.get("source_urls") or [],
        })
        vectors.append(hash_encode(f"{title_text} {body_text}", dim))

    avg_len = sum(doc_lens) / len(doc_lens) if doc_lens else 1.0
    return {
        "postings": dict(postings),
        "doc_lens": doc_lens,
        "avg_len": avg_len,
        "doc_meta": doc_meta,
        "vectors": vectors,
        "dim": dim,
        "k1": BM25_K1,
        "b": BM25_B,
        "n_docs": len(chunks),
    }


SAMPLE_TITLE_HINTS = ("测试样例", "非真实政策")


def is_sample_source(c: dict) -> bool:
    """测试样例/非真实政策来源：标题含“测试样例”或“非真实政策”。"""
    title = c.get("title") or ""
    return any(h in title for h in SAMPLE_TITLE_HINTS)


def build_sources(chunks: list[dict], files_rows: list[dict]) -> list[dict]:
    """按文档聚合 sources.jsonl：文号、层级、城市清单、生效区间、路径、md5。"""
    by_doc: dict[str, dict] = {}
    for c in chunks:
        key = c.get("source_path") or c["clause_id"]
        s = by_doc.setdefault(key, {
            "source_id": c.get("doc_no") or key,
            "source_paths": c.get("source_paths") or [key],
            "title": c.get("title"), "issuer": c.get("issuer"),
            "doc_no": c.get("doc_no"), "level": c.get("level"),
            "city": c.get("city"), "province": c.get("province"),
            "publish_date": c.get("publish_date"),
            "eff_from": c.get("eff_from"), "eff_to": c.get("eff_to"),
            "source_urls": c.get("source_urls") or [],
            "sample": is_sample_source(c),
            "doc_md5": c.get("doc_md5"),
            "clause_count": 0, "clause_ids": [],
        })
        s["clause_count"] += 1
        s["clause_ids"].append(c["clause_id"])
    rows = []
    for s in by_doc.values():
        s["cities"] = [s["city"]] if s.get("city") else []
        rows.append(s)
    rows.sort(key=lambda r: (r.get("level") or "", r.get("city") or "", r["source_id"]))
    cities = sorted({r["city"] for r in rows if r.get("city")})
    return rows, cities


def run(chunks_jsonl: Path, release_dir: Path, files_jsonl: Path | None = None,
        dim: int = 256) -> dict:
    chunks = read_jsonl(chunks_jsonl)
    idx = build_index(chunks, dim)
    release_dir.mkdir(parents=True, exist_ok=True)
    with (release_dir / "index.pkl").open("wb") as f:
        pickle.dump(idx, f, protocol=4)
    # chunks.jsonl 原样落盘
    write_jsonl(release_dir / "chunks.jsonl", chunks)
    files_rows = read_jsonl(files_jsonl) if files_jsonl and Path(files_jsonl).exists() else []
    sources, cities = build_sources(chunks, files_rows)
    write_jsonl(release_dir / "sources.jsonl", sources)
    with (release_dir / "cities.json").open("w", encoding="utf-8") as f:
        import json
        json.dump({"cities": cities}, f, ensure_ascii=False)
    return {"chunks": len(chunks), "terms": len(idx["postings"]),
            "sources": len(sources), "cities": cities}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="构建倒排索引")
    ap.add_argument("--chunks", default="build/chunks.jsonl")
    ap.add_argument("--files", default="build/files.jsonl")
    ap.add_argument("--release-dir", default="data/releases/r1")
    ap.add_argument("--dim", type=int, default=256)
    args = ap.parse_args(argv)
    s = run(Path(args.chunks), Path(args.release_dir), Path(args.files), args.dim)
    print(f"index done: chunks={s['chunks']} terms={s['terms']} "
          f"sources={s['sources']} cities={len(s['cities'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""dedup.py：三段判重（不按链接）：① 文号相同合并 ② 文件名规范化 + simhash/minhash ③ 人工队列。"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

from offline.common import md5_text, normalize_text, read_jsonl, write_jsonl

SIM_THRESHOLD = 0.85
SHINGLE_K = 3


def _shingles(text: str) -> set[str]:
    t = re.sub(r"\s+", "", text)
    if len(t) < SHINGLE_K:
        return {t} if t else set()
    return {t[i:i + SHINGLE_K] for i in range(len(t) - SHINGLE_K + 1)}


def simhash(text: str, bits: int = 64) -> int:
    """按 3-gram 切片的 simhash（64 位）。"""
    sh = _shingles(text)
    if not sh:
        return 0
    v = [0] * bits
    for g in sh:
        h = int(hashlib.blake2b(g.encode("utf-8"), digest_size=8).hexdigest(), 16)
        for i in range(bits):
            v[i] += 1 if (h >> i) & 1 else -1
    out = 0
    for i in range(bits):
        if v[i] > 0:
            out |= 1 << i
    return out


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def similarity(a: int, b: int, bits: int = 64) -> float:
    return 1.0 - hamming(a, b) / bits


def norm_filename(rel: str) -> str:
    name = Path(rel).stem.lower()
    name = re.sub(r"(副本|copy|\(\d+\)|（\d+）|最终版|最新版|v\d+|final)", "", name)
    name = re.sub(r"[\s_\-—·.,，。()（）\[\]【】]", "", name)
    return name


def dedup(rows: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """返回 (保留项, 合并记录, 人工队列)。"""
    kept: list[dict] = []
    merges: list[dict] = []
    manual: list[dict] = []

    # 快速短路：正文去空白 md5 相同的精确重复
    exact_seen: dict[str, dict] = {}
    # ① 文号索引
    docno_index: dict[str, dict] = {}
    # ② 文件名索引
    name_index: dict[str, dict] = {}
    # ③ 指纹
    sigs: list[tuple[int, dict]] = []

    for r in rows:
        if r.get("quarantined"):
            kept.append(r)
            continue
        body_norm = normalize_text(r.get("body", ""))
        bmd5 = md5_text(body_norm) if body_norm else None
        if bmd5 and bmd5 in exact_seen:
            src = exact_seen[bmd5]
            src.setdefault("source_paths", [src["source_path"]])
            src["source_paths"].append(r["source_path"])
            merges.append({"reason": "exact_body", "keep": src["source_path"],
                           "merge": r["source_path"]})
            continue
        dno = (r.get("doc_no") or "").strip()
        if dno and dno in docno_index:
            src = docno_index[dno]
            src.setdefault("source_paths", [src["source_path"]])
            src["source_paths"].append(r["source_path"])
            merges.append({"reason": "same_doc_no", "keep": src["source_path"],
                           "merge": r["source_path"], "doc_no": dno})
            continue
        nf = norm_filename(r["source_path"])
        if nf and nf in name_index:
            other = name_index[nf]
            s1 = simhash(r.get("body", ""))
            s2 = simhash(other.get("body", ""))
            sim = similarity(s1, s2)
            if sim >= SIM_THRESHOLD:
                manual.append({"reason": "same_name_high_sim", "a": other["source_path"],
                               "b": r["source_path"], "similarity": round(sim, 4)})
                other.setdefault("source_paths", [other["source_path"]])
                other["source_paths"].append(r["source_path"])
                merges.append({"reason": "same_name_high_sim", "keep": other["source_path"],
                               "merge": r["source_path"]})
                continue
            # 同名但相似度不足 → 并存并进人工队列
            manual.append({"reason": "same_name_low_sim", "a": other["source_path"],
                           "b": r["source_path"], "similarity": round(sim, 4)})
        # ③ 与已有条目高相似 → 进人工队列，不自动合并
        s_cur = simhash(r.get("body", ""))
        hit = None
        for s, o in sigs:
            sim = similarity(s_cur, s)
            if sim >= SIM_THRESHOLD:
                hit = (o, sim)
                break
        if hit:
            o, sim = hit
            manual.append({"reason": "high_sim", "a": o["source_path"],
                           "b": r["source_path"], "similarity": round(sim, 4)})
            # 高相似不自动合并：两条都保留，待人工确认
            kept.append(r)
            continue

        if bmd5:
            exact_seen[bmd5] = r
        if dno:
            docno_index[dno] = r
        if nf:
            name_index[nf] = r
        sigs.append((s_cur, r))
        r["source_paths"] = [r["source_path"]]
        kept.append(r)
    return kept, merges, manual


def run(in_jsonl: Path, out_kept: Path, out_manual: Path, out_merges: Path) -> dict:
    rows = read_jsonl(in_jsonl)
    kept, merges, manual = dedup(rows)
    write_jsonl(out_kept, kept)
    write_jsonl(out_manual, manual)
    write_jsonl(out_merges, merges)
    return {"input": len(rows), "kept": len(kept), "merged": len(merges),
            "manual_queue": len(manual)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="政策 md 去重")
    ap.add_argument("--in", dest="inp", default="build/parsed.jsonl")
    ap.add_argument("--out", default="build/dedup.jsonl")
    ap.add_argument("--manual", default="build/dedup_manual.jsonl")
    ap.add_argument("--merges", default="build/dedup_merges.jsonl")
    args = ap.parse_args(argv)
    s = run(Path(args.inp), Path(args.out), Path(args.manual), Path(args.merges))
    print(f"dedup done: input={s['input']} kept={s['kept']} merged={s['merged']} "
          f"manual={s['manual_queue']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

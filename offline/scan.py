"""scan.py：递归枚举 --root 下 md，记录相对路径/大小/md5/编码/可解析性，输出 files.jsonl。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from offline.common import (
    MAX_FILE_BYTES, detect_decode, list_files, md5_file, safe_rel, write_jsonl,
)


def run(root: Path, out: Path) -> dict:
    if not root.exists():
        raise SystemExit(f"root 不存在: {root}")
    records: list[dict] = []
    skipped = 0
    for p in list_files(root, ".md"):
        rel = safe_rel(root, p)
        if rel is None:
            skipped += 1
            continue
        rec: dict = {"relative_path": rel, "size": 0, "md5": "", "encoding": None,
                     "parseable": False, "error": None}
        try:
            if p.is_symlink() and not safe_rel(root, p):
                rec["error"] = "symlink_escape"
                records.append(rec)
                continue
            raw = p.read_bytes()
            rec["size"] = len(raw)
            if len(raw) > MAX_FILE_BYTES:
                rec["error"] = "too_large"
                records.append(rec)
                continue
            if not raw.strip():
                rec["error"] = "empty"
                records.append(rec)
                continue
            text, enc = detect_decode(raw)
            if text is None:
                rec["error"] = enc
                records.append(rec)
                continue
            rec["encoding"] = enc
            rec["md5"] = md5_file(p)
            rec["parseable"] = True
        except OSError as e:
            rec["error"] = f"io_error:{type(e).__name__}"
        records.append(rec)
    records.sort(key=lambda r: r["relative_path"])
    write_jsonl(out, records)
    ok = sum(1 for r in records if r["parseable"])
    return {"total": len(records), "parseable": ok, "skipped_unsafe": skipped}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="扫描政策 md 文件")
    ap.add_argument("--root", required=True)
    ap.add_argument("--out", default="build/files.jsonl")
    args = ap.parse_args(argv)
    stats = run(Path(args.root), Path(args.out))
    print(f"scan done: total={stats['total']} parseable={stats['parseable']} "
          f"unsafe_skipped={stats['skipped_unsafe']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

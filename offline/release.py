"""release.py：产物落 releases/<ver>/，校验 manifest，原子切换 current 指针。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from offline.common import md5_file, read_jsonl, write_jsonl


def build_manifest(release_dir: Path, version: str) -> dict:
    chunks = read_jsonl(release_dir / "chunks.jsonl")
    sources = read_jsonl(release_dir / "sources.jsonl")
    cities_path = release_dir / "cities.json"
    cities = json.loads(cities_path.read_text(encoding="utf-8")).get("cities", []) \
        if cities_path.exists() else []
    sample_ids = [s.get("source_id") for s in sources if s.get("sample")]
    manifest = {
        "version": version,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "chunk_count": len(chunks),
        "source_count": len(sources),
        "cities": cities,
        "contains_sample": bool(sample_ids),
        "sample_source_ids": sample_ids,
        "products": {},
    }
    for name in ("index.pkl", "chunks.jsonl", "sources.jsonl"):
        p = release_dir / name
        if not p.exists():
            raise SystemExit(f"缺少产物: {name}")
        manifest["products"][name] = {
            "md5": md5_file(p), "size": p.stat().st_size,
        }
    with (release_dir / "manifest.json").open("w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)
    return manifest


def verify_manifest(release_dir: Path) -> dict:
    mf = json.loads((release_dir / "manifest.json").read_text(encoding="utf-8"))
    chunks = read_jsonl(release_dir / "chunks.jsonl")
    if len(chunks) != mf["chunk_count"]:
        raise SystemExit(f"条款数不一致: manifest={mf['chunk_count']} actual={len(chunks)}")
    for name, meta in mf["products"].items():
        actual = md5_file(release_dir / name)
        if actual != meta["md5"]:
            raise SystemExit(f"产物 md5 不一致: {name}")
    mf["_verified"] = True
    return mf


def promote(release_dir: Path, current_link: Path) -> None:
    """原子切换：先写临时软链，再 rename 覆盖 current。"""
    tmp = current_link.with_name(current_link.name + ".tmp")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    os.symlink(release_dir.name, tmp)
    os.replace(tmp, current_link)


def run(version: str, releases_root: Path, do_promote: bool = False,
        allow_sample: bool = False) -> dict:
    rel_dir = releases_root / version
    mf = build_manifest(rel_dir, version)
    mf = verify_manifest(rel_dir)
    if mf.get("contains_sample") and not allow_sample:
        raise SystemExit(
            "发布被拒绝：包含测试样例来源 " + ",".join(mf.get("sample_source_ids") or [])
            + "（仅供本地演示/测试，确认用 --allow-sample）")
    if do_promote:
        promote(rel_dir, releases_root / "current")
    return {"version": version, "chunks": mf["chunk_count"],
            "sources": mf["source_count"], "contains_sample": mf.get("contains_sample"),
            "promoted": do_promote}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="发布版本")
    ap.add_argument("--version", required=True)
    ap.add_argument("--releases-root", default="data/releases")
    ap.add_argument("--promote", action="store_true")
    ap.add_argument("--allow-sample", action="store_true")
    args = ap.parse_args(argv)
    s = run(args.version, Path(args.releases_root), args.promote, args.allow_sample)
    print(f"release done: version={s['version']} chunks={s['chunks']} "
          f"sources={s['sources']} promoted={s['promoted']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

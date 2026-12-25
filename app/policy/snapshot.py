"""快照加载：启动时读 manifest，进程内只认一个版本号；切换靠替换引用。"""
from __future__ import annotations

import json
import pickle
from dataclasses import dataclass, field
from pathlib import Path

from app.models import Clause, Level


SAMPLE_TITLE_HINTS = ("测试样例", "非真实政策")


def _is_sample_title(title: str | None) -> bool:
    t = title or ""
    return any(h in t for h in SAMPLE_TITLE_HINTS)


@dataclass
class Snapshot:
    version: str
    release_dir: Path
    manifest: dict
    index: dict
    chunks: dict[str, dict]
    sources: list[dict]
    cities: set[str]
    loaded_ok: bool = True
    extra: dict = field(default_factory=dict)
    exclude_sample: bool = False
    sample_clause_ids: set[str] = field(default_factory=set)
    url_by_path: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def load(cls, releases_dir: Path, release: str = "current",
             exclude_sample: bool = False) -> "Snapshot":
        rel = Path(releases_dir) / release
        if rel.is_symlink():
            rel = rel.resolve()
        if not rel.exists():
            return cls(version="none", release_dir=rel, manifest={}, index={},
                       chunks={}, sources=[], cities=set(), loaded_ok=False,
                       exclude_sample=exclude_sample)
        manifest = json.loads((rel / "manifest.json").read_text(encoding="utf-8"))
        with (rel / "index.pkl").open("rb") as f:
            index = pickle.load(f)
        chunks: dict[str, dict] = {}
        for line in (rel / "chunks.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                chunks[c["clause_id"]] = c
        sources = []
        url_by_path: dict[str, list[str]] = {}
        for line in (rel / "sources.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                s = json.loads(line)
                sources.append(s)
                urls = list(s.get("source_urls") or [])
                if not urls:
                    urls = [u for u in (s.get("source_url"), s.get("source_url_2")) if u]
                for sp in (s.get("source_paths") or ([s["source_path"]] if s.get("source_path") else [])):
                    if urls:
                        url_by_path[sp] = urls
        cities_path = rel / "cities.json"
        cities = set(json.loads(cities_path.read_text(encoding="utf-8")).get("cities", [])) \
            if cities_path.exists() else set(manifest.get("cities", []))
        sample_ids = {cid for cid, c in chunks.items() if _is_sample_title(c.get("title"))}
        snap = cls(version=manifest["version"], release_dir=rel, manifest=manifest,
                   index=index, chunks=chunks, sources=sources, cities=cities,
                   exclude_sample=exclude_sample, sample_clause_ids=sample_ids,
                   url_by_path=url_by_path)
        if exclude_sample:
            snap.cities = snap._cities_without_sample()
        return snap

    def _cities_without_sample(self) -> set[str]:
        cs: set[str] = set()
        for c in self.chunks.values():
            if c["clause_id"] in self.sample_clause_ids:
                continue
            if c.get("city"):
                cs.add(c["city"])
        return cs

    def clause(self, clause_id: str) -> Clause | None:
        c = self.chunks.get(clause_id)
        if not c:
            return None
        urls = list(c.get("source_urls") or [])
        if not urls:
            for sp in (c.get("source_paths") or [c.get("source_path")]):
                if sp and sp in self.url_by_path:
                    urls = list(self.url_by_path[sp])
                    break
        return Clause(
            clause_id=c["clause_id"], version=c.get("version", self.version),
            level=c.get("level"), city=c.get("city"),
            eff_from=c.get("eff_from"), eff_to=c.get("eff_to"),
            text=c.get("text", ""), heading_path=c.get("heading_path") or [],
            exceptions=c.get("exceptions") or [], source_ids=c.get("source_ids") or [c["clause_id"]],
            source_urls=urls,
            title=c.get("title") or "", clause_no=c.get("clause_no") or "",
        )

    def all_clause_ids(self) -> set[str]:
        return set(self.chunks.keys())

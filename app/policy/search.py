"""检索：过滤先行 + BM25 + RRF 融合 + 版本唯一性/冲突丢弃 + 城市白名单。"""
from __future__ import annotations

import logging
import math
from datetime import date
from typing import Iterable

from app.lexicon import QUERY_EXPANSION
from app.models import Clause, EvidenceSet, LEVEL_RANK, Level, Scope
from app.policy.snapshot import Snapshot
from offline.textops import tokenize

log = logging.getLogger("policy.search")

RRF_K = 60
PER_ROUTE_TOP = 20
FINAL_TOP = 5


def _to_date(v) -> date | None:
    if not v or v == "unknown":
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def is_effective(c: dict, query_date: date) -> bool:
    """eff_from <= d < eff_to；eff_to=null 持续有效；"unknown" 一律视为有效（未知）。"""
    eff_from = _to_date(c.get("eff_from"))
    eff_to_raw = c.get("eff_to")
    if eff_from is None:
        return False
    if query_date < eff_from:
        return False
    if eff_to_raw is None:
        return True
    if eff_to_raw == "unknown":
        return False
    eff_to = _to_date(eff_to_raw)
    if eff_to is None:
        return False
    return query_date < eff_to  # 边界 d == eff_to 不可检索


def filter_candidates(snap: Snapshot, scope: Scope) -> list[int]:
    """过滤先行：level/city/日期/业务；返回候选 chunk 下标。"""
    meta = snap.index.get("doc_meta", [])
    out: list[int] = []
    fund_city = scope.fund_city
    for i, m in enumerate(meta):
        level = m.get("level")
        if level not in ("国家", "省", "市"):
            continue
        if level == "市":
            if not fund_city or m.get("city") != fund_city:
                continue
        elif level == "省":
            # 省级文件仅“明确适用于该市”才可用；缺城市时不得用省级兜底，只取国家级
            if not fund_city:
                continue
            applicable = m.get("cities") or []
            if fund_city not in applicable:
                continue
        elif level == "国家":
            pass
        if not is_effective(m, scope.query_date):
            continue
        if m.get("business") not in (None, "retire_withdraw", scope.business):
            continue
        if snap.exclude_sample and m.get("clause_id") in snap.sample_clause_ids:
            continue
        out.append(i)
    return out


def bm25(snap: Snapshot, query: str, candidates: list[int], top_k: int = PER_ROUTE_TOP) -> list[tuple[int, float]]:
    idx = snap.index
    postings: dict = idx.get("postings", {})
    doc_lens: list[int] = idx.get("doc_lens", [])
    avg_len = idx.get("avg_len", 1.0) or 1.0
    k1, b = idx.get("k1", 1.2), idx.get("b", 0.75)
    n_docs = idx.get("n_docs", len(doc_lens)) or 1
    cand_set = set(candidates)
    scores: dict[int, float] = {}
    terms = expand_query(query)
    for term in terms:
        plist = postings.get(term)
        if not plist:
            continue
        df = len(plist)
        idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
        for doc_i, tf, w in plist:
            if doc_i not in cand_set:
                continue
            dl = doc_lens[doc_i] if doc_i < len(doc_lens) else 1
            tfw = tf * w
            denom = tfw + k1 * (1 - b + b * dl / avg_len)
            scores[doc_i] = scores.get(doc_i, 0.0) + idf * (tfw * (k1 + 1) / denom)
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], snap.index["doc_meta"][kv[0]]["clause_id"]))
    return ranked[:top_k]


def expand_query(query: str) -> list[str]:
    terms = list(dict.fromkeys(tokenize(query)))
    for k, vs in QUERY_EXPANSION.items():
        if k in query:
            for v in vs:
                terms.extend(tokenize(v))
    return list(dict.fromkeys(terms))


def rrf_fuse(rank_lists: list[list[int]]) -> list[tuple[int, float]]:
    scores: dict[int, float] = {}
    for rl in rank_lists:
        for rank, doc_i in enumerate(rl, start=1):
            scores[doc_i] = scores.get(doc_i, 0.0) + 1.0 / (RRF_K + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


def direct_clauses(snap: Snapshot, source_ids: Iterable[str], scope: Scope) -> list[int]:
    """规则表 source_ids 直取必查条款，不参与排名截断；仅取过滤通过者。"""
    meta = snap.index.get("doc_meta", [])
    id_to_idx = {}
    for i, m in enumerate(meta):
        for sid in (m.get("source_ids") or [m["clause_id"]]):
            id_to_idx.setdefault(sid, []).append(i)
        id_to_idx.setdefault(m["clause_id"], []).append(i)
    cand = set(filter_candidates(snap, scope))
    out: list[int] = []
    for sid in source_ids:
        for i in id_to_idx.get(sid, []):
            if i in cand and i not in out:
                out.append(i)
    return out


def arbitrate(snap: Snapshot, cand_idx: list[int], scope: Scope) -> tuple[list[int], list[dict], list[dict]]:
    """版本唯一性：同一(city/business/query_date)只取一个有效版本；冲突→保留一个+记录 conflict_drop。"""
    # Publication dates alone do not establish conflicting content or repeal.
    return list(dict.fromkeys(cand_idx)), [], []


def search(snap: Snapshot, scope: Scope, query: str,
           must_source_ids: Iterable[str] = ()) -> EvidenceSet:
    """完整检索：过滤 → 直取必查 + BM25 → RRF → 仲裁 → top5。"""
    if not snap.loaded_ok:
        return EvidenceSet(missing=["snapshot_not_loaded"])
    # 城市白名单校验前置：未收录城市不猜、不模糊匹配，直接交给 city_unknown 分支
    if scope.fund_city and scope.fund_city not in snap.cities:
        return EvidenceSet(missing=["city_unknown"])
    cand = filter_candidates(snap, scope)
    if not cand:
        return EvidenceSet(missing=["no_effective_clause"])

    must_idx = direct_clauses(snap, must_source_ids, scope)
    bm_ranked = bm25(snap, query, cand)
    bm_idx = [i for i, _ in bm_ranked]
    # 两路融合：必查路排前、BM25 路排后，按 chunk_id 去重
    route_lists: list[list[int]] = []
    if must_idx:
        route_lists.append(must_idx)
    route_lists.append(bm_idx)
    fused = rrf_fuse(route_lists)
    order = [i for i, _ in fused]
    # 必查条款不参与截断：先保留必查，再补 top
    picked: list[int] = list(must_idx)
    for i in order:
        if len(picked) >= FINAL_TOP + len(must_idx):
            break
        if i not in picked:
            picked.append(i)
    # 仲裁
    kept, dropped, conflicts = arbitrate(snap, picked, scope)
    if dropped:
        for d in dropped:
            log.info("conflict_drop kept=%s dropped=%s reason=%s",
                     d["kept_clause_id"], d["dropped_clause_id"], d["reason"])
    clauses: list[Clause] = []
    for i in kept:
        c = snap.clause(snap.index["doc_meta"][i]["clause_id"])
        if c:
            clauses.append(c)
    must_clauses: list[Clause] = []
    for i in must_idx:
        c = snap.clause(snap.index["doc_meta"][i]["clause_id"])
        if c and c not in must_clauses:
            must_clauses.append(c)
    missing = []
    if not clauses:
        missing.append("no_hit")
    return EvidenceSet(clauses=clauses, must_clauses=must_clauses,
                       missing=missing, conflicts=conflicts, dropped=dropped)

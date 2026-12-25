"""离线管道用例：分层、去重、分段、向量化、版本发布（要点第 6/13 节）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from offline import chunk, dedup, index_build, parse_md, release, scan
from offline.common import compute_version, md5_text
from offline.textops import cosine, hash_encode, tokenize

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "policies"


def _make_md(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_scan_only_md_and_hash(tmp_path):
    _make_md(tmp_path, "国家/全国_样例.md", "# 标题\n\n正文")
    (tmp_path / "ignore.txt").write_text("x", encoding="utf-8")
    out = tmp_path / "files.jsonl"
    res = scan.run(tmp_path, out)
    rows = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == 1 and rows[0]["relative_path"].endswith(".md")
    assert rows[0]["md5"] and res["total"] == 1 and res["parseable"] == 1


def test_parse_level_inference_and_quarantine(tmp_path):
    _make_md(tmp_path, "国家/全国_规定.md",
             "---\ntitle: 全国规定\nlevel: 国家\neff_from: 2024-01-01\nissuer: 住建部\n---\n# 全国规定\n\n正文内容。")
    _make_md(tmp_path, "无层级/unknown.md", "# 无层级\n\n正文")
    out_files = tmp_path / "files.jsonl"
    scan.run(tmp_path, out_files)
    out_parsed = tmp_path / "parsed.jsonl"
    parse_md.run(out_files, out_parsed, tmp_path)
    rows = [json.loads(l) for l in out_parsed.read_text(encoding="utf-8").splitlines() if l.strip()]
    ok = [r for r in rows if r["level"] == "国家"]
    assert ok and ok[0]["title"] == "全国规定" and ok[0]["eff_from"] == "2024-01-01"
    quarantined = [r for r in rows if r["quarantined"]]
    assert quarantined and "level" in quarantined[0]["missing_fields"]


def test_parse_city_and_province_inference(tmp_path):
    _make_md(tmp_path, "市/鄂州/鄂州市_细则.md",
             "---\ntitle: 鄂州细则\ncity: 鄂州市\neff_from: 2024-01-01\nissuer: 鄂州中心\n---\n# 鄂州细则\n\n正文。")
    _make_md(tmp_path, "省/湖北省/湖北省_意见.md",
             "---\ntitle: 湖北意见\nprovince: 湖北省\neff_from: 2024-01-01\nissuer: 湖北省住建厅\n---\n# 湖北意见\n\n正文。")
    files = tmp_path / "files.jsonl"
    scan.run(tmp_path, files)
    parsed = tmp_path / "parsed.jsonl"
    parse_md.run(files, parsed, tmp_path)
    rows = [json.loads(l) for l in parsed.read_text(encoding="utf-8").splitlines() if l.strip()]
    by_title = {r["title"]: r for r in rows}
    assert by_title["鄂州细则"]["city"] == "鄂州" and by_title["鄂州细则"]["level"] == "市"
    assert by_title["湖北意见"]["province"] == "湖北省" and by_title["湖北意见"]["level"] == "省"


def test_dedup_exact_body_and_docno(tmp_path):
    base = json.loads(json.dumps({
        "source_path": "a.md", "doc_no": None, "body": "同一篇正文内容，完全一致。",
        "quarantined": False, "md5": "m1", "parseable": True,
    }))
    same_body = dict(base, source_path="b.md", md5="m2")
    same_docno = dict(base, source_path="c.md", body="不同正文。", doc_no="建金〔2024〕1号", md5="m3")
    same_docno2 = dict(base, source_path="d.md", body="另一段不同正文。", doc_no="建金〔2024〕1号", md5="m4")
    kept, merges, manual = dedup.dedup([base, same_body, same_docno, same_docno2])
    reasons = {m["reason"] for m in merges}
    assert "exact_body" in reasons and "same_doc_no" in reasons
    assert len(kept) == 2


def test_dedup_normalizes_text_and_simhash():
    from offline.common import normalize_text
    assert normalize_text("  住房公积金　\n提取  ") == "住房公积金提取"
    a = dedup.simhash("住房公积金退休提取需要本人办理并提供身份证件")
    b = dedup.simhash("住房公积金退休提取需要本人办理并提供身份证件")
    assert dedup.similarity(a, b) == pytest.approx(1.0)
    assert dedup.hamming(a, a) == 0


def test_hash_encode_normalized_and_cosine():
    v1 = hash_encode("公积金提取", 256)
    v2 = hash_encode("公积金提取", 256)
    v3 = hash_encode("完全不同的一段文本", 256)
    assert len(v1) == 256
    assert cosine(v1, v2) == pytest.approx(1.0, abs=1e-5)
    assert abs(cosine(v1, v3)) < 0.5
    norm = sum(x * x for x in v1) ** 0.5
    assert norm == pytest.approx(1.0, abs=1e-5)


def test_tokenize_keeps_negation_and_bigrams():
    toks = tokenize("不得办理提取", keep_negation=True)
    assert any(t.startswith("bg:") for t in toks)
    assert "不" in toks or "不得" in toks


def test_chunk_clause_id_unique_across_docs():
    doc_a = {"source_path": "国家/a.md", "title": "A", "level": "国家", "eff_from": "2024-01-01",
             "body": "第一条 规定内容。\n第二条 其他内容。"}
    doc_b = {"source_path": "国家/b.md", "title": "B", "level": "国家", "eff_from": "2024-01-01",
             "body": "第一条 规定内容。\n第二条 其他内容。"}
    ca = chunk.chunk_doc(doc_a, "v1")
    cb = chunk.chunk_doc(doc_b, "v1")
    ids = [c["clause_id"] for c in ca + cb]
    assert len(ids) == len(set(ids))
    assert all(len(i.split("|")) == 4 for i in ids)


def test_index_build_postings_and_vectors():
    chunks = [
        {"clause_id": "v|d1|一|1", "version": "v", "level": "国家", "title": "退休提取规定",
         "clause_no": "第一条", "text": "退休人员账户封存后可以提取住房公积金。", "eff_from": "2024-01-01"},
        {"clause_id": "v|d1|二|1", "version": "v", "level": "国家", "title": "退休提取规定",
         "clause_no": "第二条", "text": "提取需本人办理。", "eff_from": "2024-01-01"},
    ]
    idx = index_build.build_index(chunks, dim=256)
    assert idx["n_docs"] == 2
    assert len(idx["vectors"]) == 2 and len(idx["vectors"][0]) == 256
    assert idx["k1"] == 1.2 and idx["b"] == 0.75
    assert any(k.startswith("bg:") for k in idx["postings"])


def test_release_manifest_and_promote(tmp_path):
    rdir = tmp_path / "releases" / "v1"
    rdir.mkdir(parents=True)
    (rdir / "chunks.jsonl").write_text('{"a":1}\n', encoding="utf-8")
    (rdir / "index.pkl").write_bytes(b"x")
    (rdir / "sources.jsonl").write_text("", encoding="utf-8")
    (rdir / "cities.json").write_text('{"cities":["北京"]}', encoding="utf-8")
    r = release.run("v1", tmp_path / "releases", do_promote=True)
    assert r.get("promoted") or r.get("ok")
    manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "v1" and manifest["products"]["index.pkl"]["md5"]
    cur = tmp_path / "releases" / "current"
    assert cur.is_symlink() and cur.resolve() == rdir.resolve()
    ver = release.verify_manifest(rdir)
    assert ver["_verified"] is True


def test_version_format():
    v = compute_version("abcdef1234567890")
    assert v == "abcdef1234-v1.0"

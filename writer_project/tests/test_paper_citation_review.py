"""인용 검토 정보 보존 — 오프라인 테스트 (네트워크 차단, LLM 0, 비용 0).

범위:
  (1) 인용 분류 경계 사례: 단일 · 묶음 · 범위 · 깨진 표기 · 범위 밖 번호 · 번호 오프셋 · 홑대괄호
  (2) 검증 상태가 chunk → 사이드카까지 남는지 (seed 통과 3종 · 실패 · 일반 검색 'not-verified')
  (3) 07-10 산출물 회귀 (원자료는 .gitignore 대상 → 파일 없으면 skip)
"""
from __future__ import annotations

import json
import re
import socket
from pathlib import Path

import pytest

from agent.paper_citation_review import (
    CITED, UNCITED, UNRESOLVED, SIDECAR_RESERVED_KEY,
    build_refs_sidecar, classify_citations, render_review_md,
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _boom(*a, **k):
        raise OSError("network blocked in test")
    monkeypatch.setattr(socket.socket, "connect", _boom)


# ── (1) 인용 분류 ─────────────────────────────────────────────────────────
# 두 섹션: S1 = 참고문헌 1..5 (offset 0), S2 = 6..10 (offset 5). 본문은 shift 이후 형태.
COUNTS = [5, 5]
NAMES = ["S1", "S2"]


def _cls(b1: str, b2: str = "## 2. S2"):
    return classify_citations([b1, b2], COUNTS, NAMES)


def test_single_canonical_with_punctuation():
    r = _cls("## 1. S1\n\nA [[1]]. B [[2]], C [[3]]")
    assert [r["status"][g] for g in (1, 2, 3, 4, 5)] == [CITED, CITED, CITED, UNCITED, UNCITED]
    assert r["cited_at"][1] == [{"section": "S1", "paragraph": 2}]
    assert r["unresolved"] == []


def test_offset_global_numbers_in_section2():
    r = _cls("## 1. S1", "## 2. S2\n\nX [[6]] [[10]].")
    assert r["status"][6] == CITED and r["status"][10] == CITED
    assert r["status"][1] == UNCITED          # 로컬 1 로 오독하지 않음


def test_bundle_is_unresolved_with_local_and_global_candidates():
    r = _cls("## 1. S1", "## 2. S2\n\nX [[2], [4]].")
    u = r["unresolved"]
    assert len(u) == 1 and u[0]["token"] == "[[2], [4]]" and u[0]["reason"] == "정본 외 표기"
    assert u[0]["candidates"] == [2, 4, 7, 9]  # 글로벌 2,4 + 로컬 2+5, 4+5
    for g in (2, 4, 7, 9):
        assert r["status"][g] == UNRESOLVED
    assert r["status"][6] == UNCITED


def test_comma_bundle_and_range():
    r = _cls("## 1. S1\n\nA [[1, 3]]. B [[2-4]].")
    toks = {u["token"]: u["candidates"] for u in r["unresolved"]}
    assert toks == {"[[1, 3]]": [1, 3], "[[2-4]]": [2, 3, 4]}   # 범위 안쪽 3 포함
    assert all(r["status"][g] == UNRESOLVED for g in (1, 2, 3, 4))


def test_broken_markers():
    r = _cls("## 1. S1\n\nA [[4]. B [5]]. C [[1], [[2]].")
    toks = [u["token"] for u in r["unresolved"]]
    assert toks == ["[[4]", "[5]]", "[[1],"]
    # [[1], [[2]] 변종: [[2]] 는 정본이라 shift 가 적용된 번호 → 인용
    assert r["status"][2] == CITED
    assert r["status"][1] == UNRESOLVED and r["status"][4] == UNRESOLVED
    assert r["status"][5] == UNRESOLVED


def test_out_of_range_numbers():
    r = _cls("## 1. S1\n\nA [[7]]. B [[99]].")
    by = {u["token"]: u for u in r["unresolved"]}
    assert by["[[7]]"]["reason"] == "섹션 범위 밖 번호" and by["[[7]]"]["candidates"] == [7]
    assert by["[[99]]"]["reason"] == "참고문헌 범위 밖 번호" and by["[[99]]"]["candidates"] == []
    assert r["status"][7] == UNRESOLVED       # 인용으로 세지 않음


def test_single_bracket_is_unresolved_and_prose_brackets_ignored():
    r = _cls("## 1. S1\n\nA [3]. \"I believe [Junior Mark] is [Senior Mark].\"")
    assert [u["token"] for u in r["unresolved"]] == ["[3]"]
    assert r["status"][3] == UNRESOLVED


def test_cited_wins_over_ambiguous_and_counts_sum():
    r = _cls("## 1. S1\n\nA [[2]]. B [[2], [3]].")
    assert r["status"][2] == CITED and r["status"][3] == UNRESOLVED
    assert sum(r["counts"].values()) == r["n_refs"] == 10


def test_length_mismatch_raises():
    with pytest.raises(ValueError):
        classify_citations(["a"], [1, 2])


# ── (2) 검증 상태 전파 ──────────────────────────────────────────────────────
def _oa(title, doi, uri="https://openalex.org/W1", domain="doi.org"):
    return {"chunks": [{"uri": uri, "title": title, "domain": domain, "authors": ["A"],
                        "year": 2020, "venue": "V", "doi": doi, "abstract": "abs"}]}


@pytest.fixture
def seed_env(tmp_path, monkeypatch):
    seeds = {"references": [
        {"id": "s-doi", "section": "introduction", "priority": "core",
         "fetch_key": {"title": "Alpha trademark study"}, "verify_labels": {"doi": "10.1/a"}},
        {"id": "s-arx", "section": "introduction", "priority": "core",
         "fetch_key": {"title": "Beta preprint"}, "verify_labels": {"arxiv": "2101.00001"}},
        {"id": "s-title", "section": "introduction", "priority": "core",
         "fetch_key": {"title": "Gamma law review article"}},
        {"id": "s-fail", "section": "introduction", "priority": "core",
         "fetch_key": {"title": "Delta original"}, "verify_labels": {"doi": "10.1/d"}},
        {"id": "s-none", "section": "introduction", "priority": "core",
         "fetch_key": {"title": "Epsilon missing"}},
    ]}
    p = tmp_path / "seeds.json"
    p.write_text(json.dumps(seeds), encoding="utf-8")
    monkeypatch.setenv("SEED_REFERENCES_PATH", str(p))
    monkeypatch.delenv("SEED_DRY", raising=False)

    table = {
        "Alpha trademark study": _oa("Alpha trademark study", "10.1/a"),
        "Beta preprint": _oa("Beta preprint", "10.48550/arxiv.2101.00001"),
        "Gamma law review article": _oa("Gamma law review article", None, domain="example.org"),
        "Delta original": _oa("Totally different work", "10.9/x"),
        "Epsilon missing": {"chunks": []},
    }
    general = {"chunks": [{"uri": "https://ex.org/g", "title": "General hit", "domain": "ex.org",
                           "authors": [], "year": 2021, "venue": None, "doi": "10.2/g",
                           "abstract": ""}]}

    import tools.web_rag.openalex as oa
    import tools.web_rag.semantic_scholar as ss
    import tools.web_rag.vertex_search as vx
    monkeypatch.setattr(oa, "openalex_search", lambda q: table.get(q, general))
    monkeypatch.setattr(ss, "semantic_scholar_search", lambda q: {"chunks": []})
    monkeypatch.setattr(vx, "vertex_web_search", lambda q: {"chunks": []})


def test_verify_state_reaches_sidecar(seed_env):
    from agent.web_search import paper_section_fetch
    rejects: list[dict] = []
    chunks = paper_section_fetch("topic", "Introduction", seed_rejects=rejects)
    for c in chunks:
        c["_section"] = "Introduction"

    by_title = {c["title"]: c for c in chunks}
    assert by_title["Alpha trademark study"]["_review"]["verify"] == "doi-match"
    assert by_title["Beta preprint"]["_review"]["verify"] == "arxiv-match(2101.00001)"
    assert by_title["Gamma law review article"]["_review"]["verify"].startswith("title-jaccard=")
    assert by_title["General hit"]["_review"] == {"origin": "search", "verify": "not-verified"}
    # 집계 영향 0: seed 최상위에는 uri/domain 을 싣지 않는다 (기존 동작 유지)
    assert "domain" not in by_title["Alpha trademark study"]

    reasons = {r["seed_id"]: r["reason"] for r in rejects}
    assert reasons == {"s-fail": "verification-failed", "s-none": "not-retrieved"}
    assert "Delta original" not in by_title            # 실패 seed 는 참고문헌에 없음

    body = "## 1. Introduction\n\nA [[1]]."
    cls = classify_citations([body], [len(chunks)], ["Introduction"])
    apa = [f"APA {i}" for i in range(1, len(chunks) + 1)]
    side = build_refs_sidecar(chunks, apa, cls, [{**r, "section": "Introduction"} for r in rejects])

    entries = {k: v for k, v in side.items() if k != SIDECAR_RESERVED_KEY}
    assert len(entries) == len(chunks)                  # 미인용 포함 전 문헌 수록
    e = {v["title"]: v for v in entries.values()}
    assert e["Alpha trademark study"]["verify"] == "doi-match"
    assert e["Alpha trademark study"]["origin"] == "seed"
    assert e["Alpha trademark study"]["domain_doi_org"] is True   # B4 사실 (검증 상태와 별도 필드)
    assert e["Alpha trademark study"]["url"] == "https://openalex.org/W1"
    assert e["Beta preprint"]["verify"] == "arxiv-match"
    assert e["Beta preprint"]["verify_detail"] == "arxiv-match(2101.00001)"
    assert e["Gamma law review article"]["verify"] == "title-jaccard"
    assert e["Gamma law review article"]["id_key"].startswith("uri:")   # doi 없음 → 대체 키
    assert e["General hit"]["verify"] == "not-verified"
    assert e["General hit"]["origin"] == "search"
    # 기존 .refs.json 키 유지
    for v in entries.values():
        assert {"marker", "url", "label", "text", "source", "title"} <= set(v)
    assert [r["reason"] for r in side[SIDECAR_RESERVED_KEY]["seed_rejected"]] == \
        ["verification-failed", "not-retrieved"]

    md = render_review_md(side, "paper_x.md")
    assert "검증 안 함" in md and "DOI 일치" in md and "verification-failed" in md
    assert "## 미인용 수집 문헌" in md


def test_rejects_none_keeps_return_identical(seed_env):
    from agent.web_search import _load_and_hydrate_seeds
    a = _load_and_hydrate_seeds("Introduction")
    b = _load_and_hydrate_seeds("Introduction", rejects=[])
    assert a == b and len(a) == 3


# ── (3) 07-10 산출물 회귀 ────────────────────────────────────────────────────
_OUT = Path(__file__).resolve().parents[1] / "scripts" / "output" / "§paper-writer-1"
_MD_0710 = _OUT / "paper_consumer_perceived_trademark_similarity_and_likelihood_of_co_20260710_132826.md"
_MEAS = _OUT / "c_paper_measurement.json"


@pytest.mark.skipif(not (_MD_0710.exists() and _MEAS.exists()),
                    reason="07-10 원자료(.gitignore 대상) 없음")
def test_regression_0710_counts():
    run = [r for r in json.loads(_MEAS.read_text(encoding="utf-8"))["runs"]
           if r.get("phase") == "measure"][0]
    if run.get("files", {}).get("md_path", "").rsplit("/", 1)[-1] != _MD_0710.name:
        pytest.skip("c_paper_measurement.json 이 07-10 런의 것이 아님 (이후 런이 덮어씀)")
    secs = run["sections"]
    counts = [run["per_section"][s]["chunks_count"] for s in secs]
    body = _MD_0710.read_text(encoding="utf-8").partition("\n## References")[0]
    parts = [p for p in re.split(r"(?m)^(?=## \d+\. )", body) if p.strip()]
    r = classify_citations(parts, counts, secs)
    assert r["counts"] == {CITED: 9, UNCITED: 55, UNRESOLVED: 25}
    assert len(r["unresolved"]) == 19

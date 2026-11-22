# agent/paper_citation_review.py — 논문 경로 인용 검토 정보 보존
"""참고문헌마다 "검증 이력"과 "본문 인용 상태"를 남긴다 (사이드카 + 검토 md).

⚠️ 이 모듈이 판정하지 않는 것 (효과 과장 금지):
  - writer LLM 이 왜 그 문헌을 골랐는지
  - 초록 240자가 그 주장을 뒷받침하기에 충분한지
  - "본문에 인용됨" ≠ "그 문헌이 주장을 뒷받침함" — 여기서 '인용' 은 마커 존재만 뜻한다.

입력 전제 (measure_paper._run_one_paper 기준):
  - section_bodies[i] 는 catch 80 shift(_shift_citation_markers) **이후** 본문.
    정본 [[N]] 은 전체(글로벌) 번호, 정본 외 표기는 shift 되지 않아 의미가 불확정.
  - section_counts[i] = 섹션 i 의 chunk 수. 참고문헌 = 섹션 chunk 를 순서대로 이어붙인 것.

해석 규칙 (STOP 1 승인안):
  - 정본 [[N]] (뒤 문장부호 무관), N 이 자기 섹션 범위 안 → '인용'.
  - 정본 [[N]], 자기 섹션 범위 밖 → '확인 불가' (writer 는 자기 섹션 목록만 받음).
  - 정본 외 표기 중 숫자를 포함한 대괄호 덩어리 (묶음 [[3], [5]] · [[3, 5]] · 범위 [[3-5]] ·
    깨진 [[14] / [14]] · 홑대괄호 [3]) → '확인 불가'. 후보 = 섹션-로컬 읽기 + 글로벌 읽기 둘 다.
  - 숫자 없는 대괄호 ([Junior Mark] 등) 는 인용 표기가 아니므로 무시.
  - 문헌별: 해석 가능한 인용 ≥1 → '인용' / 아니고 확인 불가 후보에 포함 → '확인 불가' / 그 외 '미인용'.
"""
from __future__ import annotations

import re
from typing import Any, Optional

CITED, UNCITED, UNRESOLVED = "인용", "미인용", "확인 불가"

_CANON_RE = re.compile(r"\[\[(\d+)\]\]")
# 정본 제거 후 남은 대괄호 덩어리 (대괄호·숫자·쉼표·공백·하이픈류만으로 구성, '[' 로 시작)
_BRACKET_RUN_RE = re.compile(r"\[[\[\]\d,\s\-–—]*")

SIDECAR_RESERVED_KEY = "_review"
LIMITS_NOTE = (
    "'인용' 은 본문에 해석 가능한 [[N]] 마커가 있다는 뜻일 뿐, 그 문헌이 주장을 뒷받침한다는 "
    "판정이 아니다. writer 가 왜 그 문헌을 골랐는지, 초록 240자가 충분한지는 판정하지 않는다."
)


def _paragraphs(body: str) -> list[str]:
    """빈 줄 기준 문단 분할 (빈 블록 제외). 1-based 로 보고한다 (헤딩 줄 = 문단 1)."""
    return [b for b in re.split(r"\n[ \t]*\n", body or "") if b.strip()]


def _scan_paragraph(para: str) -> tuple[list[int], list[str]]:
    """문단 → (정본 [[N]] 번호들, 정본 외 숫자 포함 대괄호 토큰들)."""
    canon = [int(m.group(1)) for m in _CANON_RE.finditer(para)]
    rest = _CANON_RE.sub(lambda m: " " * len(m.group()), para)
    others: list[str] = []
    for m in _BRACKET_RUN_RE.finditer(rest):
        tok = m.group().strip()
        if re.search(r"\d", tok):
            others.append(tok)
    return canon, others


def _token_numbers(tok: str, max_span: int = 50) -> list[int]:
    """토큰 안 번호 전부. 범위 a-b 는 펼친다 (역순·과대 범위는 양 끝만)."""
    nums: list[int] = []
    for a, b in re.findall(r"(\d+)\s*[-–—]\s*(\d+)", tok):
        a_i, b_i = int(a), int(b)
        nums += list(range(a_i, b_i + 1)) if 0 <= b_i - a_i <= max_span else [a_i, b_i]
    nums += [int(x) for x in re.findall(r"\d+", re.sub(r"\d+\s*[-–—]\s*\d+", " ", tok))]
    return nums


def classify_citations(section_bodies: list[str], section_counts: list[int],
                       section_names: Optional[list[str]] = None) -> dict:
    """본문 → 참고문헌 번호별 3분류.

    Returns:
      {"n_refs": int,
       "status": {g: '인용'|'미인용'|'확인 불가'},
       "cited_at": {g: [{"section": str, "paragraph": int}]},
       "ambiguous": {g: ["<section> 문단 <p>: <token>", ...]},
       "unresolved": [{"section", "paragraph", "token", "reason", "candidates": [g...]}],
       "counts": {'인용': n, '미인용': n, '확인 불가': n}}
    """
    if len(section_bodies) != len(section_counts):
        raise ValueError(f"section_bodies({len(section_bodies)}) != section_counts({len(section_counts)})")
    names = list(section_names or [f"section {i + 1}" for i in range(len(section_bodies))])
    offsets = [sum(section_counts[:i]) for i in range(len(section_counts))]
    n_refs = sum(section_counts)

    cited_at: dict[int, list[dict]] = {}
    unresolved: list[dict] = []
    for si, body in enumerate(section_bodies):
        lo, hi = offsets[si] + 1, offsets[si] + section_counts[si]
        for pi, para in enumerate(_paragraphs(body), 1):
            canon, others = _scan_paragraph(para)
            for g in canon:
                if lo <= g <= hi:
                    cited_at.setdefault(g, []).append({"section": names[si], "paragraph": pi})
                else:
                    unresolved.append({
                        "section": names[si], "paragraph": pi, "token": f"[[{g}]]",
                        "reason": "섹션 범위 밖 번호" if 1 <= g <= n_refs else "참고문헌 범위 밖 번호",
                        "candidates": [g] if 1 <= g <= n_refs else [],
                    })
            for tok in others:
                cand: set[int] = set()
                for n in _token_numbers(tok):
                    if 1 <= n <= section_counts[si]:
                        cand.add(offsets[si] + n)      # 섹션-로컬 읽기 (shift 미적용)
                    if 1 <= n <= n_refs:
                        cand.add(n)                    # 글로벌 읽기 (이전 섹션 복사 가능성)
                unresolved.append({
                    "section": names[si], "paragraph": pi, "token": tok,
                    "reason": "정본 외 표기", "candidates": sorted(cand),
                })

    ambiguous: dict[int, list[str]] = {}
    for u in unresolved:
        for g in u["candidates"]:
            ambiguous.setdefault(g, []).append(f"{u['section']} 문단 {u['paragraph']}: {u['token']}")

    status: dict[int, str] = {}
    for g in range(1, n_refs + 1):
        status[g] = CITED if g in cited_at else (UNRESOLVED if g in ambiguous else UNCITED)
    counts = {CITED: 0, UNCITED: 0, UNRESOLVED: 0}
    for s in status.values():
        counts[s] += 1
    return {"n_refs": n_refs, "status": status, "cited_at": cited_at,
            "ambiguous": ambiguous, "unresolved": unresolved, "counts": counts}


def _norm_title(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^0-9a-z가-힣]+", " ", (t or "").lower())).strip()


def _id_key(chunk: dict, review: dict) -> str:
    doi = (chunk.get("doi") or "").strip().lower()
    if doi:
        return f"doi:{doi}"
    uri = (chunk.get("uri") or review.get("uri") or "").strip()
    if uri:
        return f"uri:{uri}"
    return f"title:{_norm_title(chunk.get('title') or '')}|{chunk.get('year') or 'n.d.'}"


def _verify_fields(review: dict) -> tuple[str, Optional[str]]:
    """chunk['_review']['verify'] → (분류, 원문 상세). 기록된 값만 옮긴다."""
    raw = review.get("verify")
    if not raw:
        return "unrecorded", None          # _review 없는 chunk (구 코드 산출 등)
    if raw == "not-verified":
        return "not-verified", None
    for kind in ("doi-match", "arxiv-match", "title-jaccard"):
        if raw.startswith(kind):
            return kind, raw
    return "unrecorded", raw


def build_refs_sidecar(chunks: list[dict], apa_lines: list[str], classification: dict,
                       seed_rejects: Optional[list[dict]] = None) -> dict:
    """research-pipeline `.refs.json` 형식 재사용 + 필드 추가.

    기존 키 (marker/url/label/text/source/title) 유지 — 키 = 참고문헌 번호(문자열).
    차이: (1) 미인용 포함 전 문헌 수록, (2) 번호 재할당 없음(참고문헌 번호 그대로).
    예약 키 `_review` = 문헌에 붙일 수 없는 정보 (해석 불가 표기 · 채택되지 않은 시드).
    """
    if len(chunks) != classification["n_refs"]:
        raise ValueError(f"chunks({len(chunks)}) != n_refs({classification['n_refs']})")
    out: dict[str, Any] = {}
    for g, ch in enumerate(chunks, 1):
        rv = ch.get("_review") or {}
        url = (ch.get("uri") or rv.get("uri") or "").strip()
        domain = (ch.get("domain") or rv.get("domain") or "").strip().lower()
        verify, verify_detail = _verify_fields(rv)
        out[str(g)] = {
            # ── 기존 .refs.json 키 ──
            "marker": str(g),
            "url": url,
            "label": apa_lines[g - 1] if g - 1 < len(apa_lines) else "",
            "text": ch.get("abstract") or "",
            "source": url,
            "title": ch.get("title") or "",
            # ── 추가 필드 ──
            "section": ch.get("_section"),
            "backend": ch.get("_backend"),
            "id_key": _id_key(ch, rv),
            "doi": ch.get("doi"),
            "origin": rv.get("origin") or "unrecorded",
            "seed_id": rv.get("seed_id"),
            "verify": verify,
            "verify_detail": verify_detail,
            # B4 사실 (검증 상태 아님): 도메인 미추출 DOI 보유 → doi.org 로 통과
            "domain_doi_org": domain == "doi.org",
            "citation": classification["status"][g],
            "cited_at": classification["cited_at"].get(g, []),
            "ambiguous_tokens": classification["ambiguous"].get(g, []),
        }
    out[SIDECAR_RESERVED_KEY] = {
        "note": LIMITS_NOTE,
        "counts": classification["counts"],
        "unresolved_tokens": classification["unresolved"],
        "seed_rejected": list(seed_rejects or []),
    }
    return out


_ORIGIN_KO = {"seed": "시드", "search": "일반 검색", "unrecorded": "기록 없음"}
_VERIFY_KO = {"doi-match": "DOI 일치", "arxiv-match": "arXiv 일치", "title-jaccard": "제목 일치율",
              "not-verified": "검증 안 함", "unrecorded": "기록 없음"}


def _entry_line(g: str, e: dict) -> str:
    v = _VERIFY_KO.get(e["verify"], e["verify"])
    if e.get("verify_detail") and e["verify"] != "doi-match":
        v += f" `{e['verify_detail']}`"
    parts = [f"출처: {_ORIGIN_KO.get(e['origin'], e['origin'])}", f"검증: {v}",
             f"섹션: {e.get('section') or '?'}"]
    if e.get("domain_doi_org"):
        parts.append("도메인: doi.org (B4)")
    if e["cited_at"]:
        parts.append("인용 위치: " + ", ".join(f"{c['section']} 문단 {c['paragraph']}" for c in e["cited_at"]))
    if e["ambiguous_tokens"]:
        parts.append("후보로 걸린 표기: " + ", ".join(f"`{t}`" for t in e["ambiguous_tokens"]))
    return f"- **[{g}]** {e['label']}\n  - " + " · ".join(parts)


def render_review_md(sidecar: dict, paper_name: str = "") -> str:
    """연구자 검토용 md. 논문 본문(.md/.docx)과 별개 파일. 원래 번호 유지, 3묶음."""
    meta = sidecar[SIDECAR_RESERVED_KEY]
    entries = {k: v for k, v in sidecar.items() if k != SIDECAR_RESERVED_KEY}
    c = meta["counts"]
    lines = [f"# 인용 검토{(' — ' + paper_name) if paper_name else ''}", "",
             f"> {meta['note']}", "",
             f"참고문헌 {len(entries)}건 = 본문 인용 {c[CITED]} · 미인용 수집 문헌 {c[UNCITED]} · "
             f"확인 불가 {c[UNRESOLVED]}", ""]
    for title, st in (("본문 인용", CITED), ("미인용 수집 문헌 (검토용 — 삭제하지 않음)", UNCITED),
                      ("확인 불가", UNRESOLVED)):
        group = [(k, v) for k, v in entries.items() if v["citation"] == st]
        lines += [f"## {title} ({len(group)})", ""]
        lines += [_entry_line(k, v) for k, v in group] or ["(없음)"]
        lines.append("")
    lines += [f"## 해석 불가 표기 ({len(meta['unresolved_tokens'])})", ""]
    lines += [f"- {u['section']} 문단 {u['paragraph']}: `{u['token']}` — {u['reason']}"
              f" (후보: {', '.join(map(str, u['candidates'])) or '없음'})"
              for u in meta["unresolved_tokens"]] or ["(없음)"]
    lines += ["", f"## 채택되지 않은 시드 ({len(meta['seed_rejected'])})", ""]
    lines += [f"- {r.get('section') or '?'} · `{r.get('seed_id')}` — {r.get('reason')}"
              f"{(' (' + r['detail'] + ')') if r.get('detail') else ''}: {r.get('title', '')}"
              for r in meta["seed_rejected"]] or ["(없음)"]
    return "\n".join(lines) + "\n"

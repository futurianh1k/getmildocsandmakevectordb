"""수집된 문서(data/runs/*)로 RAG용 청크 데이터셋을 만든다.

단계
1. 문서 선별: 여러 작업 폴더의 같은 문서는 하나로, '전체' 파일이 있으면 본문/부록 파일 제외, 영문본 제외(옵션)
2. PDF 레이아웃 분석(PyMuPDF): 글자 크기/폰트로 장·절·항 제목, 본문, 각주, 도표 캡션/라벨을 구분
   - 쪽번호/머리말/꼬리말, 본문 영역 밖의 세로 탭(제/1/장) 제거
3. 목차 기반 청킹: 장 > 절 > 항 단위로 문장 경계에서 자르고, 페이지 범위와 section_path를 기록
4. 도표 청크: 캡션 + PDF 텍스트 라벨(수치)을 묶어 figure 청크로 저장 (VLM 설명은 후속 단계에서 추가)

사용: python dataset_builder.py --runs data/runs --out dataset [--title "2022년 국방백서"] [--include-en]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


from storage import jsonl_line, jsonl_rows, resolve_job_path
from text_quality import is_garbled
from pdf_layout import CHAPTER_RE, SENT_END_RE, Figure, PdfAnalyzer
from ocr_docs import HybridDoc, OcrDoc, clean_table_rows, ocr_key, _ocr_mode

# ---------------------------------------------------------------------------
# 1. 문서 선별
# ---------------------------------------------------------------------------

EN_RE = re.compile(r"영문|english|\beng\b", re.I)
EDITION_RE = [("전체", re.compile(r"전체|합본|full", re.I)),
              ("본문", re.compile(r"본문|main", re.I)),
              ("부록", re.compile(r"부록|appendix|annex", re.I))]
YEAR_RE = re.compile(r"(19[5-9]\d|20[0-4]\d)")


def _edition(name: str) -> str:
    for ed, rx in EDITION_RE:
        if rx.search(name):
            return ed
    return ""


def _lang(name: str) -> str:
    return "en" if EN_RE.search(name) else "ko"


def load_documents(runs_root: Path) -> list[dict]:
    """모든 작업 폴더의 documents.jsonl에서 문서를 모으고 source_url 기준으로 최신 1건만 남긴다.

    local_path/converted_pdf_path는 작업 폴더(jsonl.parent) 기준 상대경로로 저장돼 있다
    (이전 버전은 절대경로, Windows 경로도 포함). resolve_job_path로 현재 머신 기준 절대경로로
    바꿔서 돌려주므로, 이 함수가 돌려준 attachments의 경로는 그대로 열어 쓸 수 있다."""
    docs: dict[str, dict] = {}
    for jsonl in sorted(runs_root.glob("*/documents.jsonl")):
        job_dir = jsonl.parent
        for line in jsonl_rows(jsonl.read_text(encoding="utf-8", errors="ignore")):
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("status") not in {"OK", "PARTIAL"}:
                continue
            atts = []
            for a in d.get("attachments") or []:
                local = resolve_job_path(job_dir, a.get("local_path", ""))
                if not local.exists():
                    continue
                a = {**a, "local_path": str(local)}
                conv = a.get("converted_pdf_path")
                conv_resolved = resolve_job_path(job_dir, conv) if conv else None
                a["converted_pdf_path"] = str(conv_resolved) if conv_resolved and conv_resolved.exists() else ""
                atts.append(a)
            if not atts:
                continue
            d["attachments"] = atts
            d["run_id"] = job_dir.name
            docs[d["source_url"]] = d  # 정렬된 순서이므로 나중 작업이 덮어쓴다
    return list(docs.values())


def select_files(doc: dict, include_en: bool) -> list[dict]:
    """문서의 첨부 중 데이터셋에 넣을 PDF를 고른다. HWP·HWPX 는 바꾼 PDF(office_convert)를 쓴다."""
    files = []
    for a in doc["attachments"]:
        path = Path(a.get("converted_pdf_path") or a["local_path"])
        if path.suffix.lower() != ".pdf":
            continue
        name = f"{a.get('display_title', '')} {path.stem}"
        files.append({"path": path, "name": path.name, "lang": _lang(name), "edition": _edition(name),
                      "sha256": a.get("sha256", "")})
    if not include_en:
        files = [f for f in files if f["lang"] == "ko"]
    out = []
    for lang in {f["lang"] for f in files}:
        same = [f for f in files if f["lang"] == lang]
        # '전체'는 본문과 부록을 모두 담는다. 있으면 그것만 쓰고(함께 넣으면 중복), 없으면 본문·부록을 각각 넣는다.
        if any(f["edition"] == "전체" for f in same):
            same = [f for f in same if f["edition"] not in {"본문", "부록"}]
        out.extend(same)
    # 같은 파일 내용(sha256)은 한 번만
    seen, uniq = set(), []
    for f in sorted(out, key=lambda f: f["name"]):
        key = f["sha256"] or str(f["path"])
        if key not in seen:
            seen.add(key)
            uniq.append(f)
    return uniq


def readable_figure(fig: Figure, vlm: dict | None) -> tuple[Figure, dict | None] | None:
    """도표의 PDF 글자가 깨졌으면 그 부분만 버린다. 이미지를 보고 쓴 VLM 설명은 남긴다. 읽을 것이 없으면 None."""
    bad_caption = fig.untrusted_text or is_garbled(fig.caption)
    bad_labels = fig.untrusted_text or is_garbled("\n".join(fig.labels))
    pdf_text = (vlm or {}).get("pdf_text") or []
    bad_pdf_text = fig.untrusted_text or is_garbled("\n".join(pdf_text))
    if not (bad_caption or bad_labels or bad_pdf_text):
        return fig, vlm
    clean = Figure(fig.page, "" if bad_caption else fig.caption, [] if bad_labels else fig.labels, fig.bbox, fig.kind)
    if vlm:
        return clean, {**vlm, "pdf_text": [] if bad_pdf_text else pdf_text}
    return (clean, None) if clean.labels else None


# 2. PDF 레이아웃 분석은 pdf_layout.py, 스캔 문서(OCR) 읽기는 ocr_docs.py 에 있다.

# ---------------------------------------------------------------------------
# 3. 목차 기반 청킹
# ---------------------------------------------------------------------------

@dataclass
class Section:
    path: list[str]
    units: list[tuple[str, int, int]] = field(default_factory=list)  # (문장/소제목, 시작쪽, 끝쪽)


def build_sections(an: PdfAnalyzer, page_path: dict[int, str] | None = None,
                   stats: dict | None = None) -> list[Section]:
    """page_path가 주어지면 각 페이지에서 마지막으로 유효했던 section_path를 기록한다(도표/표용).
    글자가 깨진 문단·제목은 버리고 stats["dropped_garbled"]에 센다."""
    sections: list[Section] = []
    stack: list[str] = ["", "", ""]  # 장, 절, 항
    cur = Section(path=["앞부분"])
    pending_chapter = False
    for b in an.blocks():
        if is_garbled(b["text"]):
            if stats is not None:
                stats["dropped_garbled"] = stats.get("dropped_garbled", 0) + 1
            continue
        if page_path is not None:
            page_path[b["page"]] = " > ".join(cur.path)
        if b["type"] in {"heading", "minor"}:
            level = an.heading_level(b)
            if level == 4:
                pending_chapter = False
                cur.units.append((f"■ {b['text']}", b["page"], b.get("page_end", b["page"])))
                continue
            if pending_chapter and level == 2 and not CHAPTER_RE.match(b["text"]):
                stack[0] = f"{stack[0]} {b['text']}"  # 장 번호 뒤의 장 제목
                cur.path = [stack[0]]
                continue
            if cur.units:
                sections.append(cur)
            stack[level - 1] = b["text"]
            for i in range(level, 3):
                stack[i] = ""
            # 장 번호만 있는 제목('제1장')일 때만 다음 제목을 장 제목으로 붙인다(목차 페이지가 줄줄이 붙지 않게)
            pending_chapter = level == 1 and not CHAPTER_RE.sub("", b["text"]).strip()
            cur = Section(path=[s for s in stack if s])
            if page_path is not None:
                page_path[b["page"]] = " > ".join(cur.path)
            continue
        pending_chapter = False
        text = b["text"].strip()
        if not text:
            continue
        if b["type"] == "footnote":
            cur.units.append((f"[주] {text}", b["page"], b.get("page_end", b["page"])))
            continue
        for sent in SENT_END_RE.split(text):
            if sent.strip():
                cur.units.append((sent.strip(), b["page"], b.get("page_end", b["page"])))
    if cur.units:
        sections.append(cur)
    return sections


def chunk_section(sec: Section, target: int, max_len: int, min_len: int) -> list[dict]:
    chunks: list[dict] = []
    buf: list[tuple[str, int, int]] = []

    def flush():
        if buf:
            chunks.append({"text": " ".join(t for t, _, _ in buf), "page_start": min(p for _, p, _ in buf),
                           "page_end": max(end for _, _, end in buf)})

    # 문장 경계가 없는 아주 긴 단위(OCR 목록·지도 글자 등)는 공백 기준으로 max_len 이하로 자른다
    units: list[tuple[str, int, int]] = []
    for unit in sec.units:
        text, page = unit[:2]
        page_end = unit[2] if len(unit) > 2 else page  # 기존 평가 코드의 2-tuple도 허용
        while len(text) > max_len:
            cut = text.rfind(" ", 0, max_len)
            cut = cut if cut > max_len // 2 else max_len
            units.append((text[:cut].strip(), page, page_end))
            text = text[cut:].strip()
        if text:
            units.append((text, page, page_end))

    size = 0
    for text, page, page_end in units:
        if text.startswith("■ ") and size >= target * 0.6:
            flush()  # 충분히 모였으면 소제목에서 끊는다
            buf, size = [], 0
        if size + len(text) > max_len and size >= min_len:
            flush()
            # 겹침: 앞 청크의 마지막 문장(소제목/주석 제외, 200자 이하)
            tail = buf[-1] if buf and not buf[-1][0].startswith(("■ ", "[주]")) and len(buf[-1][0]) <= 200 else None
            buf, size = ([tail] if tail else []), (len(tail[0]) if tail else 0)
        buf.append((text, page, page_end))
        size += len(text) + 1
        if size >= target and text.endswith(("다.", ".", "다", "음.", "함.")):
            flush()
            tail = buf[-1] if len(buf[-1][0]) <= 200 else None
            buf, size = ([tail] if tail else []), (len(tail[0]) if tail else 0)
    if buf and (not chunks or size > len(buf[0][0]) + 1 or len(buf) > 1):
        flush()
    # 너무 짧은 마지막 청크는 앞 청크에 붙인다
    if len(chunks) >= 2 and len(chunks[-1]["text"]) < min_len:
        last = chunks.pop()
        chunks[-1]["text"] += " " + last["text"]
        chunks[-1]["page_end"] = max(chunks[-1]["page_end"], last["page_end"])
    return chunks


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------

def _split_rows(rows: list[str], max_len: int, header_rows: int = 2) -> list[list[str]]:
    """긴 표는 행 단위로 나누고 각 조각 앞에 머리행을 반복한다."""
    if sum(len(r) + 1 for r in rows) <= max_len * 1.5 or len(rows) <= header_rows + 1:
        return [rows]
    header, body = rows[:header_rows], rows[header_rows:]
    parts, cur, size = [], [], sum(len(r) + 1 for r in header)
    for r in body:
        if cur and size + len(r) > max_len:
            parts.append(header + cur)
            cur, size = [], sum(len(x) + 1 for x in header)
        cur.append(r)
        size += len(r) + 1
    if cur:
        parts.append(header + cur)
    return parts


def _load_vlm(vlm_dir: Path, figure_id: str) -> dict | None:
    """figure_enricher.py가 만든 VLM 결과(dataset/vlm/<figure_id>.json)."""
    path = Path(vlm_dir) / f"{figure_id}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _described_figures(vlm_dir: Path) -> dict[tuple[str, str, str], str]:
    """VLM 결과가 있는 도표를 내용(문서, 종류, 캡션+글자)으로 찾는 표. figure_id 에는 파일 이름과 쪽이 들어가므로
    같은 도표를 다른 파일(본문·부록 → 전체)에서 읽으면 id 가 달라진다. 그때 이미 만든 설명을 찾는 데 쓴다."""
    path = vlm_dir.parent / "figures.jsonl"
    if not path.exists():
        return {}
    found: dict[tuple[str, str, str], str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            key = (r["document_id"], r["kind"], _norm_hash(r["caption"] + "\n".join(r["pdf_labels"])))
            fid = r["figure_id"]
        except (ValueError, KeyError, TypeError):
            continue
        if (vlm_dir / f"{fid}.json").exists():
            found.setdefault(key, fid)
    return found


def _reuse_vlm(vlm_dir: Path, earlier_id: str, figure_id: str) -> dict | None:
    """같은 도표의 이전 VLM 결과와 이미지를 새 figure_id 로 복사해 둔다(다음 빌드와 figure_enricher 가 바로 찾는다)."""
    vlm = _load_vlm(vlm_dir, earlier_id)
    if vlm is None:
        return None
    vlm = {**vlm, "figure_id": figure_id, "reused_from": earlier_id}
    old_image, new_image = (vlm_dir.parent / "figures" / f"{i}.png" for i in (earlier_id, figure_id))
    if old_image.exists():
        shutil.copyfile(old_image, new_image)
        vlm["image_path"] = str(new_image.resolve())
    (vlm_dir / f"{figure_id}.json").write_text(json.dumps(vlm, ensure_ascii=False, indent=2), encoding="utf-8")
    return vlm


def _is_headerless(rows: list[str]) -> bool:
    """첫 행이 머리행이 아니라 숫자 행이면(표가 조각으로 잘린 경우) True."""
    if not rows:
        return False
    cells = [c.strip() for c in rows[0].strip("|").split("|") if c.strip()]
    return bool(cells) and sum(bool(re.fullmatch(r"[\d,.△▲%\s-]+|동결", c)) for c in cells) >= len(cells) * 0.6


def _vlm_parts(fig: Figure, vlm: dict, max_len: int, section_path: str = "") -> tuple[list[str], dict]:
    """VLM 설명 + Markdown 표 + 원본 PDF 글자로 도표 청크 텍스트를 만든다. 긴 표는 행 단위로 나눈다."""
    table = (vlm.get("table_markdown") or "").strip()
    rows = clean_table_rows(table)
    description = vlm.get("description", "").strip()
    heading = section_path.split(" > ")[-1] if section_path else ""
    if fig.caption:
        title = fig.caption
    elif fig.kind == "table" and heading:
        # 캡션 없는 표는 VLM이 지은 제목이 틀리는 경우가 있다(병사 봉급 표 조각을 '국방비 동결 기준금액'으로).
        # 표가 속한 문서 제목을 쓴다.
        title = f"{heading} (표)"
    else:
        title = vlm.get("title") or ""
    if fig.kind == "table" and not fig.caption and _is_headerless(rows):
        description = ""  # 머리행 없는 조각은 VLM이 맥락 없이 지은 설명이라 믿기 어렵다
    head = "\n".join(x for x in (title, description) if x)
    pdf_text = " / ".join(vlm.get("pdf_text") or fig.labels)
    pdf_line = f"(원본 글자) {pdf_text[:1200]}" if pdf_text else ""
    if vlm.get("visual_type") == "table" and vlm.get("coverage", 0) >= 0.95:
        pdf_line = ""  # 표가 PDF 숫자를 모두 옮겼으면 원본 글자 줄은 중복이다
    if not rows:
        parts = ["\n".join(x for x in (head, pdf_line) if x)]
    else:
        parts = []
        for k, piece in enumerate(_split_rows(rows, max_len)):
            parts.append("\n".join(x for x in (head if k == 0 else title, "\n".join(piece),
                                                pdf_line if k == 0 else "") if x))
    extra = {
        "image_path": vlm.get("image_path", ""),
        "visual_type": vlm.get("visual_type", ""),
        "keywords": vlm.get("keywords") or [],
        "vlm_model": vlm.get("model", ""),
        "vlm_unverified_numbers": vlm.get("unverified_numbers") or [],
    }
    return parts, extra


def _chunk_id(*parts: Any) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:20]


def _norm_hash(text: str) -> str:
    return hashlib.sha1(re.sub(r"\s+", "", text).encode("utf-8")).hexdigest()


def build(runs_root: Path, out_dir: Path, title_filter: str = "", include_en: bool = False,
          target: int = 700, max_len: int = 1000, min_len: int = 150, vlm_dir: Path | None | str = "auto",
          ocr_dir: Path | None = None) -> dict:
    """vlm_dir: VLM 결과 폴더. 'auto'면 out_dir/vlm, None이면 VLM 결과를 쓰지 않는다(평가용 비교)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if vlm_dir == "auto":
        vlm_dir = out_dir / "vlm"
    docs = load_documents(runs_root)
    if title_filter:
        docs = [d for d in docs if title_filter in d.get("title", "")]
    chunks: list[dict] = []
    figures: list[dict] = []
    stats: dict[str, Any] = {"documents": len(docs), "files": [], "dropped_duplicates": 0, "dropped_garbled": 0}
    described = _described_figures(Path(vlm_dir)) if vlm_dir else {}
    for d in docs:
        year_m = YEAR_RE.search(d.get("title", "")) or YEAR_RE.search(d.get("publication_date", ""))
        year = int(year_m.group(1)) if year_m else None
        doc_id = hashlib.sha1(d["source_url"].encode("utf-8")).hexdigest()[:16]
        seen_text: set[str] = set()  # 동일 구절도 다른 발간판의 연도·출처를 보존한다
        base = {
            "document_id": doc_id, "title": d.get("title", ""), "category": d.get("category", ""),
            "department": d.get("department", ""), "publication_date": d.get("publication_date", ""),
            "year": year, "source_url": d["source_url"],
        }
        for f in select_files(d, include_en):
            odir = (ocr_dir or out_dir / "ocr") / ocr_key(f)
            is_ocr = odir.is_dir() and any(odir.glob("p*.md"))
            # "pages": 글자층이 깨진 쪽만 OCR 한 파일. 그 밖의 OCR 캐시는 스캔 문서(파일 전체를 OCR 로 대체).
            by_page = is_ocr and _ocr_mode(odir) == "pages"
            whole = f["edition"] == "전체"  # 본문과 부록의 글자 크기가 다를 수 있는 합본
            if by_page:
                an = HybridDoc(PdfAnalyzer(f["path"], split_appendix=whole), OcrDoc(f["path"], odir))
            else:
                an = OcrDoc(f["path"], odir) if is_ocr else PdfAnalyzer(f["path"], split_appendix=whole)
            ocr_pages: set[int] = an.ocr_pages if by_page else set()
            n_before = len(chunks)
            meta = {**base, "source_file": f["name"], "source_path": str(f["path"]), "lang": f["lang"], "edition": f["edition"]}
            if is_ocr and not by_page:
                meta["ocr"] = True  # 스캔 문서의 OCR 텍스트(VLM/일반 OCR 모두 오독 가능)

            def from_ocr(first: int, last: int) -> dict:
                """쪽 범위에 OCR 한 쪽이 있으면 그 청크를 OCR 글로 표시한다."""
                return {"ocr": True} if any(p in ocr_pages for p in range(first, last + 1)) else {}

            page_path: dict[int, str] = {}
            sections = build_sections(an, page_path, stats)

            def path_at(page: int) -> str:
                for p in range(page, 0, -1):  # 그 페이지에 제목이 없으면 앞 페이지 것을 쓴다
                    if p in page_path:
                        return page_path[p]
                return ""

            for sec in sections:
                section_path = " > ".join(sec.path)
                for i, c in enumerate(chunk_section(sec, target, max_len, min_len)):
                    h = _norm_hash(c["text"])
                    if h in seen_text:
                        stats["dropped_duplicates"] += 1
                        continue
                    seen_text.add(h)
                    header = f"[{d.get('title', '')}{' ' + f['edition'] if f['edition'] else ''} | {section_path}]"
                    chunks.append({
                        "chunk_id": _chunk_id(doc_id, f["name"], section_path, c["page_start"], i, h[:8]),
                        **meta, **from_ocr(c["page_start"], c["page_end"]),
                        "content_type": "text", "section_path": section_path,
                        "page_start": c["page_start"], "page_end": c["page_end"],
                        "text": c["text"], "embed_text": f"{header}\n{c['text']}",
                    })
            for fig in an.figures():
                body = "\n".join(fig.labels)
                if not fig.caption and len(body) < 40:
                    continue
                h = _norm_hash(fig.caption + body)
                if h in seen_text:
                    stats["dropped_duplicates"] += 1
                    continue
                seen_text.add(h)
                fid = _chunk_id(doc_id, f["name"], fig.kind, fig.page, fig.caption, h[:8])
                rec = {**meta, "figure_id": fid, "kind": fig.kind, "page": fig.page, "caption": fig.caption,
                       "pdf_labels": fig.labels, "bbox": fig.bbox}
                figures.append(rec)
                label = "표" if fig.kind == "table" else "도표"
                spath = path_at(fig.page)
                rec["section_path"] = spath
                vlm = _load_vlm(vlm_dir, fid) if vlm_dir else None
                earlier = described.get((doc_id, fig.kind, h))
                if vlm is None and earlier:
                    vlm = _reuse_vlm(Path(vlm_dir), earlier, fid)
                    stats["vlm_reused"] = stats.get("vlm_reused", 0) + bool(vlm)
                readable = readable_figure(fig, vlm)
                if readable is None:
                    stats["dropped_garbled"] += 1
                    continue
                fig, vlm = readable
                extra: dict[str, Any] = {}
                if vlm:
                    parts, extra = _vlm_parts(fig, vlm, max_len, spath)
                    current_image = Path(vlm_dir).parent / "figures" / f"{fid}.png"
                    if current_image.exists():
                        extra["image_path"] = str(current_image.resolve())
                    stats["vlm_applied"] = stats.get("vlm_applied", 0) + 1
                else:
                    parts = [(fig.caption + "\n" + "\n".join(p)).strip() for p in _split_rows(fig.labels, max_len)]
                for j, text in enumerate(parts):
                    chunks.append({
                        "chunk_id": fid if j == 0 else f"{fid}-{j}", **meta, **from_ocr(fig.page, fig.page),
                        "content_type": fig.kind,
                        "section_path": spath, "page_start": fig.page, "page_end": fig.page, "figure_id": fid,
                        **extra, "text": text,
                        "embed_text": f"[{d.get('title', '')} | {spath} | p.{fig.page} {label}]\n{text}",
                    })
            # 마지막 확인: 그래도 깨진 채 남은 청크(예: 깨진 글자가 섞인 VLM 설명)는 색인에 넣지 않는다.
            readable_chunks = [c for c in chunks[n_before:] if not is_garbled(c["text"])]
            stats["dropped_garbled"] += len(chunks) - n_before - len(readable_chunks)
            chunks[n_before:] = readable_chunks
            stats["files"].append({"title": d.get("title", ""), "file": f["name"], "lang": f["lang"], "edition": f["edition"],
                                   "pages": len(an.doc), "body_size": an.body_size, "chunks": len(chunks) - n_before,
                                   "ocr_pages": len(ocr_pages) if by_page else len(an.pages) if is_ocr else 0})
            an.doc.close()
            print(f"  데이터셋: {d.get('title', '')} / {f['name']} -> {len(chunks) - n_before} chunks", flush=True)
    _write_jsonl(out_dir / "chunks.jsonl", chunks)
    _write_jsonl(out_dir / "figures.jsonl", figures)
    lens = [len(c["text"]) for c in chunks if c["content_type"] == "text"]
    stats.update({
        "chunks": len(chunks),
        "text_chunks": len(lens),
        "figure_chunks": len(chunks) - len(lens),
        "text_len_median": statistics.median(lens) if lens else 0,
        "text_len_max": max(lens) if lens else 0,
        "text_short_lt150": sum(1 for x in lens if x < 150),
    })
    (out_dir / "build_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


def _write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(jsonl_line(r))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default="data/runs")
    ap.add_argument("--out", default="dataset")
    ap.add_argument("--title", default="", help="제목에 이 문자열이 포함된 문서만 (시범 실행용)")
    ap.add_argument("--include-en", action="store_true", help="영문본도 포함")
    ap.add_argument("--target", type=int, default=700)
    ap.add_argument("--max-len", type=int, default=1000)
    ap.add_argument("--min-len", type=int, default=150)
    ap.add_argument("--vlm-dir", default="auto", help="VLM 결과 폴더 (기본: <out>/vlm, 'none'이면 사용 안 함)")
    ap.add_argument("--ocr-dir", type=Path, help="페이지별 OCR 캐시 폴더 (기본: <out>/ocr)")
    a = ap.parse_args()
    vlm_dir = None if a.vlm_dir == "none" else (a.vlm_dir if a.vlm_dir == "auto" else Path(a.vlm_dir))
    stats = build(Path(a.runs), Path(a.out), a.title, a.include_en, a.target, a.max_len, a.min_len, vlm_dir,
                  ocr_dir=a.ocr_dir)
    print(json.dumps({k: v for k, v in stats.items() if k != "files"}, ensure_ascii=False, indent=2))
    for f in stats["files"]:
        print(f"  {f['title']} / {f['file']} [{f['lang']} {f['edition']}] p{f['pages']} body={f['body_size']} -> {f['chunks']} chunks")


if __name__ == "__main__":
    main()

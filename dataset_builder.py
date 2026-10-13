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
import collections
import hashlib
import json
import re
import shutil
import statistics
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

import pymupdf

from storage import resolve_job_path
from text_quality import is_garbled

# ---------------------------------------------------------------------------
# 1. 문서 선별
# ---------------------------------------------------------------------------

EN_RE = re.compile(r"영문|english|\beng\b", re.I)
EDITION_RE = [("전체", re.compile(r"전체|합본|full", re.I)),
              ("본문", re.compile(r"본문|main", re.I)),
              ("부록", re.compile(r"부록|appendix|annex", re.I))]
YEAR_RE = re.compile(r"(19[5-9]\d|20[0-4]\d)")
# 뒷부분을 부록으로 보려면, 그 구간에서 부록 글자 크기의 글이 본문 글자 크기의 글보다 이만큼은 많아야 한다.
APPENDIX_DOMINANCE = 2
TABLE_MERGE_GAP = 60   # 한 표의 조각으로 볼 위아래 영역 사이의 최대 간격(pt). 괘선 없는 행 서너 줄.
TABLE_TOUCH_GAP = 6    # 사이에 글이 없을 때는 이만큼 붙어 있어야 한 표다.
APPENDIX_MIN_SHARE = 0.05  # 그리고 문서 전체 글의 이 비율 이상이어야 한다.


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
        for line in jsonl.read_text(encoding="utf-8", errors="ignore").splitlines():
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
    """문서의 첨부 중 데이터셋에 넣을 PDF를 고른다."""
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


# ---------------------------------------------------------------------------
# 2. PDF 레이아웃 분석
# ---------------------------------------------------------------------------

# 제1장, 第3章(국한문 혼용 옛 백서), 04장 >> …(2006 백서), PART 1
CHAPTER_RE = re.compile(r"^(제\s*\d+\s*[장편부]|第\s*\d+\s*[章部篇編]|\d{1,2}\s*장|PART\s*\d+|Chapter\s*\d+)(?=\s|$|[>:.·])", re.I)
SECTION_RE = re.compile(r"^(제\s*\d+\s*절|第\s*\d+\s*節)")
NUMBERED_RE = re.compile(r"^\d{1,2}\.\s*\S")
OCR_CAPTION_RE = re.compile(r"^[\[<〈]?\s*(도표|표|그림|圖表|表)\s*[\d\-–]")
CAPTION_RE = re.compile(r"^[\[<〈]?\s*(도표|표|그림|사진|Table|Figure|Chart)\s*[-–]?\s*[\dA-Za-z]+(?:\s*[-–.]\s*\d+)*\s*[\]>〉]?")
REFERENCE_TAIL_RE = re.compile(r"^\s*(?:과|와|에서|에|을|를|은|는|의|으로|로|및|참조|이|가)(?![가-힣])")


def is_caption(text: str) -> bool:
    """[도표 1-3] 제목 형태만 캡션. 뒤에 조사가 오면 본문 속 참조("[도표 1-5]와 같다.")다."""
    m = CAPTION_RE.match(text)
    return bool(m) and not REFERENCE_TAIL_RE.match(text[m.end():])
FOOTNOTE_MARK_RE = re.compile(r"^(\d{1,3})\)\s*(.*)$")
PAGE_NO_RE = re.compile(r"^\s*\d{1,4}\s*$")
SENT_END_RE = re.compile(r"(?<=[다요음함됨임.!?])\s+")
# 줄바꿈 경계에서 띄어쓰기를 넣을 앞줄 끝 글자(조사·어미)
SPACE_AFTER = set("은는을를의에와과로고며면된될할및등게")
# 다음 줄이 조사로 시작하면 붙인다 (전원회의|에서)
PARTICLE_START = set("에을를은는와과로의")


@dataclass
class Line:
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    font: str
    text: str
    kind: str = "body"  # body|heading|footnote|small|drop


@dataclass
class Figure:
    page: int
    caption: str
    labels: list[str] = field(default_factory=list)
    bbox: list[float] = field(default_factory=list)
    kind: str = "figure"  # figure|table
    untrusted_text: bool = False  # 글자층이 깨진 쪽의 도표: 캡션·라벨을 믿지 않는다


def _page_lines(page, pno: int) -> list[Line]:
    out = []
    for b in page.get_text("dict")["blocks"]:
        if b.get("type") != 0:
            continue
        for l in b["lines"]:
            spans = [s for s in l["spans"] if s["text"].strip()]
            if not spans:
                continue
            text = "".join(s["text"] for s in l["spans"]).strip()
            main = max(spans, key=lambda s: len(s["text"].strip()))
            x0, y0, x1, y1 = l["bbox"]
            out.append(Line(pno, x0, y0, x1, y1, round(main["size"], 1), main["font"], text))
    return out


def _find_table_boxes(page) -> list[tuple[float, float, float, float]]:
    """괘선으로 그려진 표 영역. 셀 내용은 병합 셀 처리 오류가 있어 쓰지 않고 영역만 쓴다."""
    if len(page.get_drawings()) < 6:
        return []
    try:
        tabs = page.find_tables(strategy="lines").tables
    except Exception:
        return []
    return [tuple(t.bbox) for t in tabs if t.row_count >= 2 and t.col_count >= 2]


def _continues(upper: tuple, lower: tuple, lines: list[Line]) -> bool:
    """위아래 두 표 영역이 한 표의 조각인가. 가로로 겹치고, 사이가 붙어 있거나 표 글자 크기의 행만 있을 때다."""
    overlap = min(upper[2], lower[2]) - max(upper[0], lower[0])
    gap = lower[1] - upper[3]
    if overlap < min(upper[2] - upper[0], lower[2] - lower[0]) * 0.5 or gap > TABLE_MERGE_GAP:
        return False
    x0, x1 = min(upper[0], lower[0]), max(upper[2], lower[2])

    def inside(l: Line, y0: float, y1: float) -> bool:
        return x0 <= (l.x0 + l.x1) / 2 <= x1 and y0 <= (l.y0 + l.y1) / 2 <= y1

    cells = [l.size for l in lines if inside(l, upper[1], upper[3]) or inside(l, lower[1], lower[3])]
    between = [l for l in lines if inside(l, upper[3], lower[1])]
    if not between:
        return gap <= TABLE_TOUCH_GAP
    return bool(cells) and all(l.size <= max(cells) + 0.3 and not is_caption(l.text) for l in between)


def merge_table_boxes(boxes: list[tuple], lines: list[Line]) -> list[tuple]:
    """괘선이 끊긴 행(병합 셀, '동결' 같은 가로줄 없는 행) 때문에 여러 조각으로 잡힌 표를 하나로 합친다.
    조각은 연도 같은 첫 열을 놓치는 일이 많아, 합친 영역으로 행을 다시 읽어야 열이 온전하다."""
    merged = sorted(boxes, key=lambda b: (b[1], b[0]))
    joined = True
    while joined:
        joined = False
        for i, a in enumerate(merged):
            for j in range(i + 1, len(merged)):
                b = merged[j]
                upper, lower = (a, b) if a[1] <= b[1] else (b, a)
                if _continues(upper, lower, lines):
                    merged[i] = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
                    del merged[j]
                    joined = True
                    break
            if joined:
                break
    return merged


def _join_lines(prev: str, nxt: str) -> str:
    """PDF 줄바꿈을 이어 붙인다. 한국어는 단어 중간에서도 줄이 바뀌므로 앞줄 끝 글자로 띄어쓰기를 판단한다."""
    if not prev:
        return nxt
    a, b = prev[-1], nxt[:1]
    hangul_b = "가" <= b <= "힣"
    if prev.endswith("-") and a.isascii() and b.isascii() and b.isalpha():
        return prev[:-1] + nxt  # 영문 하이픈 줄바꿈
    if a.isdigit() and hangul_b:
        return prev + nxt  # 2022|년
    if hangul_b and b in PARTICLE_START and "가" <= a <= "힣":
        return prev + nxt
    if a in SPACE_AFTER or not ("가" <= a <= "힣") or not hangul_b:
        return prev + " " + nxt
    return prev + nxt


def _norm_repeat(text: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", "", text))


@dataclass(frozen=True)
class Part:
    """본문 글자 크기가 같은 쪽 구간. 보통 파일 전체가 한 구간이고, 부록을 다른 크기로 짠 합본은 둘이다."""
    first: int
    last: int
    body_size: float
    body_font: str
    repeating: frozenset[str]


def appendix_start(per_page: list[collections.Counter], min_pages: int = 10) -> int | None:
    """뒷부분(부록)의 본문 글자 크기가 앞부분과 다르면 그 시작 쪽(1부터)을 돌려준다.
    per_page[i]는 i+1쪽의 글자 크기별 글자 수. 두 구간이 각자의 글자 크기로 가장 잘 설명되는 경계를 고른다."""
    before: collections.Counter = collections.Counter()
    after: collections.Counter = collections.Counter()
    for sizes in per_page:
        after.update(sizes)
    if not after:
        return None
    total = sum(after.values())
    best: tuple[int, int] | None = None
    for i, sizes in enumerate(per_page[:-1], start=1):  # 경계: i쪽까지 앞, i+1쪽부터 뒤
        before.update(sizes)
        after.subtract(sizes)
        if i < min_pages or len(per_page) - i < min_pages:
            continue
        (front, front_chars), (back, back_chars) = before.most_common(1)[0], after.most_common(1)[0]
        # 글이 거의 없는 뒷부분(빈 쪽, 사진, 판권)은 부록으로 보지 않는다.
        if abs(front - back) <= 0.3 or back_chars < total * APPENDIX_MIN_SHARE or back_chars < after[front] * APPENDIX_DOMINANCE:
            continue
        if best is None or front_chars + back_chars > best[0]:
            best = (front_chars + back_chars, i + 1)
    return best[1] if best else None


class PdfAnalyzer:
    def __init__(self, path: Path, split_appendix: bool = False):
        """split_appendix: 본문과 부록을 한 파일에 담은 합본('전체')에서 부록을 제 글자 크기 기준으로 분석한다."""
        self.path = path
        self.split_appendix = split_appendix
        self.doc = pymupdf.open(path)
        self.lines: list[Line] = []
        self.table_boxes: dict[int, list[tuple[float, float, float, float]]] = {}
        for pno, page in enumerate(self.doc, start=1):
            lines = _page_lines(page, pno)
            self.lines.extend(lines)
            self.table_boxes[pno] = merge_table_boxes(_find_table_boxes(page), lines)
        self._stats()
        self._classify()

    def _stats(self) -> None:
        n_pages = max(1, len(self.doc))
        start = None
        if self.split_appendix:
            sizes = [collections.Counter() for _ in range(n_pages)]
            for l in self.lines:
                sizes[l.page - 1][l.size] += len(l.text)
            start = appendix_start(sizes)
        bounds = [(1, start - 1), (start, n_pages)] if start else [(1, n_pages)]
        self.parts = [self._part(first, last) for first, last in bounds]
        self.body_size = self.parts[0].body_size

    def _part(self, first: int, last: int) -> Part:
        lines = [l for l in self.lines if first <= l.page <= last]
        by_size: collections.Counter = collections.Counter()
        for l in lines:
            by_size[l.size] += len(l.text)
        body_size = by_size.most_common(1)[0][0] if by_size else 10.0
        body_fonts = collections.Counter()
        for l in lines:
            if abs(l.size - body_size) <= 0.3:
                body_fonts[l.font] += len(l.text)
        # 머리말/꼬리말: 페이지 위아래 띠에서 여러 페이지에 반복되는 줄
        band = collections.Counter()
        for l in lines:
            h = self.doc[l.page - 1].rect.height
            if l.y1 < h * 0.08 or l.y0 > h * 0.92:
                band[_norm_repeat(l.text)] += 1
        # 장마다 바뀌는 머리말(제1장 안보환경 025)도 잡도록 기준을 낮게 둔다.
        repeating = frozenset(k for k, v in band.items() if v >= max(3, (last - first + 1) * 0.02))
        return Part(first, last, body_size, body_fonts.most_common(1)[0][0] if body_fonts else "", repeating)

    def part_of(self, page: int) -> Part:
        return next((p for p in self.parts if p.first <= page <= p.last), self.parts[0])

    def _classify(self) -> None:
        per_page: dict[int, list[Line]] = collections.defaultdict(list)
        for l in self.lines:
            per_page[l.page].append(l)
        for pno, lines in per_page.items():
            part = self.part_of(pno)
            body = part.body_size
            page = self.doc[pno - 1]
            h = page.rect.height
            body_lines = [l for l in lines if abs(l.size - body) <= 0.3 and len(l.text) > 8]
            col_x0 = min((l.x0 for l in body_lines), default=0)
            col_x1 = max((l.x1 for l in body_lines), default=page.rect.width)
            boxes = self.table_boxes.get(pno, [])
            for l in lines:
                in_band = l.y1 < h * 0.08 or l.y0 > h * 0.92
                cx, cy = (l.x0 + l.x1) / 2, (l.y0 + l.y1) / 2
                if in_band and (_norm_repeat(l.text) in part.repeating or PAGE_NO_RE.match(l.text)):
                    l.kind = "drop"
                elif any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in boxes) and not is_caption(l.text):
                    l.kind = "table"
                elif len(l.text) <= 2 and (l.x0 > col_x1 + 5 or l.x1 < col_x0 - 5):
                    l.kind = "drop"  # 본문 영역 밖 세로 탭(제/1/장)
                elif l.size >= body + 1.4 and len(l.text) <= 60:
                    l.kind = "heading"
                elif is_caption(l.text):
                    l.kind = "caption"
                elif l.size < body * 0.88:
                    l.kind = "small"
                elif (l.font != part.body_font and abs(l.size - body) <= 1.0 and len(l.text) <= 40
                      and not l.text.endswith(("다.", "다", ".", ","))):
                    l.kind = "minor"  # 본문 크기의 고딕 소제목
                else:
                    l.kind = "body"
            self._classify_small(lines)

    @staticmethod
    def _classify_small(lines: list[Line]) -> None:
        """작은 글씨 줄 중 각주(28) ...)와 그 이어지는 줄을 footnote로 표시한다."""
        smalls = sorted([l for l in lines if l.kind == "small"], key=lambda l: (round(l.x0), l.y0))
        current_x = None
        last_y = -1.0
        for l in smalls:
            if FOOTNOTE_MARK_RE.match(l.text):
                l.kind = "footnote"
                current_x, last_y = l.x0, l.y1
            elif current_x is not None and abs(l.x0 - current_x) < 3 and 0 <= l.y0 - last_y < l.size * 1.6:
                l.kind = "footnote"
                last_y = l.y1
            else:
                current_x = None

    # -- 결과 구성 ------------------------------------------------------------

    def figures(self) -> list[Figure]:
        """캡션별로 같은 페이지의 작은 글씨 라벨을 모은다. 라벨은 행(y) 단위로 ' | '로 묶는다."""
        out: list[Figure] = []
        per_page: dict[int, list[Line]] = collections.defaultdict(list)
        for l in self.lines:
            per_page[l.page].append(l)
        for pno, lines in sorted(per_page.items()):
            caps = sorted([l for l in lines if l.kind == "caption"], key=lambda l: l.y0)
            # 표: 영역 안의 줄을 행 단위로 묶고, 영역 바로 위(60pt 이내)의 캡션을 붙인다
            for box in self.table_boxes.get(pno, []):
                cells = [l for l in lines if l.kind == "table"
                         and box[0] <= (l.x0 + l.x1) / 2 <= box[2] and box[1] <= (l.y0 + l.y1) / 2 <= box[3]]
                if not cells:
                    continue
                above = [c for c in caps if c.y1 <= box[1] + 3 and box[1] - c.y1 < 60]
                cap = above[-1] if above else None
                if cap is not None:
                    caps.remove(cap)
                out.append(Figure(pno, cap.text if cap else "", _rows(cells),
                                  [round(v, 1) for v in box], kind="table"))
            labels = [l for l in lines if l.kind == "small"]
            if not caps:
                if sum(len(l.text) for l in labels) >= 40:
                    caps = []
                    out.append(Figure(pno, "", _rows(labels), _bbox(labels)))
                continue
            groups: dict[int, list[Line]] = {i: [] for i in range(len(caps))}
            for lab in labels:
                above = [i for i, c in enumerate(caps) if c.y0 <= lab.y0]
                idx = above[-1] if above else 0
                groups[idx].append(lab)
            for i, c in enumerate(caps):
                out.append(Figure(pno, c.text, _rows(groups[i]), _bbox([c] + groups[i])))
        return out

    def blocks(self, skip_pages: frozenset[int] | set[int] = frozenset()) -> list[dict]:
        """읽기 순서의 블록 목록: heading/minor/para/footnote. para는 줄을 이어 붙인 문단이다.
        skip_pages 의 쪽은 처음부터 없는 것으로 본다(그 쪽의 글이 앞 쪽 문단에 이어 붙지 않는다)."""
        out: list[dict] = []
        per_page: dict[int, list[Line]] = collections.defaultdict(list)
        for l in self.lines:
            if l.page not in skip_pages and l.kind in {"heading", "minor", "body", "footnote"}:
                per_page[l.page].append(l)
        for pno in sorted(per_page):
            lines = per_page[pno]
            main = sorted([l for l in lines if l.kind != "footnote"], key=lambda l: (round(l.y0), l.x0))
            body_lines = [l for l in main if l.kind == "body"]
            right = statistics.median(sorted(l.x1 for l in body_lines)[-max(1, len(body_lines) // 3):]) if body_lines else 0
            gaps = [b.y0 - a.y0 for a, b in zip(body_lines, body_lines[1:]) if 0 < b.y0 - a.y0 < 40]
            step = statistics.median(gaps) if gaps else self.part_of(pno).body_size * 1.8
            para: dict | None = None
            prev: Line | None = None
            for l in main:
                if l.kind in {"heading", "minor"}:
                    para = None
                    if out and out[-1]["type"] == l.kind and out[-1]["page"] == pno and out[-1]["size"] == l.size \
                            and prev is not None and prev.kind == l.kind and l.y0 - prev.y1 < l.size * 1.2:
                        out[-1]["text"] += " " + l.text  # 여러 줄 제목
                    else:
                        out.append({"type": l.kind, "page": pno, "size": l.size, "text": l.text})
                else:
                    new_para = (
                        para is None
                        or prev is None
                        or prev.kind != "body"
                        or l.y0 - prev.y0 > step * 1.5
                        or (right and prev.x1 < right - 15)  # 앞줄이 짧게 끝나면 문단 끝
                    )
                    if new_para:
                        para = {"type": "para", "page": pno, "page_end": pno, "text": l.text}
                        out.append(para)
                    else:
                        para["text"] = _join_lines(para["text"], l.text)
                prev = l
            # 각주는 페이지 끝에 붙인다
            notes = sorted([l for l in lines if l.kind == "footnote"], key=lambda l: (round(l.x0), l.y0))
            cur = None
            for l in notes:
                if FOOTNOTE_MARK_RE.match(l.text) or cur is None:
                    cur = {"type": "footnote", "page": pno, "text": l.text}
                    out.append(cur)
                else:
                    cur["text"] = _join_lines(cur["text"], l.text)
        # 페이지를 넘어 이어지는 문단 합치기: 앞 페이지 마지막 문단이 문장 중간에서 끝나면
        merged: list[dict] = []
        for b in out:
            last_para = next((m for m in reversed(merged) if m["type"] == "para"), None)
            if (b["type"] == "para" and last_para is not None and merged and merged[-1] is last_para
                    and b["page"] == last_para["page_end"] + 1 and not re.search(r"[.!?다]$", last_para["text"])):
                last_para["text"] = _join_lines(last_para["text"], b["text"])
                last_para["page_end"] = b["page"]
                continue
            merged.append(b)
        return merged

    def heading_level(self, block: dict) -> int:
        text, size = block["text"], block["size"]
        if block["type"] == "minor":
            return 4
        if CHAPTER_RE.match(text):
            return 1
        if SECTION_RE.match(text):
            return 2
        if NUMBERED_RE.match(text):
            return 3
        if size >= self.part_of(block["page"]).body_size * 1.6:
            return 2
        return 4


BOX_CHARS = set("─│┌┐└┘├┤┬┴┼━┃═║╔╗╚╝╠╣╦╩╬▶◀▲▼→←↑↓")


def clean_ocr_text(text: str) -> str:
    """VLM OCR의 퇴화 출력 정리.
    - 목차 점선(· · · ·)이 수천 번 반복 → '…'
    - 같은 낱말 반복 루프(JAPAN JAPAN JAPAN …) → 한 번
    - 그림을 옮긴 상자 그리기 문자 줄, 코드 펜스(```) 제거"""
    text = re.sub(r"(?:\s*[·.…‥ㆍ]){4,}", " … ", text)
    text = re.sub(r"(?<!\S)(\S+)(?:\s+\1(?!\S)){3,}", r"\1", text)
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("```"):
            continue
        if s and sum(ch in BOX_CHARS for ch in s) >= max(3, len(s) * 0.3):
            continue
        lines.append(ln)
    return "\n".join(lines)


class OcrDoc:
    """스캔 PDF의 OCR Markdown(ocr_scanned.py 결과)을 PdfAnalyzer와 같은 인터페이스(blocks/heading_level/figures)로 제공한다."""

    def __init__(self, path: Path, ocr_dir: Path):
        self.path = path
        self.doc = pymupdf.open(path)
        self.body_size = 0.0
        self.pages = {int(p.stem[1:]): clean_ocr_text(p.read_text(encoding="utf-8")) for p in sorted(ocr_dir.glob("p*.md"))}
        self._tables: list[Figure] = []
        self._blocks = self._parse()

    def _parse(self) -> list[dict]:
        out: list[dict] = []
        for pno in sorted(self.pages):
            lines = self.pages[pno].splitlines()
            para: dict | None = None
            caption = ""
            i = 0
            while i < len(lines):
                s = lines[i].strip()
                if not s:
                    para = None
                    i += 1
                    continue
                if s.startswith("|"):
                    rows = []
                    while i < len(lines) and lines[i].strip().startswith("|"):
                        rows.append(lines[i].strip())
                        i += 1
                    self._tables.append(Figure(pno, caption, clean_table_rows("\n".join(rows)), [], kind="table"))
                    caption, para = "", None
                    continue
                m = re.match(r"^(#{1,4})\s+(.*)$", s)
                text = (m.group(2) if m else s).strip()
                if m:
                    text = re.sub(r"^0?(\d{1,2})\s*장\s*>+\s*", r"제\1장 ", text)  # '01 장 >> 제목' → '제1장 제목'
                    if len(text) > 60 or len(re.findall(r"제\s*\d+\s*[장절]", text)) >= 2:
                        m = None  # 목차 줄(제6장 … 170 제1절 … 171)은 제목이 아니다
                nxt = next((x.strip() for x in lines[i + 1:] if x.strip()), "")
                if OCR_CAPTION_RE.match(text) and (nxt.startswith("|") or m):
                    caption = text  # 표 제목은 다음 표의 캡션으로 쓴다
                elif m:
                    out.append({"type": "heading", "page": pno, "size": 0.0, "hint": len(m.group(1)), "text": text})
                    para = None
                elif re.match(r"^\[(그림|사진)[:：]", s):
                    para = None  # 그림 자리 표시는 본문에서 뺀다
                elif para is None:
                    para = {"type": "para", "page": pno, "page_end": pno, "text": s}
                    out.append(para)
                else:
                    para["text"] = _join_lines(para["text"], s)
                i += 1
        # 여러 페이지에 반복되는 제목은 머리말이다(예: '04장 >> 미래지향적 방위역량 강화'). 첫 번째만 남긴다.
        def key(t: str) -> str:
            return re.sub(r"\s+", "", t)  # '>> 안보환경'과 '>>안보환경'을 같은 머리말로 본다

        counts = collections.Counter(key(b["text"]) for b in out if b["type"] == "heading")
        seen: set[str] = set()
        cleaned = []
        for b in out:
            if b["type"] == "heading" and counts[key(b["text"])] >= 3:
                if key(b["text"]) in seen:
                    continue
                seen.add(key(b["text"]))
            cleaned.append(b)
        # 페이지를 넘어 이어지는 문단 합치기
        merged: list[dict] = []
        for b in cleaned:
            last = merged[-1] if merged else None
            if (b["type"] == "para" and last is not None and last["type"] == "para"
                    and b["page"] == last["page_end"] + 1 and not re.search(r"[.!?다]$", last["text"])):
                last["text"] = _join_lines(last["text"], b["text"])
                last["page_end"] = b["page"]
                continue
            merged.append(b)
        return merged

    def blocks(self) -> list[dict]:
        return [dict(b) for b in self._blocks]

    def heading_level(self, block: dict) -> int:
        text = block["text"]
        if CHAPTER_RE.match(text):
            return 1
        if SECTION_RE.match(text):
            return 2
        if NUMBERED_RE.match(text):
            return 3
        return {1: 2, 2: 3}.get(block.get("hint", 3), 4)

    def figures(self) -> list[Figure]:
        return [t for t in self._tables if t.labels]


class HybridDoc:
    """일부 쪽만 글자층이 깨진 PDF. 깨진 쪽은 OCR Markdown 을, 나머지 쪽은 PDF 글자를 쓴다.
    PdfAnalyzer 와 같은 인터페이스(blocks/heading_level/figures)를 제공한다."""

    def __init__(self, pdf: PdfAnalyzer, ocr: OcrDoc):
        self.pdf, self.ocr = pdf, ocr
        self.ocr_pages: set[int] = set(ocr.pages)
        self.doc, self.body_size = pdf.doc, pdf.body_size
        spare = getattr(ocr, "doc", None)
        if spare is not None and spare is not pdf.doc:
            spare.close()   # 같은 파일을 두 번 열어 둘 필요가 없다

    def blocks(self) -> list[dict]:
        own = self.pdf.blocks(skip_pages=self.ocr_pages)
        read = [{**b, "_ocr": True} for b in self.ocr.blocks()]
        return sorted(own + read, key=lambda b: b["page"])   # 안정 정렬: 쪽 안의 순서는 그대로

    def heading_level(self, block: dict) -> int:
        return (self.ocr if block.get("_ocr") else self.pdf).heading_level(block)

    def figures(self) -> list[Figure]:
        # OCR 한 쪽의 표는 OCR 것을 쓴다(PDF 쪽 표는 글자가 깨져 있다). 그림은 이미지를 보고 쓴 설명을 살리려고
        # 남기되, 그 쪽의 PDF 글자(캡션·라벨)는 믿지 않는다고 표시한다.
        kept = [replace(f, untrusted_text=True) if f.page in self.ocr_pages else f
                for f in self.pdf.figures() if f.page not in self.ocr_pages or f.kind != "table"]
        return sorted(kept + self.ocr.figures(), key=lambda f: f.page)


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


def ocr_key(f: dict) -> str:
    """ocr_scanned.py와 같은 OCR 결과 폴더 이름(파일 sha256 앞 16자)."""
    return (f.get("sha256") or "")[:16] or re.sub(r"\W", "_", f["name"])[:40]


def _rows(lines: list[Line]) -> list[str]:
    rows: list[list[Line]] = []
    for l in sorted(lines, key=lambda l: (l.y0, l.x0)):
        if rows and abs(rows[-1][0].y0 - l.y0) < l.size * 0.6:
            rows[-1].append(l)
        else:
            rows.append([l])
    return [" | ".join(x.text for x in sorted(r, key=lambda x: x.x0)) for r in rows]


def _bbox(lines: list[Line]) -> list[float]:
    if not lines:
        return []
    return [round(min(l.x0 for l in lines), 1), round(min(l.y0 for l in lines), 1),
            round(max(l.x1 for l in lines), 1), round(max(l.y1 for l in lines), 1)]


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


def _ocr_mode(ocr_dir: Path) -> str:
    """OCR 캐시의 meta.json 에 적힌 방식. 없거나 읽을 수 없으면 기존 방식("file")."""
    try:
        return json.loads((ocr_dir / "meta.json").read_text(encoding="utf-8")).get("mode") or "file"
    except (OSError, ValueError, AttributeError):
        return "file"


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


SEPARATOR_ROW_RE = re.compile(r"^\|?\s*:?-{3,}")


def clean_table_rows(markdown: str) -> list[str]:
    """VLM Markdown 표 정리.
    - 정렬용 공백 패딩 제거('| 74,524      |' → '| 74,524 |')
    - 빈 행·반복 행 제거: VLM이 빈 행을 수백 번 반복하는 경우가 있다(조직도를 표로 옮길 때)
    - 구분선('|---|')은 첫 번째만 남긴다"""
    out: list[str] = []
    seen_sep = False
    for r in markdown.splitlines():
        r = re.sub(r"-{3,}", "---", re.sub(r"\s*\|\s*", " | ", r.strip())).strip()
        if not r:
            continue
        if SEPARATOR_ROW_RE.match(r):
            if seen_sep:
                continue
            seen_sep = True
        elif not re.sub(r"[|\s]", "", r):
            continue  # 모든 칸이 빈 행
        if out and out[-1] == r:
            continue
        out.append(r)
    return out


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
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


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

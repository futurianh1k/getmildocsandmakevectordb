"""PDF 레이아웃 분석(PyMuPDF): 글자 크기·폰트로 장·절·항 제목, 본문, 각주, 도표 캡션·라벨을 구분하고 부록이 시작하는 쪽을 찾는다."""
from __future__ import annotations

import collections
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

# 뒷부분을 부록으로 보려면, 그 구간에서 부록 글자 크기의 글이 본문 글자 크기의 글보다 이만큼은 많아야 한다.
APPENDIX_DOMINANCE = 2
TABLE_MERGE_GAP = 60   # 한 표의 조각으로 볼 위아래 영역 사이의 최대 간격(pt). 괘선 없는 행 서너 줄.
TABLE_TOUCH_GAP = 6    # 사이에 글이 없을 때는 이만큼 붙어 있어야 한 표다.
APPENDIX_MIN_SHARE = 0.05  # 그리고 문서 전체 글의 이 비율 이상이어야 한다.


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

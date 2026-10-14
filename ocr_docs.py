"""스캔 PDF 의 OCR 결과(ocr_scanned.py)를 PdfAnalyzer 와 같은 인터페이스로 읽는다. 일부 쪽만 깨진 PDF 는 HybridDoc 이 섞는다."""
from __future__ import annotations

import collections
import json
import re
from dataclasses import replace
from pathlib import Path

import pymupdf

from pdf_layout import CHAPTER_RE, NUMBERED_RE, OCR_CAPTION_RE, SECTION_RE, Figure, PdfAnalyzer, _join_lines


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


def ocr_key(f: dict) -> str:
    """ocr_scanned.py와 같은 OCR 결과 폴더 이름(파일 sha256 앞 16자)."""
    return (f.get("sha256") or "")[:16] or re.sub(r"\W", "_", f["name"])[:40]


def _ocr_mode(ocr_dir: Path) -> str:
    """OCR 캐시의 meta.json 에 적힌 방식. 없거나 읽을 수 없으면 기존 방식("file")."""
    try:
        return json.loads((ocr_dir / "meta.json").read_text(encoding="utf-8")).get("mode") or "file"
    except (OSError, ValueError, AttributeError):
        return "file"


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

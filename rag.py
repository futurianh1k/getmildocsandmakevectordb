from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET

from pypdf import PdfReader

from storage import jsonl_line

try:
    from docx import Document as DocxDocument
except Exception:  # pragma: no cover
    DocxDocument = None


WS = re.compile(r"[ \t]+")
MULTI_NL = re.compile(r"\n{3,}")


def normalize_text(text: str) -> str:
    # 일부 PDF는 짝이 없는 surrogate 문자를 내보내 UTF-8 저장 시 오류가 나므로 제거한다.
    text = text.encode("utf-8", errors="ignore").decode("utf-8")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [WS.sub(" ", x).strip() for x in text.split("\n")]
    return MULTI_NL.sub("\n\n", "\n".join(lines)).strip()


def extract_pdf(path: Path) -> list[dict]:
    out = []
    reader = PdfReader(str(path))
    for i, page in enumerate(reader.pages, start=1):
        try:
            txt = normalize_text(page.extract_text() or "")
        except Exception:
            txt = ""
        out.append({"page": i, "text": txt})
    return out


def extract_docx(path: Path) -> list[dict]:
    if DocxDocument is None:
        return []
    doc = DocxDocument(str(path))
    text = normalize_text("\n".join(p.text for p in doc.paragraphs))
    return [{"page": 1, "text": text}] if text else []


def extract_hwpx(path: Path) -> list[dict]:
    texts: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            section_names = sorted(n for n in zf.namelist() if re.match(r"Contents/section\d+\.xml$", n, re.I))
            for name in section_names:
                root = ET.fromstring(zf.read(name))
                vals = []
                for elem in root.iter():
                    if elem.text and elem.tag.lower().endswith("}t"):
                        vals.append(elem.text)
                if vals:
                    texts.append(normalize_text("\n".join(vals)))
    except Exception:
        return []
    return [{"page": i + 1, "text": t} for i, t in enumerate(texts) if t]


def extract_hwp(path: Path) -> list[dict]:
    from office_convert import _tool, hwp5_text
    exe = _tool("hwp5txt")   # pyhwp 는 가상환경(.venv/bin)에 깔린다
    if exe:
        try:
            p = subprocess.run([exe, str(path)], capture_output=True, text=True, timeout=60)
            if p.returncode == 0 and p.stdout.strip():
                return [{"page": 1, "text": normalize_text(p.stdout)}]
        except Exception:  # 시간 초과·실행 실패 모두 아래 대비책으로
            pass
    # pyhwp 가 없거나 XML 로 옮기다 실패하는 HWP(예: 예비군 실무편람)는 본문 레코드에서 글자를 직접 읽는다.
    return [{**page, "text": normalize_text(page["text"])} for page in hwp5_text(path)]


def convert_office_to_pdf(path: Path, out_dir: Path) -> Path | None:
    """LibreOffice가 있으면 HWP/HWPX/DOC(X)/PPT(X)/XLS(X)를 PDF로 변환한다."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        # LibreOffice 가 없으면 HWP·HWPX 는 Chromium 인쇄로 바꾼다(office_convert.py). 그 밖의 형식은 바꾸지 않는다.
        from office_convert import to_pdf
        return to_pdf(path, out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        p = subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(out_dir), str(path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        expected = out_dir / (path.stem + ".pdf")
        if p.returncode == 0 and expected.exists() and expected.stat().st_size > 100:
            return expected
    except Exception:
        pass
    return None


def extract_any(path: Path) -> list[dict]:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return extract_pdf(path)
    if ext == ".docx":
        return extract_docx(path)
    if ext == ".hwpx":
        return extract_hwpx(path)
    if ext == ".hwp":
        return extract_hwp(path)
    if ext in {".txt", ".md", ".csv", ".json", ".jsonl"}:
        try:
            return [{"page": 1, "text": normalize_text(path.read_text(encoding="utf-8", errors="ignore"))}]
        except Exception:
            return []
    return []


def guess_toc(text: str, limit: int = 80) -> str:
    """원문 앞부분에서 장/절/숫자형 제목 후보를 보수적으로 추출한다."""
    if not text:
        return ""
    patterns = [
        re.compile(r"^\s*(?:제\s*\d+\s*[장편절]|[IVX]+\.|\d+(?:\.\d+){0,3}[.)]?|[가-힣]\.)\s+.{2,100}$", re.I),
        re.compile(r"^\s*(?:목\s*차|contents?)\s*$", re.I),
    ]
    lines = []
    seen = set()
    for line in text.splitlines()[:1200]:
        s = WS.sub(" ", line).strip()
        if not s or len(s) > 120:
            continue
        if any(p.search(s) for p in patterns):
            key = s.lower()
            if key not in seen:
                seen.add(key)
                lines.append(s)
        if len(lines) >= limit:
            break
    return "\n".join(lines)


def chunk_text(text: str, chunk_size: int, overlap: int) -> list[str]:
    text = normalize_text(text)
    if not text:
        return []
    chunk_size = max(200, chunk_size)
    overlap = max(0, min(overlap, chunk_size // 2))
    chunks = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + chunk_size)
        if end < n:
            cut = max(text.rfind("\n\n", start, end), text.rfind(". ", start, end), text.rfind("다. ", start, end))
            if cut > start + chunk_size // 2:
                end = cut + (2 if text[cut:cut+2] == "\n\n" else 1)
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(start + 1, end - overlap)
    return chunks


def build_chunks(
    document_id: str,
    title: str,
    department: str,
    publication_date: str,
    category: str,
    toc: str,
    source_url: str,
    source_file: Path,
    pages: list[dict],
    chunk_size: int,
    overlap: int,
) -> list[dict]:
    rows = []
    idx = 0
    for page in pages:
        page_no = int(page.get("page") or 1)
        for piece in chunk_text(page.get("text") or "", chunk_size, overlap):
            idx += 1
            chunk_id = hashlib.sha1(f"{document_id}|{source_file.name}|{page_no}|{idx}|{piece[:80]}".encode("utf-8")).hexdigest()
            rows.append({
                "chunk_id": chunk_id,
                "document_id": document_id,
                "chunk_index": idx,
                "title": title,
                "department": department,
                "publication_date": publication_date,
                "category": category,
                "toc": toc,
                "source_url": source_url,
                "source_file": source_file.name,
                "page_start": page_no,
                "page_end": page_no,
                "text": piece,
            })
    return rows


def write_jsonl(path: Path, rows: Iterable[dict], append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8") as f:
        for row in rows:
            f.write(jsonl_line(row))

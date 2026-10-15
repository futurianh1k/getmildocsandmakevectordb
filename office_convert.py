"""HWP·HWPX 첨부를 데이터셋이 읽을 수 있는 PDF 로 바꾼다. 변환 결과는 PDF 하나뿐이다.

- HWP(5.x): pyhwp(hwp5html)로 HTML 을 만들고 Chromium(Playwright)으로 인쇄한다. 표·제목이 PDF 에 남는다.
  LibreOffice 는 이 서버에 없고, 있어도 HWP 5.x 를 제대로 열지 못한다.
- 위로 못 바꾼 HWP 와 HWPX(pyhwp 가 읽지 못한다): 본문 글을 뽑아 HTML 문단으로 옮겨 인쇄한다. 구역마다 쪽을 나누고,
  '제N장'·'제N절' 줄은 큰 글자로 써서 데이터셋 생성이 장·절로 읽게 한다. 표 모양은 남지 않는다.
- Chromium 은 격리된 가상 HTTP 출처에서 HTML과 같은 작업 폴더의 자산만 받는다. 스크립트·프레임·외부 요청은 막는다.

  python office_convert.py backfill data/runs-mnd74     # 이미 받은 첨부를 바꾸고 documents.jsonl 에 경로를 적는다
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import mimetypes
import shutil
import struct
import subprocess
import sys
import zlib
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote, urlsplit

from pdf_layout import CHAPTER_RE, SECTION_RE
from storage import jsonl_line, jsonl_rows, resolve_job_path, to_job_relative

HWP_EXTS = {".hwp"}
TEXT_EXTS = {".hwp", ".hwpx"}
PDF_DIR = "converted_pdf"
PDF_MARGIN = {"top": "15mm", "bottom": "15mm", "left": "15mm", "right": "15mm"}
HEADING_MAX_CHARS = 60      # pdf_layout 이 제목으로 보는 줄 길이 상한과 같다
TEXT_CSS = ("body{font-family:'Noto Sans CJK KR',sans-serif;font-size:10.5pt;line-height:1.6}"
            "p{margin:0 0 .45em;white-space:pre-wrap}h2{font-size:16pt;margin:.8em 0 .4em}h3{font-size:13.5pt;margin:.6em 0 .3em}"
            "section+section{break-before:page}")


def _tool(name: str) -> str | None:
    """가상환경의 도구(pyhwp 는 .venv/bin 에 깔린다)를 먼저, 없으면 PATH 에서 찾는다."""
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


def _run(command: list[str], timeout: int) -> bool:
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _looks_like_html(path: Path) -> bool:
    try:
        head = path.read_bytes()[:1024].lstrip().lower()
    except OSError:
        return False
    return head.startswith((b"<html", b"<!doctype html", b"<?xml")) and b"<html" in head


def html_to_pdf(html: Path, pdf: Path, timeout_ms: int = 120_000) -> bool:
    """파일 URL을 열지 않고 가상 HTTP 응답으로 인쇄한다. 작업 폴더 밖 파일과 능동 콘텐츠는 읽지 않는다."""
    from playwright.sync_api import sync_playwright
    source = html.resolve()
    root = source.parent
    origin = "https://document.invalid"
    entry = origin + "/" + quote(source.name)
    allowed_types = {"image", "stylesheet", "font"}
    allowed_suffixes = {".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico", ".avif", ".woff", ".woff2", ".ttf", ".otf", ".eot"}
    csp = ("default-src 'none'; script-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; "
           "form-action 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self' data:")
    pdf.parent.mkdir(parents=True, exist_ok=True)
    temporary = pdf.with_name(f".{pdf.stem}-{uuid.uuid4().hex}.pdf")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(offline=True, java_script_enabled=False, service_workers="block")
                page = context.new_page()
                served_entry = False

                def respond(route):
                    nonlocal served_entry
                    request, parts = route.request, urlsplit(route.request.url)
                    if parts.scheme != "https" or parts.netloc != "document.invalid":
                        route.abort()
                        return
                    target = (root / unquote(parts.path).lstrip("/")).resolve()
                    document = request.url == entry and request.is_navigation_request() and not served_entry
                    asset = request.resource_type in allowed_types and target.suffix.lower() in allowed_suffixes
                    if not target.is_relative_to(root) or not target.is_file() or not (document or asset):
                        route.abort()
                        return
                    if document:
                        served_entry = True
                    route.fulfill(body=target.read_bytes(), content_type="text/html" if document else mimetypes.guess_type(target.name)[0] or "application/octet-stream",
                                  headers={"Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff"})

                context.route("**/*", respond)
                page.goto(entry, wait_until="load", timeout=timeout_ms)
                page.pdf(path=str(temporary), format="A4", print_background=True, margin=PDF_MARGIN)
                if not valid_pdf(temporary):
                    return False
                temporary.replace(pdf)
            finally:
                browser.close()
    except Exception:
        return False
    finally:
        temporary.unlink(missing_ok=True)
    return True


def valid_pdf(path: Path) -> bool:
    import pymupdf
    try:
        with pymupdf.open(path) as document:
            return document.is_pdf and document.page_count > 0
    except (OSError, RuntimeError, ValueError):
        return False


def hwp_to_pdf(path: Path, out_dir: Path, timeout: int = 180) -> Path | None:
    """HWP → out_dir/<이름>.pdf. 못 바꾸면 None."""
    if path.suffix.lower() not in HWP_EXTS:
        return None
    work = out_dir / "_html" / path.stem
    pdf = out_dir / f"{path.stem}.pdf"
    if _looks_like_html(path):
        # 확장자만 .hwp 이고 내용은 HTML 인 파일이 있다(법령 원문 내려받기). 그대로 인쇄한다.
        work.mkdir(parents=True, exist_ok=True)
        page = work / "index.html"
        shutil.copyfile(path, page)
        try:
            return pdf if html_to_pdf(page, pdf) else None
        finally:
            shutil.rmtree(out_dir / "_html", ignore_errors=True)
    exe = _tool("hwp5html")
    if not exe:
        return None
    try:
        work.parent.mkdir(parents=True, exist_ok=True)   # hwp5html 은 출력 폴더를 os.mkdir 로 만든다(상위 폴더가 있어야 한다)
        if not _run([exe, "--output", str(work), str(path)], timeout):
            return None
        html = work / "index.xhtml"
        return pdf if html.exists() and html_to_pdf(html, pdf) else None
    finally:
        shutil.rmtree(out_dir / "_html", ignore_errors=True)


# ---- HWP 5.x 본문을 직접 읽는다(pyhwp 가 XML 로 옮기다 실패하는 파일용) --------------------------------
# 본문은 OLE 의 BodyText/SectionN 스트림. 레코드 머리(32비트): 태그 10비트, 수준 10비트, 크기 12비트(0xFFF 면 다음 32비트).
# 문단 글자는 PARA_TEXT(태그 67), UTF-16LE. 32 미만은 제어 문자: 문자 제어는 1글자, 인라인·확장 제어는 8글자를 차지한다.
PARA_TEXT = 67
CHAR_CONTROLS = {0, 10, 13, *range(24, 32)}


def _para_text(payload: bytes) -> str:
    units = struct.unpack(f"<{len(payload) // 2}H", payload[: len(payload) // 2 * 2])
    out, i = bytearray(), 0
    while i < len(units):
        code = units[i]
        if code >= 32:
            out += struct.pack("<H", code)
            i += 1
        elif code in CHAR_CONTROLS:
            out += "\n".encode("utf-16-le") if code in (10, 13) else b""
            i += 1
        else:
            out += "\t".encode("utf-16-le") if code == 9 else b""
            i += 8
    return out.decode("utf-16-le", errors="ignore")


def _section_text(raw: bytes) -> list[str]:
    paragraphs, pos = [], 0
    while pos + 4 <= len(raw):
        head = struct.unpack_from("<I", raw, pos)[0]
        tag, size = head & 0x3FF, (head >> 20) & 0xFFF
        pos += 4
        if size == 0xFFF:
            size = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
        if tag == PARA_TEXT:
            text = _para_text(raw[pos:pos + size]).strip()
            if text:
                paragraphs.append(text)
        pos += size
    return paragraphs


def hwp5_text(path: Path) -> list[dict]:
    """HWP 5.x 의 구역(Section)별 글: [{page: 구역 번호, text}]. 암호가 걸렸거나 읽을 수 없으면 []."""
    import olefile
    try:
        with olefile.OleFileIO(str(path)) as ole:
            flags = struct.unpack_from("<I", ole.openstream("FileHeader").read(), 36)[0]
            if flags & 0x2:            # 암호 문서
                return []
            sections = sorted((e for e in ole.listdir() if len(e) == 2 and e[0] == "BodyText" and e[1].startswith("Section")),
                              key=lambda e: int(e[1][7:] or 0))
            pages = []
            for n, entry in enumerate(sections, 1):
                data = ole.openstream(entry).read()
                raw = zlib.decompress(data, -15) if flags & 0x1 else data
                text = "\n\n".join(_section_text(raw))
                if text:
                    pages.append({"page": n, "text": text})
            return pages
    except (OSError, ValueError, zlib.error, struct.error):
        return []


def _paragraph_html(text: str) -> str:
    safe = html_lib.escape(text)
    if len(text) <= HEADING_MAX_CHARS and CHAPTER_RE.match(text):
        return f"<h2>{safe}</h2>"
    if len(text) <= HEADING_MAX_CHARS and SECTION_RE.match(text):
        return f"<h3>{safe}</h3>"
    return f"<p>{safe}</p>"


def text_html(pages: list[dict], title: str) -> str:
    """뽑은 글([{page, text}])을 인쇄할 HTML 로. 줄마다 문단 하나, 쪽(구역)마다 새 쪽."""
    sections = []
    for page in pages:
        lines = [line.strip() for line in page.get("text", "").splitlines() if line.strip()]
        if lines:
            sections.append("<section>" + "".join(_paragraph_html(line) for line in lines) + "</section>")
    return (f"<!doctype html><html lang='ko'><head><meta charset='utf-8'><title>{html_lib.escape(title)}</title>"
            f"<style>{TEXT_CSS}</style></head><body>{''.join(sections)}</body></html>")


def text_to_pdf(path: Path, out_dir: Path) -> Path | None:
    """HWP(hwp5txt, 안 되면 본문 레코드)·HWPX(본문 XML)의 글 → out_dir/<이름>.pdf. 글이 없으면 None."""
    if path.suffix.lower() not in TEXT_EXTS:
        return None
    from rag import extract_any
    pages = [p for p in extract_any(path) if p.get("text", "").strip()]
    if not pages:
        return None
    work = out_dir / "_html" / path.stem
    work.mkdir(parents=True, exist_ok=True)
    page = work / "index.html"
    page.write_text(text_html(pages, path.stem), encoding="utf-8")
    pdf = out_dir / f"{path.stem}.pdf"
    try:
        return pdf if html_to_pdf(page, pdf) else None
    finally:
        shutil.rmtree(out_dir / "_html", ignore_errors=True)


def to_pdf(path: Path, out_dir: Path) -> Path | None:
    """HWP·HWPX → PDF. 레이아웃을 살리는 pyhwp 인쇄를 먼저, 안 되면 글만 옮겨 인쇄한다."""
    return hwp_to_pdf(path, out_dir) or text_to_pdf(path, out_dir)


def _sync_metadata(record: dict, folder: Path) -> None:
    """문서 폴더의 metadata.json 도 documents.jsonl 과 같은 첨부 기록을 갖게 한다."""
    meta = folder / "metadata.json"
    if meta.exists():
        tmp = meta.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(meta)


def _remove_markdown(job_dir: Path, stored: str) -> None:
    """예전에 만든 Markdown 변환본을 지운다(이제 데이터셋은 PDF 만 받는다). 빈 converted_text 폴더도 지운다."""
    md = resolve_job_path(job_dir, stored)
    if md.suffix.lower() == ".md":
        md.unlink(missing_ok=True)
        if md.parent.is_dir() and not any(md.parent.iterdir()):
            md.parent.rmdir()


def backfill(runs_root: Path, log: Callable[[str], None] = print) -> dict:
    """runs_root/*/documents.jsonl 의 HWP·HWPX 첨부 가운데 아직 PDF 가 없는 것을 바꾸고 경로를 적는다(작업 폴더 기준 상대경로).
    예전에 Markdown 으로 바꾼 첨부는 PDF 로 다시 바꾸고 Markdown 과 그 기록(converted_text_path)을 지운다."""
    report = {"pdf": 0, "failed": 0, "skipped": 0, "markdown_removed": 0}
    for jsonl in sorted(runs_root.glob("*/documents.jsonl")):
        job_dir = jsonl.parent
        records = [json.loads(line) for line in jsonl_rows(jsonl.read_text(encoding="utf-8"))]
        changed = []
        cleanup = []
        for record in records:
            touched = set()
            for att in record.get("attachments") or []:
                local = resolve_job_path(job_dir, att.get("local_path", ""))
                if local.suffix.lower() not in TEXT_EXTS or not local.exists():
                    continue
                converted = att.get("converted_pdf_path")
                if converted and valid_pdf(resolve_job_path(job_dir, converted)):
                    report["skipped"] += 1
                else:
                    pdf = to_pdf(local, local.parent / PDF_DIR)
                    if not pdf or not valid_pdf(pdf):
                        report["failed"] += 1
                        log(f"실패: {local.name}")
                        continue
                    att["converted_pdf_path"] = to_job_relative(pdf, job_dir)
                    report["pdf"] += 1
                    touched.add(local.parent)
                    log(f"PDF: {local.name}")
                if "converted_text_path" in att:
                    old_md = att.pop("converted_text_path")
                    touched.add(local.parent)
                    if old_md:
                        cleanup.append(old_md)
            if touched:
                changed.append((record, touched))
        if changed:
            for record, folders in changed:
                for folder in folders:
                    _sync_metadata(record, folder)
            tmp = jsonl.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(jsonl_line(r) for r in records), encoding="utf-8")
            tmp.replace(jsonl)
            # 두 메타데이터 저장이 모두 성공해야 이전 전사본을 지운다. 실패하면 재시도할 수 있다.
            for stored in cleanup:
                _remove_markdown(job_dir, stored)
                report["markdown_removed"] += 1
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["backfill"])
    ap.add_argument("runs_root", type=Path)
    a = ap.parse_args()
    print(json.dumps(backfill(a.runs_root), ensure_ascii=False))


if __name__ == "__main__":
    main()

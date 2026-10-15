"""HWP·HWPX 첨부를 데이터셋이 읽을 수 있는 PDF 로 바꾼다: pyhwp HTML → Chromium 인쇄, 안 되면 뽑은 글을 인쇄. 결과는 PDF 뿐이다."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pymupdf
import pytest

import office_convert as oc

HTML = """<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><meta charset="utf-8"/></head>
<body><h1>국방부 채권관리지침</h1><p>제1조(목적) 이 지침은 채권 관리에 필요한 사항을 정한다.</p>
<table border="1"><tr><td>회수 금액</td><td>위탁수수료</td></tr><tr><td>100만원 이하</td><td>100분의 10</td></tr></table></body></html>"""


def fake_pyhwp(monkeypatch, ok=True):
    """hwp5html 이 output 폴더에 index.xhtml 을 쓰는 것을 흉내 낸다."""
    calls = []

    def run(command, timeout):
        calls.append(command)
        out = Path(command[command.index("--output") + 1])
        if not ok or not out.parent.is_dir():          # 실제 hwp5html 은 os.mkdir 이라 상위 폴더가 없으면 실패한다
            return False
        out.mkdir(exist_ok=True)
        (out / "index.xhtml").write_text(HTML, encoding="utf-8")
        return True
    monkeypatch.setattr(oc, "_run", run)
    return calls


def test_html_is_printed_to_a_pdf_whose_text_can_be_read_back(tmp_path):
    html = tmp_path / "index.xhtml"
    html.write_text(HTML, encoding="utf-8")
    assert oc.html_to_pdf(html, tmp_path / "out.pdf")
    text = "".join(page.get_text() for page in pymupdf.open(tmp_path / "out.pdf"))
    assert "제1조(목적)" in text and "100분의 10" in text


def test_hwp_becomes_a_pdf_next_to_the_attachment(tmp_path, monkeypatch):
    calls = fake_pyhwp(monkeypatch)
    hwp = tmp_path / "지침.hwp"
    hwp.write_bytes(b"HWP")
    pdf = oc.hwp_to_pdf(hwp, tmp_path / "converted_pdf")
    assert pdf == tmp_path / "converted_pdf" / "지침.pdf" and "채권 관리" in pymupdf.open(pdf)[0].get_text()
    assert calls and not (tmp_path / "converted_pdf" / "_html").exists()                # 중간 HTML 은 지운다


def test_a_failed_conversion_returns_nothing(tmp_path, monkeypatch):
    fake_pyhwp(monkeypatch, ok=False)
    hwp = tmp_path / "깨진.hwp"
    hwp.write_bytes(b"HWP")
    assert oc.hwp_to_pdf(hwp, tmp_path / "out") is None


def write_hwpx(path: Path, sections: list[list[str]]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for n, texts in enumerate(sections):
            body = "".join(f"<hp:t>{t}</hp:t>" for t in texts)
            z.writestr(f"Contents/section{n}.xml", f'<s xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">{body}</s>')
    return path


def test_hwpx_becomes_a_pdf_with_one_page_per_section(tmp_path):
    hwpx = write_hwpx(tmp_path / "규칙.hwpx", [["제1장 총칙", "제1조(목적) 이 규칙은 예비전력 관리에 필요한 사항을 정한다."],
                                              ["제2장 동원", "제5조(소집) 동원 소집은 다음과 같이 한다."]])
    pdf = oc.to_pdf(hwpx, tmp_path / "converted_pdf")
    assert pdf == tmp_path / "converted_pdf" / "규칙.pdf" and not (tmp_path / "converted_pdf" / "_html").exists()
    pages = [page.get_text() for page in pymupdf.open(pdf)]
    assert len(pages) == 2 and "예비전력 관리" in pages[0] and "동원 소집" in pages[1]
    assert not list(tmp_path.rglob("*.md"))                                              # Markdown 은 만들지 않는다


def test_chapter_and_section_lines_are_printed_as_headings_and_text_is_escaped():
    html = oc.text_html([{"page": 1, "text": "제1장 총칙\n제1절 목적\n제1조 <별표 1> & 기준"}], "규칙")
    assert "<h2>제1장 총칙</h2>" in html and "<h3>제1절 목적</h3>" in html
    assert "<p>제1조 &lt;별표 1&gt; &amp; 기준</p>" in html


def test_an_hwp_that_pyhwp_cannot_print_falls_back_to_its_text(tmp_path, monkeypatch):
    fake_pyhwp(monkeypatch, ok=False)
    monkeypatch.setattr("rag.extract_hwp", lambda path: [{"page": 1, "text": "제1조(목적) 이 편람은 예비군 실무를 정한다."}])
    hwp = tmp_path / "편람.hwp"
    hwp.write_bytes(b"HWP")
    pdf = oc.to_pdf(hwp, tmp_path / "converted_pdf")
    assert pdf and "예비군 실무" in pymupdf.open(pdf)[0].get_text()


def test_nothing_is_made_when_there_is_no_text(tmp_path, monkeypatch):
    fake_pyhwp(monkeypatch, ok=False)
    monkeypatch.setattr("rag.extract_hwp", lambda path: [])
    hwp = tmp_path / "빈.hwp"
    hwp.write_bytes(b"HWP")
    assert oc.to_pdf(hwp, tmp_path / "out") is None and oc.to_pdf(tmp_path / "표.xlsx", tmp_path / "out") is None


def write_job(tmp_path, attachments, status="PARTIAL"):
    job = tmp_path / "runs-x" / "job1"
    folder = job / "documents" / "지침"
    folder.mkdir(parents=True)
    records = []
    for name in attachments:
        (folder / name).write_bytes(b"data")
        records.append({"display_title": name, "source_url": "u", "original_name": name, "local_path": f"documents/지침/{name}",
                        "extension": Path(name).suffix, "content_type": "", "size_bytes": 4, "sha256": name, "converted_pdf_path": ""})
    doc = {"title": "국방부 채권관리지침", "source_url": "https://www.mnd.go.kr/bbsgroup/mnd/2/I_1/artclView.do", "status": status,
           "attachments": records}
    (job / "documents.jsonl").write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
    return job


def fake_to_pdf(monkeypatch, fail: set[str] = frozenset()):
    def convert(path, out_dir):
        if path.stem in fail:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        with pymupdf.open() as document:
            document.new_page().insert_text((30, 30), "Converted attachment")
            document.save(out_dir / f"{path.stem}.pdf")
        return out_dir / f"{path.stem}.pdf"
    monkeypatch.setattr(oc, "to_pdf", convert)


def read_attachments(job: Path) -> dict[str, dict]:
    return {a["original_name"]: a for a in json.loads((job / "documents.jsonl").read_text(encoding="utf-8"))["attachments"]}


def test_backfill_converts_saved_attachments_and_records_the_paths(tmp_path, monkeypatch):
    job = write_job(tmp_path, ["지침.hwp", "규칙.hwpx", "깨진.hwp", "도구.zip"])
    fake_to_pdf(monkeypatch, fail={"깨진"})
    assert oc.backfill(tmp_path / "runs-x") == {"pdf": 2, "failed": 1, "skipped": 0, "markdown_removed": 0}
    atts = read_attachments(job)
    assert atts["지침.hwp"]["converted_pdf_path"] == "documents/지침/converted_pdf/지침.pdf"
    assert atts["규칙.hwpx"]["converted_pdf_path"] == "documents/지침/converted_pdf/규칙.pdf"
    assert atts["깨진.hwp"]["converted_pdf_path"] == "" and atts["도구.zip"]["converted_pdf_path"] == ""   # 문서가 아닌 첨부는 그대로
    assert oc.backfill(tmp_path / "runs-x") == {"pdf": 0, "failed": 1, "skipped": 2, "markdown_removed": 0}  # 바꾼 것은 다시 바꾸지 않는다


def test_backfill_replaces_old_markdown_conversions_with_pdf(tmp_path, monkeypatch):
    """예전 버전은 PDF 로 못 바꾼 HWP·HWPX 를 Markdown 으로 바꿨다. 이제는 PDF 로 다시 바꾸고 Markdown 과 그 기록을 지운다."""
    job = write_job(tmp_path, ["편람.hwp"])
    folder = job / "documents" / "지침"
    (folder / "converted_text").mkdir()
    (folder / "converted_text" / "편람.md").write_text("<!-- page 1 -->\n제1조", encoding="utf-8")
    doc = json.loads((job / "documents.jsonl").read_text(encoding="utf-8"))
    doc["attachments"][0]["converted_text_path"] = "documents/지침/converted_text/편람.md"
    (job / "documents.jsonl").write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
    (folder / "metadata.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    fake_to_pdf(monkeypatch)
    assert oc.backfill(tmp_path / "runs-x") == {"pdf": 1, "failed": 0, "skipped": 0, "markdown_removed": 1}
    att = read_attachments(job)["편람.hwp"]
    assert att["converted_pdf_path"] == "documents/지침/converted_pdf/편람.pdf" and "converted_text_path" not in att
    assert not (folder / "converted_text").exists()                                     # Markdown 과 빈 폴더를 지운다
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))["attachments"][0]
    assert meta["converted_pdf_path"].endswith("편람.pdf") and "converted_text_path" not in meta


@pytest.mark.parametrize("failure", ["conversion", "metadata", "manifest"])
def test_backfill_preserves_previous_text_until_pdf_and_metadata_are_saved(tmp_path, monkeypatch, failure):
    job = write_job(tmp_path, ["편람.hwp"])
    folder = job / "documents/지침"
    old = folder / "converted_text/편람.md"
    old.parent.mkdir()
    old.write_text("Previous useful transcription")
    manifest = job / "documents.jsonl"
    record = json.loads(manifest.read_text())
    record["attachments"][0]["converted_text_path"] = str(old.relative_to(job))
    manifest.write_text(json.dumps(record))
    (folder / "metadata.json").write_text(json.dumps(record))
    fake_to_pdf(monkeypatch, fail={"편람"} if failure == "conversion" else set())
    if failure == "metadata":
        monkeypatch.setattr(oc, "_sync_metadata", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    if failure == "manifest":
        replace = Path.replace

        def fail_manifest(path, target):
            if Path(target) == manifest:
                raise OSError("disk full")
            return replace(path, target)
        monkeypatch.setattr(Path, "replace", fail_manifest)
    if failure == "conversion":
        assert oc.backfill(tmp_path / "runs-x")["failed"] == 1
    else:
        with pytest.raises(OSError, match="disk full"):
            oc.backfill(tmp_path / "runs-x")
    assert old.read_text() == "Previous useful transcription"
    assert read_attachments(job)["편람.hwp"]["converted_text_path"] == str(old.relative_to(job))


@pytest.mark.parametrize("contents", [None, b"not a PDF"])
def test_backfill_retries_a_missing_or_invalid_recorded_pdf(tmp_path, monkeypatch, contents):
    job = write_job(tmp_path, ["편람.hwp"])
    manifest = job / "documents.jsonl"
    record = json.loads(manifest.read_text())
    record["attachments"][0]["converted_pdf_path"] = "documents/지침/converted_pdf/편람.pdf"
    manifest.write_text(json.dumps(record))
    if contents is not None:
        existing = job / record["attachments"][0]["converted_pdf_path"]
        existing.parent.mkdir()
        existing.write_bytes(contents)
    fake_to_pdf(monkeypatch)
    assert oc.backfill(tmp_path / "runs-x")["pdf"] == 1
    assert oc.valid_pdf(job / read_attachments(job)["편람.hwp"]["converted_pdf_path"])


def test_html_rendering_blocks_local_files_frames_scripts_and_escaping_assets(tmp_path):
    secret = tmp_path / "private.txt"
    secret.write_text("PRIVATE_FILE_REVIEW_SENTINEL")
    css = tmp_path / "private.css"
    css.write_text('body::before {content:"PRIVATE_CSS_REVIEW_SENTINEL"}')
    work = tmp_path / "render"
    work.mkdir()
    (work / "escape.css").symlink_to(css)
    (work / "style.css").write_text('body::after {content:"ALLOWED_LOCAL_STYLE"}')
    source = work / "index.html"
    source.write_text(f'''<!doctype html><html><head><link rel="stylesheet" href="style.css">
        <link rel="stylesheet" href="escape.css"><link rel="stylesheet" href="../private.css">
        <link rel="stylesheet" href="{css.as_uri()}"></head><body>Safe document
        <iframe src="{secret.as_uri()}"></iframe><object data="{secret.as_uri()}"></object>
        <embed src="{secret.as_uri()}"><iframe src="../private.txt"></iframe>
        <script>document.body.append('SCRIPT_REVIEW_SENTINEL')</script></body></html>''')
    assert oc.html_to_pdf(source, tmp_path / "out.pdf")
    with pymupdf.open(tmp_path / "out.pdf") as document:
        text = "".join(page.get_text() for page in document)
    assert "Safe document" in text and "ALLOWED_LOCAL_STYLE" in text
    assert "PRIVATE_FILE_REVIEW_SENTINEL" not in text and "PRIVATE_CSS_REVIEW_SENTINEL" not in text
    assert "SCRIPT_REVIEW_SENTINEL" not in text


def test_an_hwp_that_is_really_an_html_page_is_printed_directly(tmp_path, monkeypatch):
    """실제 사례: '군 공항 이전 및 지원에 관한 특별법.hwp' 는 내용이 HTML(법령 원문 내려받기)이었다. pyhwp 는 읽지 못한다."""
    calls = fake_pyhwp(monkeypatch)
    fake = tmp_path / "특별법.hwp"
    fake.write_bytes("\r\n\r\n<html><head><meta charset='euc-kr'></head><body>제1조(목적) 군 공항 이전</body></html>".encode("euc-kr"))
    pdf = oc.hwp_to_pdf(fake, tmp_path / "converted_pdf")
    assert pdf and "군 공항 이전" in pymupdf.open(pdf)[0].get_text() and calls == []


def _record(tag: int, payload: bytes, level: int = 0) -> bytes:
    import struct
    size = len(payload)
    if size >= 0xFFF:
        return struct.pack("<I", tag | (level << 10) | (0xFFF << 20)) + struct.pack("<I", size) + payload
    return struct.pack("<I", tag | (level << 10) | (size << 20)) + payload


def test_hwp5_paragraph_records_are_read_without_pyhwp():
    """pyhwp 가 XML 로 옮기다 실패하는 HWP(실제 6건: 예비군 실무편람 등)는 본문 레코드에서 글자를 직접 읽는다.
    PARA_TEXT(태그 67)의 UTF-16 글자에서 제어 문자(확장·인라인 8글자, 문자 1글자)를 뺀다."""
    import zlib
    inline = "\x09".encode("utf-16-le") + b"\x00" * 14                         # 인라인 제어(탭): 8 WCHAR
    text1 = "제1조(목적)".encode("utf-16-le") + inline + "이 편람은".encode("utf-16-le") + "\r".encode("utf-16-le")
    extended = "\x0b".encode("utf-16-le") + b"\x00" * 14                       # 확장 제어(표 등): 8 WCHAR
    text2 = extended + ("예비군 " * 700).encode("utf-16-le")                  # 4,095바이트를 넘는 레코드
    raw = _record(66, b"\x00" * 8) + _record(67, text1) + _record(67, text2, level=1) + _record(68, b"\x00" * 4)
    assert oc._section_text(raw) == ["제1조(목적)\t이 편람은", ("예비군 " * 700).strip()]
    packed = zlib.compressobj(wbits=-15)
    compressed = packed.compress(raw) + packed.flush()
    assert oc._section_text(zlib.decompress(compressed, -15)) == oc._section_text(raw)

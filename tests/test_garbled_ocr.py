"""글자층이 깨진 PDF 쪽의 OCR 대상 선정과, 정상 쪽(PDF 글자)·깨진 쪽(OCR)을 섞어 만드는 데이터셋."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pymupdf
import pytest

import dataset_builder as db
import ocr_scanned as ocr
from text_quality import is_garbled

GARBLED = "o䄳㺔㾻䌇㵽䁇䅤㿎㪁o䅤䀶䋧o䅤䃔㯡㫠㼂㷍䁼䁌㩁㻛䌝 o䌈㮑䉢䀘䇿䅖㪈㴀㯚㼭㼩㩃䁼䁥㩁㼩䌝㷅䃔䍆䉁䂄䂄䋣"
CLEAN = "북한 특수작전군 병력은 20만여 명으로 평가된다. 전시 전·후방 지역에 침투하여 주요 시설을 타격한다."


def fake_doc(*texts):
    return [SimpleNamespace(get_text=lambda t=t: t) for t in texts]


# ---- OCR 대상 선정 -------------------------------------------------------

def test_garbled_pages_are_found_by_page_number():
    mostly_clean = CLEAN * 20 + GARBLED[:12]                   # 깨진 글자가 조금 섞인 쪽은 PDF 글자를 그대로 쓴다
    assert ocr.garbled_pages(fake_doc(CLEAN, GARBLED, "", mostly_clean, CLEAN + GARBLED)) == [2, 5]


def test_classify_keeps_scanned_files_whole_and_garbled_files_by_page():
    assert ocr.classify(fake_doc("", "", "쪽번호", CLEAN)) == ("file", [1, 2, 3])        # 기존 동작: 스캔 문서
    assert ocr.classify(fake_doc(CLEAN, GARBLED, CLEAN, CLEAN)) == ("pages", [2])
    assert ocr.classify(fake_doc(CLEAN, CLEAN)) is None
    assert ocr.classify(fake_doc()) is None
    # 절반 이상이 빈 쪽이면 깨진 쪽이 있어도 스캔 문서로 본다(전체 OCR)
    assert ocr.classify(fake_doc("", "", GARBLED))[0] == "file"


def make_pdf(path, pages):
    with pymupdf.open() as doc:
        for text in pages:
            page = doc.new_page()
            if text:
                page.insert_text((72, 100), text, fontname="korea", fontsize=11)
        doc.save(path)


def test_find_targets_selects_by_kind(tmp_path, monkeypatch):
    clean, scanned = tmp_path / "clean.pdf", tmp_path / "scanned.pdf"
    make_pdf(clean, [CLEAN, CLEAN])
    make_pdf(scanned, ["", ""])
    files = [{"path": clean, "name": "clean.pdf", "sha256": "a" * 64}, {"path": scanned, "name": "scanned.pdf", "sha256": "b" * 64},
             {"path": clean, "name": "garbled.pdf", "sha256": "c" * 64}]
    monkeypatch.setattr(ocr, "load_documents", lambda runs: [{"title": "문서"}])
    monkeypatch.setattr(ocr, "select_files", lambda d, include_en: files)
    real = ocr.classify
    monkeypatch.setattr(ocr, "classify", lambda doc: ("pages", [2]) if doc.name.endswith("clean.pdf") and marker["garbled"] else real(doc))
    marker = {"garbled": False}
    assert [(t["name"], t["mode"]) for t in ocr.find_targets(tmp_path)] == [("scanned.pdf", "file")]
    marker["garbled"] = True
    both = ocr.find_targets(tmp_path, kinds=("file", "pages"))
    assert {(t["name"], t["mode"], tuple(t["pages"])) for t in both} >= {("scanned.pdf", "file", (1, 2)), ("garbled.pdf", "pages", (2,))}
    assert all(t["mode"] == "pages" for t in ocr.find_targets(tmp_path, kinds=("pages",)))


def test_run_records_mode_in_meta(tmp_path, monkeypatch):
    import asyncio
    import httpx
    pdf = tmp_path / "g.pdf"
    make_pdf(pdf, [CLEAN, CLEAN])
    target = {"key": "k", "path": str(pdf), "name": "g.pdf", "title": "문서", "pages": [2], "n_pages": 2, "mode": "pages"}
    monkeypatch.setattr(ocr, "find_targets", lambda *a, **k: [target])
    original = httpx.AsyncClient
    monkeypatch.setattr(ocr.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "옮긴 글"}}]})), **kw))
    stats = asyncio.run(ocr.run(tmp_path, 1, "", 0, endpoints=["http://127.0.0.1:1/v1"], model="m", ocr_dir=tmp_path / "ocr",
                                kinds=("pages",)))
    assert stats["ok"] == 1
    meta = json.loads((tmp_path / "ocr/k/meta.json").read_text(encoding="utf-8"))
    assert meta["mode"] == "pages" and meta["ocr_pages"] == [2]
    assert sorted(p.name for p in (tmp_path / "ocr/k").glob("p*.md")) == ["p0002.md"]


# ---- 섞어 쓰기 -----------------------------------------------------------

class StubPdf:
    body_size, doc = 10.0, "pdf-doc"

    def blocks(self, skip_pages=frozenset()):
        every = [{"type": "heading", "page": 1, "size": 16.0, "text": "제1장 개요"}, {"type": "para", "page": 1, "text": "정상 본문"},
                 {"type": "para", "page": 2, "text": GARBLED}, {"type": "para", "page": 3, "text": "셋째 쪽 본문"}]
        return [b for b in every if b["page"] not in skip_pages]

    def heading_level(self, block):
        return 1

    def figures(self):
        return [db.Figure(1, "도표 1", ["정상 라벨"], [], "figure"), db.Figure(2, "", [GARBLED], [], "table"),
                db.Figure(2, "", [GARBLED], [0, 0, 1, 1], "figure"), db.Figure(3, "표 3", ["값"], [], "table")]


class StubOcr:
    pages = {2: "…"}

    def blocks(self):
        return [{"type": "heading", "page": 2, "size": 0.0, "hint": 2, "text": "추진 중점"}, {"type": "para", "page": 2, "text": "OCR 본문"}]

    def heading_level(self, block):
        return 3

    def figures(self):
        return [db.Figure(2, "표 2", ["| a | b |"], [], "table")]


def test_hybrid_takes_ocr_for_garbled_pages_and_pdf_text_for_the_rest():
    doc = db.HybridDoc(StubPdf(), StubOcr())
    blocks = doc.blocks()
    assert [(b["page"], b["text"]) for b in blocks] == [(1, "제1장 개요"), (1, "정상 본문"), (2, "추진 중점"), (2, "OCR 본문"), (3, "셋째 쪽 본문")]
    assert doc.heading_level(blocks[0]) == 1 and doc.heading_level(blocks[2]) == 3      # 제목 판정은 출처별 방식 그대로
    assert doc.ocr_pages == {2} and doc.body_size == 10.0 and doc.doc == "pdf-doc"
    figs = [(f.page, f.kind, f.caption) for f in doc.figures()]
    # OCR 쪽의 표는 OCR 것만 쓴다(PDF 쪽 표는 글자가 깨져 있다). 그림은 이미지 설명을 살리기 위해 남긴다.
    assert figs == [(1, "figure", "도표 1"), (2, "figure", ""), (2, "table", "표 2"), (3, "table", "표 3")]
    assert [f.untrusted_text for f in doc.figures()] == [False, True, False, False]   # OCR 쪽의 PDF 글자는 믿지 않는다


def test_pdf_paragraph_does_not_run_on_into_a_skipped_page(tmp_path):
    pdf = tmp_path / "p.pdf"
    make_pdf(pdf, ["첫째 쪽 문단이 문장 중간에서 끝나고", "둘째 쪽으로 이어지는 문단이다. " + CLEAN, "셋째 쪽 문단이다. " + CLEAN])
    an = db.PdfAnalyzer(pdf)
    joined = " ".join(b["text"] for b in an.blocks())
    assert "둘째 쪽으로 이어지는" in joined
    kept = an.blocks(skip_pages={2})
    assert "둘째 쪽으로 이어지는" not in " ".join(b["text"] for b in kept) and {b["page"] for b in kept} == {1, 3}
    an.doc.close()


def run_root(tmp_path, pages, sha="d" * 64):
    job = tmp_path / "runs" / "job1"
    (job / "documents").mkdir(parents=True)
    make_pdf(job / "documents" / "guide.pdf", pages)
    doc = {"status": "OK", "title": "2020년 안내서", "source_url": "https://www.mnd.go.kr/x", "category": "안내서",
           "attachments": [{"local_path": "documents/guide.pdf", "display_title": "안내서", "sha256": sha}]}
    (job / "documents.jsonl").write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
    return tmp_path / "runs", sha[:16]


def test_build_mixes_pdf_text_and_ocr_pages(tmp_path):
    runs, key = run_root(tmp_path, ["첫째 쪽은 정상이다. " + CLEAN, "둘째 쪽 원래 글자", "셋째 쪽도 정상이다. " + CLEAN])
    cache = tmp_path / "ocr" / key
    cache.mkdir(parents=True)
    (cache / "meta.json").write_text(json.dumps({"mode": "pages", "ocr_pages": [2]}), encoding="utf-8")
    (cache / "p0002.md").write_text("## 추진 중점\n\n다시 읽은 둘째 쪽 본문이다. 국방혁신의 다섯 가지 추진 중점을 설명한다.", encoding="utf-8")
    stats = db.build(runs, tmp_path / "out", ocr_dir=tmp_path / "ocr", vlm_dir=None, min_len=10)
    chunks = [json.loads(line) for line in (tmp_path / "out/chunks.jsonl").read_text(encoding="utf-8").splitlines()]
    text = "\n".join(c["text"] for c in chunks)
    assert "첫째 쪽은 정상이다" in text and "셋째 쪽도 정상이다" in text and "다시 읽은 둘째 쪽 본문" in text
    assert "둘째 쪽 원래 글자" not in text                       # OCR 한 쪽의 PDF 글자는 버린다
    by_page = {c["page_start"]: c for c in chunks}
    assert by_page[2].get("ocr") is True and "ocr" not in by_page[1]
    assert stats["files"][0]["ocr_pages"] == 1 and stats["chunks"] == len(chunks)


def test_build_without_mode_keeps_whole_file_ocr_behaviour(tmp_path):
    runs, key = run_root(tmp_path, ["", ""])
    cache = tmp_path / "ocr" / key
    cache.mkdir(parents=True)
    (cache / "meta.json").write_text(json.dumps({"ocr_pages": [1, 2]}), encoding="utf-8")       # 기존 스캔 문서 캐시
    (cache / "p0001.md").write_text("스캔 문서의 첫째 쪽을 읽은 글이다. 국방 정책의 기본 방향을 설명한다.", encoding="utf-8")
    db.build(runs, tmp_path / "out", ocr_dir=tmp_path / "ocr", vlm_dir=None, min_len=10)
    chunks = [json.loads(line) for line in (tmp_path / "out/chunks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert chunks and all(c.get("ocr") is True for c in chunks)


def test_build_drops_chunks_that_are_still_garbled(tmp_path, monkeypatch):
    runs, _ = run_root(tmp_path, [CLEAN, CLEAN])
    real = db.PdfAnalyzer.blocks
    monkeypatch.setattr(db.PdfAnalyzer, "blocks", lambda self: real(self) + [{"type": "para", "page": 2, "text": GARBLED * 3}])
    stats = db.build(runs, tmp_path / "out", ocr_dir=tmp_path / "none", vlm_dir=None, min_len=10)
    chunks = [json.loads(line) for line in (tmp_path / "out/chunks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert chunks and not any(is_garbled(c["text"]) for c in chunks)
    assert stats["dropped_garbled"] >= 1


def test_readable_figure_parts_are_kept_when_pdf_labels_are_garbled():
    fig = db.Figure(2, GARBLED, [GARBLED], [0, 0, 1, 1], "figure")
    vlm = {"description": "국방혁신 4.0의 다섯 가지 추진 중점을 보여 주는 그림이다.", "title": "추진 중점", "pdf_text": [GARBLED]}
    clean_fig, clean_vlm = db.readable_figure(fig, vlm)
    assert clean_fig.caption == "" and clean_fig.labels == [] and clean_fig.bbox == fig.bbox and clean_vlm["pdf_text"] == []
    parts, _ = db._vlm_parts(clean_fig, clean_vlm, 1000)
    assert "다섯 가지 추진 중점" in parts[0] and not is_garbled(parts[0]) and "䄳" not in parts[0]
    assert db.readable_figure(fig, None) is None                 # 설명도 없으면 읽을 것이 없다
    ok = db.Figure(1, "도표 1", ["정상"], [], "figure")
    assert db.readable_figure(ok, None) == (ok, None)
    untrusted = db.Figure(2, "읽히는 캡션", ["읽히는 라벨"], [], "figure", untrusted_text=True)
    assert db.readable_figure(untrusted, None) is None           # 깨진 쪽의 PDF 글자는 멀쩡해 보여도 쓰지 않는다
    kept, _ = db.readable_figure(untrusted, vlm)
    assert kept.caption == "" and kept.labels == []

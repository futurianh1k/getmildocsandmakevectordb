"""전체/본문/부록으로 나뉜 첨부의 선별과, '전체' 파일 안에서 글자 크기가 다른 부록을 따로 분석하는 처리."""
from __future__ import annotations

import json

import pymupdf

import dataset_builder as db
import pdf_layout

BODY = "북한 특수작전군 병력은 20만여 명으로 평가된다. 전시 전·후방 지역에 침투한다."
APPENDIX = "부록에 실린 연도별 국방비 현황과 주요 국방 통계 자료를 설명하는 문장이다."


def doc_with(tmp_path, *titles):
    atts = []
    for i, title in enumerate(titles):
        path = tmp_path / f"{title}.pdf"
        path.write_bytes(b"%PDF")
        atts.append({"display_title": title, "local_path": str(path), "sha256": f"{i:064d}"})
    return {"attachments": atts}


def editions(files):
    return sorted((f["lang"], f["edition"]) for f in files)


def test_full_edition_replaces_body_and_appendix(tmp_path):
    doc = doc_with(tmp_path, "2016 국방백서 국문 전체", "2016 국방백서 국문 본문", "2016 국방백서 국문 부록",
                   "2016 국방백서 영문 전체", "2016 국방백서 영문 본문", "2016 국방백서 영문 부록")
    assert editions(db.select_files(doc, include_en=False)) == [("ko", "전체")]
    assert editions(db.select_files(doc, include_en=True)) == [("en", "전체"), ("ko", "전체")]


def test_body_and_appendix_are_both_used_without_full_edition(tmp_path):
    doc = doc_with(tmp_path, "2010 국방백서 본문", "2010 국방백서 부록")
    assert editions(db.select_files(doc, include_en=False)) == [("ko", "본문"), ("ko", "부록")]


def test_unlabelled_files_stay_next_to_full_edition(tmp_path):
    doc = doc_with(tmp_path, "국방백서 전체", "국방백서 본문", "국방백서 요약")
    assert editions(db.select_files(doc, include_en=False)) == [("ko", ""), ("ko", "전체")]


def make_book(path, body_pages, appendix_pages):
    """본문은 10pt, 부록은 7pt 로 찍은 PDF."""
    with pymupdf.open() as doc:
        for size, text, count in ((10, BODY, body_pages), (7, APPENDIX, appendix_pages)):
            for _ in range(count):
                page = doc.new_page()
                for row in range(12):
                    page.insert_text((72, 120 + row * 20), f"{text} {len(doc)}-{row}", fontname="korea", fontsize=size)
        doc.save(path)


def test_appendix_in_smaller_type_is_read_as_body_text(tmp_path):
    path = tmp_path / "book.pdf"
    make_book(path, body_pages=14, appendix_pages=12)
    whole = db.PdfAnalyzer(path)
    assert whole.body_size == 10 and not any(b["page"] > 14 for b in whole.blocks())   # 부록 글이 본문에서 빠진다
    split = db.PdfAnalyzer(path, split_appendix=True)
    text = " ".join(b["text"] for b in split.blocks() if b["type"] == "para")
    assert all(f"{page}-{row}" in text for page in range(1, 27) for row in range(12))
    assert split.body_size == 10 and [(p.first, p.last, p.body_size) for p in split.parts] == [(1, 14, 10), (15, 26, 7)]
    assert not split.figures()   # 부록의 본문 글자를 도표 라벨로 보지 않는다


def test_single_type_size_is_not_split(tmp_path):
    path = tmp_path / "plain.pdf"
    make_book(path, body_pages=24, appendix_pages=0)
    an = db.PdfAnalyzer(path, split_appendix=True)
    assert [(p.first, p.last) for p in an.parts] == [(1, 24)]


def test_build_reuses_vlm_result_of_the_same_figure_from_another_file(tmp_path, monkeypatch):
    """본문·부록 파일로 만든 표·도표 설명을, 같은 내용의 '전체' 파일 도표에 그대로 쓴다."""
    out = tmp_path / "out"
    (out / "vlm").mkdir(parents=True)
    (out / "figures").mkdir()
    fig = db.Figure(page=300, caption="[도표 1] 국방비 추이", labels=["2021 | 52.8조", "2022 | 54.6조"], bbox=[1.0, 2.0, 3.0, 4.0])
    doc = {"title": "2022년 국방백서", "source_url": "https://source/2022"}
    doc_id = db.hashlib.sha1(doc["source_url"].encode()).hexdigest()[:16]
    old_id = "a" * 20
    previous = {"figure_id": old_id, "document_id": doc_id, "kind": "figure", "page": 2, "caption": fig.caption,
                "pdf_labels": fig.labels, "bbox": fig.bbox}
    (out / "figures.jsonl").write_text(json.dumps(previous, ensure_ascii=False) + "\n", encoding="utf-8")
    (out / "vlm" / f"{old_id}.json").write_text(json.dumps({
        "figure_id": old_id, "visual_type": "chart", "title": "국방비 추이", "description": "국방비가 54.6조로 늘었다.",
        "coverage": 1.0, "model": "vlm", "image_path": "old.png"}, ensure_ascii=False), encoding="utf-8")
    (out / "figures" / f"{old_id}.png").write_bytes(b"png")

    class Doc:
        def __len__(self): return 400
        def close(self): pass

    class Analyzer:
        def __init__(self, *_args, **_kwargs): self.doc, self.body_size = Doc(), 10
        def blocks(self): return []
        def figures(self): return [fig]

    monkeypatch.setattr(db, "load_documents", lambda _: [doc])
    monkeypatch.setattr(db, "select_files", lambda *_: [{"path": tmp_path / "x.pdf", "name": "2022년 국방백서(전체).pdf",
                                                         "lang": "ko", "edition": "전체", "sha256": "f" * 64}])
    monkeypatch.setattr(db, "PdfAnalyzer", Analyzer)
    stats = db.build(tmp_path, out, min_len=1)
    rows = [json.loads(line) for line in (out / "chunks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert stats["vlm_applied"] == 1 and stats["vlm_reused"] == 1
    assert len(rows) == 1 and "54.6조로 늘었다" in rows[0]["text"] and rows[0]["page_start"] == 300
    new_id = rows[0]["figure_id"]
    assert new_id != old_id and rows[0]["image_path"] == str((out / "figures" / f"{new_id}.png").resolve())
    saved = json.loads((out / "vlm" / f"{new_id}.json").read_text(encoding="utf-8"))
    assert saved["figure_id"] == new_id          # 다음 빌드와 figure_enricher 는 새 id 로 바로 찾는다
    assert (out / "vlm" / f"{old_id}.json").exists()   # 이전 결과는 지우지 않는다


def test_appendix_start_ignores_sparse_tail_and_finds_large_appendix():
    from collections import Counter
    body, sparse = [Counter({10.0: 500})] * 20, [Counter({7.0: 5})] * 12
    assert pdf_layout.appendix_start(body + sparse) is None
    assert pdf_layout.appendix_start(body + [Counter()] * 12) is None
    assert pdf_layout.appendix_start([Counter({10.0: 300})] * 15 + [Counter({7.0: 900})] * 15) == 16   # 부록이 본문보다 긴 문서


def cell(text, x0, y0, size=7.5):
    return pdf_layout.Line(1, x0, y0, x0 + 20, y0 + 8, size, "f", text)


def test_table_fragments_split_by_unruled_rows_are_merged():
    """괘선 없는 '동결' 행에서 끊긴 조각은 한 표다. 좁게 잡힌 아래 조각도 합친 영역에서는 연도 열을 되찾는다."""
    top, bottom = (55, 137, 238, 199), (92, 246, 202, 324)
    lines = [cell("1972년", 61, 186), cell("1,200", 101, 186), cell("1973년", 61, 202), cell("동결", 160, 202),
             cell("1976년", 61, 249), cell("2,260", 101, 249)]
    assert pdf_layout.merge_table_boxes([bottom, top], lines) == [(55, 137, 238, 324)]


def test_separate_tables_stay_separate():
    top, bottom = (55, 137, 238, 199), (55, 246, 238, 324)
    rows = [cell("1972년", 61, 186), cell("1976년", 61, 249)]
    heading = [*rows, cell("병사 봉급 변화 추이", 61, 215, size=17.7)]
    caption = [*rows, cell("[도표 3-2] 국방비 추이", 61, 215)]
    side = (250, 137, 433, 199)
    assert len(pdf_layout.merge_table_boxes([top, bottom], rows)) == 2          # 사이가 비어 있고 떨어져 있다
    assert len(pdf_layout.merge_table_boxes([top, bottom], heading)) == 2       # 사이에 제목이 있다
    assert len(pdf_layout.merge_table_boxes([top, bottom], caption)) == 2       # 사이에 캡션이 있다
    assert len(pdf_layout.merge_table_boxes([top, side], rows)) == 2            # 좌우로 나란한 표

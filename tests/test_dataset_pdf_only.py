"""데이터셋 생성은 PDF 만 받는다. HWP·HWPX 첨부는 바꾼 PDF(office_convert)를 쓰고, Markdown 은 받지 않는다."""
from __future__ import annotations

import json

import dataset_builder as db


def job_with(tmp_path, files: dict[str, str], converted_pdf: str = ""):
    job = tmp_path / "runs-x" / "job1"
    folder = job / "documents" / "지침"
    folder.mkdir(parents=True)
    atts = []
    for name, body in files.items():
        (folder / name).write_text(body, encoding="utf-8")
        atts.append({"display_title": name, "local_path": f"documents/지침/{name}", "sha256": name,
                     "converted_pdf_path": converted_pdf})
    doc = {"title": "2024년 국방부 채권관리지침", "category": "지침/제도", "publication_date": "2024.11.20", "status": "PARTIAL",
           "source_url": "https://www.mnd.go.kr/bbsgroup/mnd/2/I_1/artclView.do", "attachments": atts}
    (job / "documents.jsonl").write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
    return tmp_path / "runs-x"


def test_select_files_takes_only_pdf_and_uses_the_converted_pdf_of_an_hwp(tmp_path):
    runs = job_with(tmp_path, {"지침.md": "# 제1장 총칙", "도구.zip": "x", "규칙.hwp": "x"})
    assert db.select_files(db.load_documents(runs)[0], False) == []                     # Markdown·ZIP·원본 HWP 는 받지 않는다
    runs2 = job_with(tmp_path / "b", {"규칙.hwp": "x"}, converted_pdf="documents/지침/converted_pdf/규칙.pdf")
    (runs2 / "job1/documents/지침/converted_pdf").mkdir()
    (runs2 / "job1/documents/지침/converted_pdf/규칙.pdf").write_bytes(b"%PDF-1.4")
    picked = db.select_files(db.load_documents(runs2)[0], False)
    assert [f["path"].name for f in picked] == ["규칙.pdf"]


def test_records_with_unicode_line_separators_survive_writing_and_reading(tmp_path):
    """실제 사례: '2021년 국방통계' PDF 의 깨진 글자에 U+0085·U+2028 이 섞였다. str.splitlines() 는 이 문자에서도 줄을 나눠
    documents.jsonl 한 줄이 여러 줄로 쪼개졌고, 데이터셋 생성은 그 문서를 조용히 건너뛰었다."""
    import storage
    from rag import write_jsonl
    weird = "앞\x85중간 뒤 끝"
    line = storage.jsonl_line({"text": weird})
    assert line.count("\n") == 1 and len(line.splitlines()) == 1 and json.loads(line)["text"] == weird
    write_jsonl(tmp_path / "rows.jsonl", [{"text": weird}])
    assert len((tmp_path / "rows.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    runs = job_with(tmp_path, {"지침.pdf": "x"})
    jsonl = runs / "job1/documents.jsonl"
    doc = json.loads(jsonl.read_text(encoding="utf-8"))
    jsonl.write_text(json.dumps({**doc, "original_text": weird}, ensure_ascii=False) + "\n", encoding="utf-8")   # 예전 방식으로 쓴 파일
    assert len(db.load_documents(runs)) == 1                                              # 읽는 쪽도 '\n' 으로만 나눈다

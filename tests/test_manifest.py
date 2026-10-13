"""전역 매니페스트: 여러 수집 작업의 파일을 SHA-256 기준으로 합치고 중복·개정판을 연결한다."""
from __future__ import annotations

import csv
import json

import manifest as mf

SHA_A, SHA_B, SHA_C = "a" * 64, "b" * 64, "c" * 64


def att(sha, name="백서.pdf", url="https://www.mnd.go.kr/files/a.pdf", size=10, title="2022 국방백서(전체)"):
    return {"display_title": title, "source_url": url, "original_name": name, "local_path": f"documents/{name}",
            "extension": ".pdf", "content_type": "application/pdf", "size_bytes": size, "sha256": sha,
            "converted_pdf_path": "", "extraction_status": "OK", "error": ""}


def doc(attachments, when, source="https://www.mnd.go.kr/pblictn/1/artclView.do", **over):
    return {"document_id": "d1", "title": "2022년 국방백서", "department": "국방부 정책기획관실",
            "publication_date": "2023년 2월", "category": "국방백서", "source_url": source,
            "attachments": attachments, "status": "OK", "downloaded_at": when, **over}


def write_job(data, root, job, docs, files=()):
    folder = data / root / job
    (folder / "documents").mkdir(parents=True)
    (folder / "documents.jsonl").write_text("".join(json.dumps(d, ensure_ascii=False) + "\n" for d in docs), encoding="utf-8")
    for name in files:
        (folder / "documents" / name).write_bytes(b"x")
    return folder


def test_same_file_in_two_jobs_becomes_one_entry(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A)], "2026-10-07T20:00:00+09:00")], ["백서.pdf"])
    write_job(tmp_path, "runs-recent", "job2", [doc([att(SHA_A)], "2026-10-10T15:00:00+09:00")])
    (entry,) = mf.build_manifest(tmp_path)
    assert entry["sha256"] == SHA_A and entry["file_id"] == SHA_A[:16]
    assert entry["discovered_at"] == "2026-10-07T20:00:00+09:00"
    assert entry["last_verified_at"] == "2026-10-10T15:00:00+09:00"
    assert entry["duplicate_count"] == 1
    assert [(c["run_root"], c["job_id"], c["exists"]) for c in entry["copies"]] == [("runs", "job1", True), ("runs-recent", "job2", False)]
    assert entry["access_status"] == "downloaded"


def test_metadata_fields_and_unverified_values_stay_null(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A, size=123)], "2026-10-07T20:00:00+09:00")], ["백서.pdf"])
    (entry,) = mf.build_manifest(tmp_path)
    assert entry["document_title"] == "2022년 국방백서" and entry["file_title"] == "2022 국방백서(전체)"
    assert entry["issuing_agency"] == "국방부 정책기획관실" and entry["publishing_agency"] == "mnd"
    assert entry["source_page_url"].endswith("artclView.do") and entry["download_url"].endswith("a.pdf")
    assert entry["file_format"] == "pdf" and entry["file_size"] == 123 and entry["category"] == "국방백서"
    # 확인하지 않은 값은 만들어 내지 않는다
    assert entry["license_status"] is None and entry["sensitivity_review"] is None and entry["page_count"] is None


def test_unknown_host_has_no_publishing_agency(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A)], "2026-10-07T20:00:00+09:00", source="http://127.0.0.1:9/x")])
    assert mf.build_manifest(tmp_path)[0]["publishing_agency"] is None


def test_changed_file_at_same_place_is_linked_as_revision_and_both_kept(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A)], "2026-10-07T20:00:00+09:00")])
    write_job(tmp_path, "runs", "job2", [doc([att(SHA_B)], "2026-10-09T20:00:00+09:00")])
    old, new = sorted(mf.build_manifest(tmp_path), key=lambda e: e["discovered_at"])
    assert old["revision_of"] is None and old["superseded_by"] == SHA_B
    assert new["revision_of"] == SHA_A and new["superseded_by"] is None


def test_different_files_of_one_document_are_not_revisions(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A, title="전체"), att(SHA_C, name="요약.pdf", title="요약")],
                                             "2026-10-07T20:00:00+09:00")])
    assert all(e["revision_of"] is None and e["superseded_by"] is None for e in mf.build_manifest(tmp_path))


def test_failed_documents_and_broken_lines_are_reported_not_dropped(tmp_path):
    folder = write_job(tmp_path, "runs", "job1", [doc([], "2026-10-07T20:00:00+09:00", status="FAILED", error="첨부 없음")])
    with (folder / "documents.jsonl").open("a", encoding="utf-8") as out:
        out.write("{broken json\n")
    assert mf.build_manifest(tmp_path) == []
    summary = mf.summarize(tmp_path)
    assert summary["documents_without_files"] == 1 and summary["unreadable_lines"] == 1


def test_write_outputs_jsonl_csv_and_summary(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A), att(SHA_C, name="요약.pdf")], "2026-10-07T20:00:00+09:00")], ["백서.pdf"])
    write_job(tmp_path, "runs", "job2", [doc([att(SHA_A)], "2026-10-08T20:00:00+09:00")])
    summary = mf.write_manifest(tmp_path)
    out = tmp_path / "manifest"
    rows = [json.loads(line) for line in (out / "files.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["sha256"] for r in rows} == {SHA_A, SHA_C}
    with (out / "files.csv").open(encoding="utf-8-sig", newline="") as f:
        table = list(csv.DictReader(f))
    assert len(table) == 2 and "copies" not in table[0] and table[0]["copy_count"]
    assert summary == json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["unique_files"] == 2 and summary["duplicate_copies"] == 1 and summary["jobs"] == 2
    assert summary["by_agency"] == {"mnd": 2} and summary["by_format"] == {"pdf": 2}


def test_build_is_deterministic(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A), att(SHA_C, name="요약.pdf")], "2026-10-07T20:00:00+09:00")])
    assert mf.build_manifest(tmp_path) == mf.build_manifest(tmp_path)


def test_generic_labels_and_reverted_content_are_not_linked(tmp_path):
    # 이름이 '다운로드'뿐이면 서로 다른 파일일 수 있다
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A, title="PDF 다운로드")], "2026-10-07T20:00:00+09:00")])
    write_job(tmp_path, "runs", "job2", [doc([att(SHA_B, title="PDF 다운로드")], "2026-10-08T20:00:00+09:00")])
    assert all(e["revision_of"] is None for e in mf.build_manifest(tmp_path))
    # A → B → A: 어느 쪽이 최신인지 단정하지 않는다
    other = tmp_path / "second"
    for n, sha in enumerate([SHA_A, SHA_B, SHA_A], 1):
        write_job(other, "runs", f"job{n}", [doc([att(sha)], f"2026-10-0{n}T20:00:00+09:00")])
    assert all(e["revision_of"] is None and e["superseded_by"] is None for e in mf.build_manifest(other))


def test_rows_without_timestamp_never_become_the_older_revision(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A)], "")])
    write_job(tmp_path, "runs", "job2", [doc([att(SHA_B)], "2026-10-08T20:00:00+09:00")])
    entries = {e["sha256"]: e for e in mf.build_manifest(tmp_path)}
    assert entries[SHA_B]["revision_of"] is None and entries[SHA_A]["discovered_at"] is None


def test_malformed_rows_are_counted_not_fatal(tmp_path):
    bad = [doc([att(["not", "a", "hash"]), att(123), att("zz"), "text", att(SHA_A)], 20261007),
           doc("not-a-list", "2026-10-07T20:00:00+09:00")]
    write_job(tmp_path, "runs", "job1", bad)
    (entry,) = mf.build_manifest(tmp_path)
    assert entry["sha256"] == SHA_A and entry["discovered_at"] is None
    summary = mf.summarize(tmp_path)
    assert summary["invalid_attachments"] == 4 and summary["unreadable_lines"] == 1


def test_jobs_in_other_output_folders_are_included_but_not_the_manifest_itself(tmp_path):
    write_job(tmp_path, "custom-root", "job1", [doc([att(SHA_A)], "2026-10-07T20:00:00+09:00")])
    mf.write_manifest(tmp_path)
    (tmp_path / "manifest" / "x").mkdir()
    (tmp_path / "manifest" / "x" / "documents.jsonl").write_text(json.dumps(doc([att(SHA_B)], "2026-10-08T20:00:00+09:00")) + "\n")
    assert [e["sha256"] for e in mf.build_manifest(tmp_path)] == [SHA_A]


def test_csv_neutralises_spreadsheet_formulas(tmp_path):
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A, title="=HYPERLINK(\"http://x\")")], "2026-10-07T20:00:00+09:00",
                                             title="@SUM(1)")])
    mf.write_manifest(tmp_path)
    with (tmp_path / "manifest" / "files.csv").open(encoding="utf-8-sig", newline="") as f:
        (row,) = list(csv.DictReader(f))
    assert row["document_title"] == "'@SUM(1)" and row["file_title"].startswith("'=")


def test_concurrent_writes_leave_complete_files_and_no_temp_files(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    write_job(tmp_path, "runs", "job1", [doc([att(SHA_A), att(SHA_C, name="요약.pdf", title="요약")], "2026-10-07T20:00:00+09:00")])
    with ThreadPoolExecutor(8) as pool:
        summaries = list(pool.map(lambda _: mf.write_manifest(tmp_path), range(16)))
    out = tmp_path / "manifest"
    assert all(s["unique_files"] == 2 for s in summaries)
    assert sorted(p.name for p in out.iterdir()) == ["files.csv", "files.jsonl", "summary.json"]
    assert len((out / "files.jsonl").read_text(encoding="utf-8").splitlines()) == 2

"""평가셋 후보: 로컬 모델이 청크로 질문·답 후보를 만들고, 사람이 고쳐 승인한 것만 평가 항목이 된다.
답하지 말아야 할 질문(범위 밖·자료에 없음·틀린 전제·의견)도 후보로 넣고, '확인할 수 없습니다'로 답해야 통과한다."""
from __future__ import annotations

import json

import pytest

import eval_candidates
import eval_cases
import rag_answer
from test_report_answer import StubEngine, stub  # noqa: F401  (stub 은 fixture)


def chunk(n, year=2022, content_type="text", document_id=None, text=None, **over):
    body = text or f"병사 봉급은 병장 기준 {n}00,000원이며 단계적으로 인상한다. 이는 장병의 처우를 개선하기 위한 정책이다. " * 5
    return {"chunk_id": f"c{n}", "document_id": document_id or f"d{n}", "title": f"{year}년 자료 {n}", "edition": "", "year": year,
            "content_type": content_type, "section_path": "제1장", "page_start": n, "page_end": n, "lang": "ko", "text": body, **over}


@pytest.fixture
def chunks_file(tmp_path):
    rows = [chunk(1, 2026), chunk(2, 2025, "table"), chunk(3, 2024, "figure"), chunk(4, 2020), chunk(5, 2018),
            chunk(6, 2026, section_path="발간사"),                       # 머리말은 고르지 않는다
            chunk(7, 2026, text="짧다"),                                  # 너무 짧다
            chunk(8, 2026, text="ปฐพีวงศ์" * 60)]                         # 글자가 깨졌다(엉뚱한 문자 체계)
    path = tmp_path / "chunks.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    return path


@pytest.fixture
def candidates(isolated_eval_store):
    return eval_candidates.CandidateStore(isolated_eval_store.path)


def test_sampling_prefers_recent_documents_and_skips_unusable_chunks(chunks_file):
    picked = eval_candidates.sample_chunks(chunks_file, n=3, seed=1)
    assert [c["year"] for c in picked] == [2026, 2025, 2024]
    every = eval_candidates.sample_chunks(chunks_file, n=50, seed=1)
    assert {c["chunk_id"] for c in every} == {"c1", "c2", "c3", "c4", "c5"}


def test_generated_candidates_keep_their_evidence_and_wait_for_review(chunks_file, candidates):
    def ask(prompt):
        n = prompt.split("p.")[1].split()[0]
        return f'생각 중… {{"question": "병장 봉급은 얼마인가? ({n})", "answer": "병장 기준 {n}00,000원이다."}}'
    report = eval_candidates.generate(candidates, chunks_file, n=2, ask=ask, model="qwen3:14b", refusals=False)
    assert report == {"made": 2, "skipped": 0, "refusals": 0}
    pending = candidates.items("pending")
    assert [c["question"] for c in pending] == ["병장 봉급은 얼마인가? (1)", "병장 봉급은 얼마인가? (2)"]
    first = pending[0]
    assert first["expect"] == "answer" and first["generator"] == "qwen3:14b" and first["kind"] == "text"
    assert first["sources"][0]["chunk_id"] == "c1" and "병장 기준" in first["sources"][0]["text"]


@pytest.mark.parametrize("reply", ['{"question": "병장 봉급은?", "answer": "병장 기준 999,999원이다."}',   # 원문에 없는 수치
                                   '{"question": "", "answer": ""}', "JSON 이 아님", '{"question": "짧", "answer": "x"}'])
def test_candidates_the_evidence_does_not_support_are_dropped(chunks_file, candidates, reply):
    report = eval_candidates.generate(candidates, chunks_file, n=1, ask=lambda prompt: reply, model="m", refusals=False)
    assert report["made"] == 0 and report["skipped"] == 1 and candidates.items("pending") == []


def test_fixed_questions_that_must_be_refused_are_added_once(chunks_file, candidates):
    eval_candidates.generate(candidates, chunks_file, n=0, ask=lambda p: "", model="m")
    eval_candidates.generate(candidates, chunks_file, n=0, ask=lambda p: "", model="m")
    refusals = [c for c in candidates.items("pending") if c["expect"] == "refuse"]
    assert len(refusals) == len(eval_candidates.REFUSAL_QUESTIONS) >= 12
    assert {c["kind"] for c in refusals} == {"out_of_scope", "not_in_sources", "false_premise", "opinion"}
    assert all(c["answer"] == rag_answer.NOT_FOUND and c["sources"] == [] for c in refusals)


def test_approving_makes_an_eval_case_with_the_reviewers_edits(chunks_file, candidates, isolated_eval_store):
    eval_candidates.generate(candidates, chunks_file, n=1, model="m", refusals=False,
                             ask=lambda p: '{"question": "병장 봉급은?", "answer": "병장 기준 100,000원이다."}')
    cid = candidates.items("pending")[0]["id"]
    case = candidates.review(cid, "approve", reviewer="admin", question="2026년 병장 봉급은?", answer="병장 기준 100,000원이다. [1]")
    assert (case["question"], case["expect"], case["kind"], case["approved_by"]) == ("2026년 병장 봉급은?", "answer", "text", "admin")
    assert case["reference_sources"] == [{"title": "2026년 자료 1", "edition": "", "page_start": 1, "page_end": 1}]
    assert [c["id"] for c in isolated_eval_store.cases()] == [case["id"]]
    assert candidates.items("pending") == [] and candidates.items("approved")[0]["case_id"] == case["id"]
    with pytest.raises(ValueError):
        candidates.review(cid, "approve", reviewer="admin")                 # 두 번 승인하지 않는다


def test_rejected_candidates_are_kept_but_never_become_cases(chunks_file, candidates, isolated_eval_store):
    eval_candidates.generate(candidates, chunks_file, n=0, ask=lambda p: "", model="m")
    cid = candidates.items("pending")[0]["id"]
    candidates.review(cid, "reject", reviewer="admin", note="자료에 실제로 있음")
    rejected = candidates.items("rejected")
    assert rejected[0]["note"] == "자료에 실제로 있음" and isolated_eval_store.cases() == []
    assert candidates.counts()["rejected"] == 1


def test_a_refusal_case_passes_only_when_the_answer_says_it_cannot_tell():
    ok = eval_cases.compare(rag_answer.NOT_FOUND, [], {"answer": rag_answer.NOT_FOUND, "sources": []}, expect="refuse")
    made_up = eval_cases.compare(rag_answer.NOT_FOUND, [], {"answer": "2030년에는 200만 원이다. [1]", "sources": [{"n": 1}]}, expect="refuse")
    failed = eval_cases.compare(rag_answer.NOT_FOUND, [], None, expect="refuse")
    assert (ok["verdict"], made_up["verdict"], failed["verdict"]) == ("ok", "check", "check")
    summary = eval_cases.summarise([{**ok, "expect": "refuse"}, {**made_up, "expect": "refuse"},
                                    {**eval_cases.compare("20만 명", [], {"answer": "20만 명 [1]", "sources": [{"n": 1}]}), "expect": "answer"}])
    assert (summary["refuse_total"], summary["refused"]) == (2, 1)


def test_candidate_review_api_is_for_admins(stub, candidates, chunks_file, monkeypatch):  # noqa: F811
    client = stub(StubEngine())
    eval_candidates.generate(candidates, chunks_file, n=0, ask=lambda p: "", model="m")
    monkeypatch.setattr(eval_candidates, "store", candidates)
    listing = client.get("/api/eval/candidates?status=pending").json()
    assert listing["counts"]["pending"] == len(eval_candidates.REFUSAL_QUESTIONS) and listing["items"]
    cid = listing["items"][0]["id"]
    approved = client.put(f"/api/eval/candidates/{cid}", json={"action": "approve", "question": listing["items"][0]["question"],
                                                               "answer": rag_answer.NOT_FOUND})
    assert approved.status_code == 200 and approved.json()["expect"] == "refuse"
    assert client.put(f"/api/eval/candidates/{cid}", json={"action": "approve"}).status_code == 400
    assert client.put("/api/eval/candidates/nope", json={"action": "reject"}).status_code == 404


def test_only_one_generation_runs_at_a_time(stub, candidates, chunks_file, monkeypatch):  # noqa: F811
    import threading
    import eval_api
    client = stub(StubEngine())
    release = threading.Event()

    def slow_ask(prompt):
        release.wait(5)
        return '{"question": "", "answer": ""}'
    monkeypatch.setattr(eval_candidates, "store", candidates)
    monkeypatch.setattr(eval_candidates, "local_generator", lambda: (chunks_file, slow_ask, "m"))
    monkeypatch.setitem(eval_api._generation, "running", False)
    assert client.post("/api/eval/candidates/generate", json={"n": 2, "refusals": False}).status_code == 200
    assert client.post("/api/eval/candidates/generate", json={"n": 2}).status_code == 409
    release.set()
    for _ in range(100):
        state = client.get("/api/eval/candidates").json()["generation"]
        if not state["running"]:
            break
        threading.Event().wait(0.05)
    assert state["report"] == {"made": 0, "skipped": 2, "refusals": 0} and state["done"] == 2


def test_generation_reports_why_it_cannot_start(stub, monkeypatch):  # noqa: F811
    import eval_api
    client = stub(StubEngine())
    monkeypatch.setitem(eval_api._generation, "running", False)

    def refuse():
        raise ValueError("평가 후보는 이 서버의 로컬 답변 모델로만 만든다.")
    monkeypatch.setattr(eval_candidates, "local_generator", refuse)
    r = client.post("/api/eval/candidates/generate", json={"n": 5})
    assert r.status_code == 400 and "로컬" in r.json()["detail"] and eval_api._generation["running"] is False


def test_a_first_pass_review_suggests_but_does_not_decide(chunks_file, candidates, isolated_eval_store):
    eval_candidates.generate(candidates, chunks_file, n=1, model="m", refusals=False,
                             ask=lambda p: '{"question": "병장 봉급은?", "answer": "병장 기준 100,000원이다."}')
    cid = candidates.items("pending")[0]["id"]
    item = candidates.suggest(cid, "approve", "근거와 일치. 질문에 연도를 넣음", question="2026년 병장 봉급은?", answer="병장 기준 100,000원")
    assert (item["status"], item["suggestion"], item["question"], item["answer"]) == ("pending", "approve", "2026년 병장 봉급은?", "병장 기준 100,000원")
    assert item["suggestion_note"] == "근거와 일치. 질문에 연도를 넣음" and isolated_eval_store.cases() == []      # 평가 항목은 아직 아니다
    with pytest.raises(ValueError):
        candidates.suggest(cid, "maybe", "")
    candidates.review(cid, "approve", reviewer="admin")
    with pytest.raises(ValueError):
        candidates.suggest(cid, "reject", "늦은 의견")                                    # 검토가 끝난 후보는 바꾸지 않는다


def test_old_candidate_tables_gain_the_suggestion_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript(eval_candidates.SCHEMA)
    store = eval_candidates.CandidateStore(path)
    store.add("text", "answer", "질문 하나는?", "답", [], "m")
    assert store.items("pending")[0]["suggestion"] == ""

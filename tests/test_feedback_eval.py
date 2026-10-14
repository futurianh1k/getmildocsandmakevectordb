"""답변 평가(좋은 답/아쉬운 답·사유·고친 답)와 평가셋: 승격, 지금 설정으로 재실행, 기준 답과 비교."""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

import chat_history
import eval_cases
from chat_history import ChatHistoryStore
from eval_cases import EvalStore, compare
from test_chat_history import RUNTIME, SOURCE, request, result
from test_report_answer import StubEngine, stub  # noqa: F401  (stub 은 fixture)


@pytest.fixture
def store(tmp_path):
    return ChatHistoryStore(tmp_path / "h.db")


# ---- 답변 평가 ------------------------------------------------------------

def test_feedback_is_saved_listed_counted_and_can_be_cleared(store):
    good, bad, plain = (store.record(request(), result(), RUNTIME) for _ in range(3))
    assert store.feedback(good, 1) and store.feedback(bad, -1, "2023년 수치가 빠졌다", "병장 봉급은 100만 원이다 [1].")
    assert store.feedback("missing", 1) is False
    saved = store.get(bad)
    assert (saved["rating"], saved["feedback_note"], saved["corrected_answer"]) == (-1, "2023년 수치가 빠졌다", "병장 봉급은 100만 원이다 [1].")
    assert saved["feedback_at"].endswith("+00:00") and store.get(plain)["rating"] is None
    assert [t["id"] for t in store.list(rating="up")["items"]] == [good]
    assert [t["id"] for t in store.list(rating="down")["items"]] == [bad] and store.list(rating="down")["items"][0]["corrected"] is True
    assert [t["id"] for t in store.list(rating="unrated")["items"]] == [plain]
    stats = store.stats()
    assert (stats["rated_up"], stats["rated_down"], stats["corrected"]) == (1, 1, 1)
    store.feedback(bad, None)
    assert store.get(bad)["rating"] is None and store.get(bad)["corrected_answer"] == ""


def test_training_export_uses_corrections_and_drops_known_bad_answers(store):
    good, fixed, bad, plain = (store.record(request(), result(), RUNTIME) for _ in range(4))
    store.feedback(good, 1)
    store.feedback(fixed, -1, "", "고친 답 [1].")
    store.feedback(bad, -1, "틀렸다")
    rows = {r["id"]: r for r in map(json.loads, store.export("training"))}
    assert set(rows) == {good, fixed, plain}                       # 아쉬운 답인데 고친 답이 없으면 뺀다
    assert rows[fixed]["messages"][2]["content"] == "고친 답 [1]." and rows[fixed]["corrected"] is True
    assert rows[good]["rating"] == 1 and rows[plain]["rating"] is None
    approved = {json.loads(line)["id"] for line in store.export("training", approved_only=True)}
    assert approved == {good, fixed}                               # 사람이 확인한 것만


def test_version_1_database_gains_feedback_columns(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript(chat_history.SCHEMA_V1)
        db.execute("PRAGMA user_version=1")
        db.execute("INSERT INTO turns (id, created_at, question, status, record) VALUES ('a', '2026-10-13T00:00:00+00:00', '질문', 'error', '{}')")
    store = ChatHistoryStore(path)
    assert store.get("a")["rating"] is None and store.feedback("a", 1) and store.get("a")["rating"] == 1


# ---- 기준 답과 비교 --------------------------------------------------------

REFERENCE = "2022년 병장 봉급은 676,100원이고 2023년에는 1,000,000원이다 [1][2]."
REF_SOURCES = [{"title": "2022년 국방백서", "page_start": 375}, {"title": "2023년 병 복지 길라잡이", "page_start": 8}]


def test_compare_measures_numbers_sources_and_flags_what_to_check():
    same = compare(REFERENCE, REF_SOURCES, result("병장은 2022년 676,100원, 2023년 1,000,000원을 받는다 [1].",
                   sources=[dict(SOURCE), {**SOURCE, "n": 2, "title": "2023년 병 복지 길라잡이", "page_start": 8}]))
    assert same["status"] == "answered" and same["number_recall"] == 1.0 and same["source_recall"] == 1.0 and same["verdict"] == "ok"
    worse = compare(REFERENCE, REF_SOURCES, result("2022년 병장 봉급은 676,100원이다 [1]."))
    assert worse["number_recall"] == pytest.approx(2 / 4) and worse["missing_numbers"] == ["2023", "1,000,000"]
    assert worse["source_recall"] == 0.5 and worse["verdict"] == "check"
    from rag_answer import NOT_FOUND
    assert compare(REFERENCE, REF_SOURCES, result(NOT_FOUND, sources=[], cited=[]))["verdict"] == "check"
    assert compare(REFERENCE, REF_SOURCES, None)["status"] == "error"
    no_numbers = compare("청해부대는 선박을 호송했다.", [], result("청해부대는 선박 호송 임무를 수행했다 [1]."))
    assert no_numbers["number_recall"] is None and no_numbers["source_recall"] is None and no_numbers["verdict"] == "ok"
    assert compare("병력은 11군단 소속이다.", [], result("1군단 소속이다."))["number_recall"] == 0.0   # 숫자 경계를 지킨다


# ---- 평가셋과 재실행 -------------------------------------------------------

@pytest.fixture
def evals(store):
    return EvalStore(store.path)


def test_promote_takes_the_corrected_answer_and_cited_sources_as_reference(store, evals):
    turn_id = store.record(request(), result(sources=[dict(SOURCE), {**SOURCE, "n": 2, "page_start": 20}]), RUNTIME)
    case = evals.promote(store.get(turn_id))
    assert case["question"] == "병사 봉급은?" and case["reference_answer"].startswith("병장 봉급")
    assert case["reference_sources"] == [{"title": "2022년 국방백서", "edition": "전체", "page_start": 375, "page_end": 375}]  # 인용한 것만
    store.feedback(turn_id, -1, "", "고친 답 676,100원 [1].")
    again = evals.promote(store.get(turn_id))
    assert again["id"] == case["id"] and again["reference_answer"] == "고친 답 676,100원 [1]." and len(evals.cases()) == 1
    failed = store.record(request(), None, RUNTIME, error="실패")
    with pytest.raises(ValueError):
        evals.promote(store.get(failed))                           # 기준으로 삼을 답이 없다
    assert evals.delete_case(case["id"]) and evals.cases() == []


def test_run_answers_every_case_and_summarises_against_the_reference(store, evals):
    first = evals.promote(store.get(store.record(request(), result(), RUNTIME)))
    second = evals.promote(store.get(store.record(request(question="국방비는?"), result("국방비는 54조 6,112억 원이다 [1].", question="국방비는?"), RUNTIME)))

    def answer(case):
        if case["id"] == second["id"]:
            raise RuntimeError("model down password=hunter2")
        return result(), RUNTIME

    run_id = evals.create_run("모델 교체 후")
    eval_cases.run_cases(evals, run_id, evals.cases(), answer)
    run = evals.run(run_id)
    assert run["status"] == "complete" and run["name"] == "모델 교체 후" and run["runtime"]["chat_model"] == "qwen3:14b"
    assert run["summary"] == {"total": 2, "answered": 1, "not_found": 0, "error": 1, "check": 1, "refuse_total": 0, "refused": 0,
                              "number_recall": 1.0, "source_recall": 1.0, "average_seconds": 10.0}
    by_case = {r["case_id"]: r for r in run["results"]}
    assert by_case[first["id"]]["verdict"] == "ok" and by_case[first["id"]]["answer"].startswith("병장 봉급")
    assert by_case[first["id"]]["reference_answer"] == first["reference_answer"]
    assert by_case[second["id"]]["status"] == "error" and "hunter2" not in json.dumps(run, ensure_ascii=False)
    assert [r["id"] for r in evals.runs()] == [run_id] and "results" not in evals.runs()[0]
    assert store.list()["total"] == 2                               # 재실행은 대화 기록에 섞이지 않는다
    assert evals.delete_run(run_id) and evals.runs() == []


def test_run_left_running_by_a_restart_is_shown_as_interrupted(evals):
    run_id = evals.create_run("중단")
    assert evals.run(run_id)["status"] == "running"
    eval_cases.ACTIVE.discard(run_id)                               # 서버가 다시 떴다
    assert evals.run(run_id)["status"] == "interrupted" and evals.runs()[0]["status"] == "interrupted"


# ---- 웹 API -------------------------------------------------------------

def test_feedback_api_saves_and_validates(stub, isolated_chat_history):
    client = stub(StubEngine())
    turn_id = client.post("/api/ask", json={"question": "병력 규모는?"}).json()["history_id"]
    r = client.put(f"/api/history/{turn_id}/feedback", json={"rating": "down", "note": "수치 누락", "corrected_answer": "고친 답"})
    assert r.status_code == 200 and r.json()["rating"] == -1 and r.json()["corrected_answer"] == "고친 답"
    assert client.get("/api/history", params={"rating": "down"}).json()["total"] == 1
    assert client.put(f"/api/history/{turn_id}/feedback", json={"rating": None}).json()["rating"] is None
    assert client.put(f"/api/history/{turn_id}/feedback", json={"rating": "great"}).status_code == 422
    assert client.put("/api/history/nope/feedback", json={"rating": "up"}).status_code == 404
    assert client.get("/api/history/export", params={"format": "training", "approved": "true"}).text == ""


def wait_for_run(client, run_id):
    for _ in range(100):
        run = client.get(f"/api/eval/runs/{run_id}").json()
        if run["status"] != "running":
            return run
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def test_eval_api_promotes_reruns_and_reports(stub, isolated_chat_history):
    eng = StubEngine()
    client = stub(eng)
    assert client.post("/api/eval/runs", json={"name": "빈 평가셋"}).status_code == 400
    turn_id = client.post("/api/ask", json={"question": "병력 규모는?"}).json()["history_id"]
    assert client.post("/api/eval/cases", json={"turn_id": "nope"}).status_code == 404
    assert client.post("/api/eval/cases", json={"turn_id": turn_id}).status_code == 400    # 근거 없는 답은 기준이 못 된다
    client.put(f"/api/history/{turn_id}/feedback", json={"rating": "down", "corrected_answer": "병력은 20만여 명이다."})
    case = client.post("/api/eval/cases", json={"turn_id": turn_id}).json()
    assert case["question"] == "병력 규모는?" and client.get("/api/eval/cases").json()[0]["id"] == case["id"]
    assert client.get(f"/api/history/{turn_id}").json()["eval_case_id"] == case["id"]
    started = client.post("/api/eval/runs", json={"name": "첫 실행"})
    assert started.status_code == 200
    run = wait_for_run(client, started.json()["id"])
    assert run["status"] == "complete" and run["summary"]["total"] == 1 and run["results"][0]["answer"] == "답"
    assert eng.calls[-1]["question"] == "병력 규모는?" and isolated_chat_history.list()["total"] == 1
    assert client.get("/api/eval/runs").json()[0]["name"] == "첫 실행"
    assert client.delete(f"/api/eval/runs/{run['id']}").json() == {"ok": True}
    assert client.delete(f"/api/eval/cases/{case['id']}").json() == {"ok": True}
    assert client.delete(f"/api/eval/cases/{case['id']}").status_code == 404

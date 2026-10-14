"""대화 기록 보존: 저장·조회·검색·삭제·통계, 재학습용 내보내기, 질의응답 API 연동."""
from __future__ import annotations

import json

import pytest

import chat_history
from chat_history import ChatHistoryStore
from test_report_answer import StubEngine, frames, stub  # noqa: F401  (stub 은 fixture)

SOURCE = {"n": 1, "chunk_id": "c1", "title": "2022년 국방백서", "edition": "전체", "year": 2022, "page_start": 375, "page_end": 375,
          "section_path": "부록", "content_type": "table", "score": 0.9, "text": "2022년 | 676,100", "label": "[1] 2022년 국방백서 전체 | p.375 | 표",
          "source_url": "https://source/2022", "figure_id": "", "image_url": ""}


def result(answer="병장 봉급은 676,100원이다 [1].", **over):
    return {"question": "병사 봉급은?", "answer": answer, "sources": [dict(SOURCE)], "cited": [1], "model": "qwen3:14b",
            "used_images": [], "unverified": ["676,100원"], "weak_citations": [], "unreadable_sources": 0, "truncated": False,
            "max_tokens": 2500, "trend": False, "style": "report", "timing": {"search": 0.4, "generate": 9.6}, "reranker": "", **over}


def request(**over):
    return {"question": "병사 봉급은?", "year": None, "style": "report", "k": 8, "session_id": "s1", **over}


RUNTIME = {"chat": {"provider": "ollama", "model": "qwen3:14b", "endpoint": "http://x/v1", "api_key": "SECRET"},
           "embedding": {"provider": "ollama", "model": "qwen3-embedding:4b", "api_key": "SECRET"},
           "vision": {"provider": "ollama", "model": "qwen3-vl:8b"}, "rerank": False, "database": "/db/version-1",
           "context_chars": 1000, "max_tokens": 2500, "k": 8}


@pytest.fixture
def store(tmp_path):
    return ChatHistoryStore(tmp_path / "h.db")


def test_record_round_trip_keeps_what_training_and_analysis_need(store):
    turn_id = store.record(request(), result(), RUNTIME)
    saved = store.get(turn_id)
    assert saved["question"] == "병사 봉급은?" and saved["answer"].startswith("병장 봉급") and saved["status"] == "answered"
    assert saved["session_id"] == "s1" and saved["created_at"].endswith("+00:00")
    assert saved["sources"][0]["text"] == "2022년 | 676,100" and saved["cited"] == [1] and saved["unverified"] == ["676,100원"]
    assert saved["runtime"] == {"chat_model": "qwen3:14b", "chat_provider": "ollama", "vision_model": "qwen3-vl:8b",
                                "embedding_model": "qwen3-embedding:4b", "reranker": "", "database": "/db/version-1",
                                "context_chars": 1000, "max_tokens": 2500, "k": 8}
    assert "SECRET" not in json.dumps(saved) and "image_url" not in saved["sources"][0]
    assert store.get("missing") is None


def test_status_tells_answered_not_found_and_error(store):
    from rag_answer import NOT_FOUND
    ids = [store.record(request(), result(), RUNTIME),
           store.record(request(), result(NOT_FOUND, sources=[], cited=[]), RUNTIME),
           store.record(request(), None, RUNTIME, error="답변 생성에 실패했습니다.")]
    assert [store.get(i)["status"] for i in ids] == ["answered", "not_found", "error"]
    assert store.get(ids[2])["error"] == "답변 생성에 실패했습니다." and store.get(ids[2])["answer"] == ""


def test_list_is_newest_first_and_filters_by_text_and_status(store):
    first = store.record(request(question="북한 특수작전군 병력은?"), result(question="북한 특수작전군 병력은?"), RUNTIME)
    second = store.record(request(), result(), RUNTIME)
    failed = store.record(request(question="국방비는?"), None, RUNTIME, error="실패")
    page = store.list()
    assert page["total"] == 3 and [t["id"] for t in page["items"]] == [failed, second, first]
    assert "sources" not in page["items"][0] and page["items"][1]["n_sources"] == 1 and page["items"][1]["n_unverified"] == 1
    assert [t["id"] for t in store.list(query="특수작전")["items"]] == [first]
    assert [t["id"] for t in store.list(query="676,100")["items"]] == [second, first]     # 답변 글도 찾는다
    assert [t["id"] for t in store.list(status="error")["items"]] == [failed]
    assert [t["id"] for t in store.list(limit=1, offset=1)["items"]] == [second] and store.list(limit=1, offset=1)["total"] == 3
    assert store.list(query="100%_")["total"] == 0                                         # LIKE 기호는 글자로 다룬다


def test_delete_removes_one_turn(store):
    keep, drop = store.record(request(), result(), RUNTIME), store.record(request(), result(), RUNTIME)
    assert store.delete(drop) is True and store.delete(drop) is False
    assert [t["id"] for t in store.list()["items"]] == [keep]


def test_stats_summarise_outcomes_and_flags(store):
    from rag_answer import NOT_FOUND
    store.record(request(), result(), RUNTIME)
    store.record(request(session_id="s2"), result(truncated=True, unverified=[]), RUNTIME)
    store.record(request(), result(NOT_FOUND, sources=[], cited=[], unverified=[]), RUNTIME)
    store.record(request(), None, RUNTIME, error="실패")
    stats = store.stats()
    assert stats["total"] == 4 and stats["by_status"] == {"answered": 2, "not_found": 1, "error": 1}
    assert stats["sessions"] == 2 and stats["with_unverified_numbers"] == 1 and stats["truncated"] == 1
    assert stats["by_model"] == {"qwen3:14b": 3} and stats["average_seconds"] == 10.0
    assert len(stats["by_day"]) == 1 and stats["by_day"][0]["count"] == 4


def test_export_records_and_training_messages(store):
    from rag_answer import NOT_FOUND, system_prompt
    answered = store.record(request(), result(), RUNTIME)
    store.record(request(), result(NOT_FOUND, sources=[], cited=[]), RUNTIME)
    store.record(request(), None, RUNTIME, error="실패")
    records = [json.loads(line) for line in store.export("records")]
    assert len(records) == 3 and records[0]["id"] == answered and records[0]["sources"][0]["chunk_id"] == "c1"   # 시간순
    training = [json.loads(line) for line in store.export("training")]
    assert len(training) == 1                                           # 답을 낸 기록만 학습 자료가 된다
    messages = training[0]["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant"] and messages[0]["content"] == system_prompt("report")
    assert messages[1]["content"] == "[근거]\n[1] 2022년 국방백서 전체 | p.375 | 표\n2022년 | 676,100\n\n[질문]\n병사 봉급은?"
    assert messages[2]["content"] == "병장 봉급은 676,100원이다 [1]." and training[0]["id"] == answered
    with pytest.raises(ValueError):
        list(store.export("csv"))


def test_recording_can_be_turned_off(store, monkeypatch):
    monkeypatch.setenv("CHAT_HISTORY", "off")
    assert store.record(request(), result(), RUNTIME) == "" and store.list()["total"] == 0


# ---- 웹 API -------------------------------------------------------------

DONE = {"event": "done", **result()}


def test_ask_is_recorded_and_returns_its_history_id(stub, isolated_chat_history):
    client = stub(StubEngine())
    body = client.post("/api/ask", json={"question": "병력 규모는?", "session_id": "tab-1"}).json()
    saved = isolated_chat_history.get(body["history_id"])
    assert saved["question"] == "병력 규모는?" and saved["answer"] == "답" and saved["session_id"] == "tab-1"
    assert saved["runtime"]["chat_model"] == "qwen3:14b"


def test_stream_is_recorded_once_at_done_and_failures_are_recorded_without_details(stub, isolated_chat_history):
    client = stub(StubEngine([{"event": "sources", "sources": [dict(SOURCE)], "model": "qwen3:14b"}, {"event": "delta", "text": "병장"}, DONE]))
    got = frames(client.post("/api/ask/stream", json={"question": "병사 봉급은?"}).text)
    saved = isolated_chat_history.get(got[-1][1]["history_id"])
    assert isolated_chat_history.list()["total"] == 1 and saved["cited"] == [1] and saved["sources"][0]["text"] == "2022년 | 676,100"
    failing = stub(StubEngine([{"event": "sources", "sources": [], "model": "m"}], error=RuntimeError("db password=hunter2")))
    failing.post("/api/ask/stream", json={"question": "병력 규모는?"})
    items = isolated_chat_history.list()["items"]
    assert len(items) == 2 and items[0]["status"] == "error"
    assert "hunter2" not in json.dumps(isolated_chat_history.get(items[0]["id"]), ensure_ascii=False)


def test_a_broken_history_store_does_not_break_answers(stub, monkeypatch):
    class Broken:
        def record(self, *a, **k): raise OSError("disk full")
    monkeypatch.setattr(chat_history, "store", Broken())
    r = stub(StubEngine()).post("/api/ask", json={"question": "병력 규모는?"})
    assert r.status_code == 200 and r.json()["answer"] == "답" and r.json()["history_id"] == ""


def test_history_api_lists_shows_exports_and_deletes(stub, isolated_chat_history):
    client = stub(StubEngine())
    turn_id = isolated_chat_history.record(request(), result(), RUNTIME)
    listing = client.get("/api/history", params={"q": "봉급"}).json()
    assert listing["total"] == 1 and listing["items"][0]["id"] == turn_id
    assert client.get(f"/api/history/{turn_id}").json()["sources"][0]["chunk_id"] == "c1"
    assert client.get("/api/history/stats").json()["total"] == 1
    exported = client.get("/api/history/export", params={"format": "training"})
    assert exported.headers["content-type"].startswith("application/x-ndjson") and "attachment" in exported.headers["content-disposition"]
    assert json.loads(exported.text.splitlines()[0])["messages"][2]["role"] == "assistant"
    assert client.get("/api/history/export", params={"format": "csv"}).status_code == 422
    assert client.get("/api/history", params={"limit": 1000}).status_code == 422
    assert client.delete(f"/api/history/{turn_id}").json() == {"ok": True}
    assert client.get(f"/api/history/{turn_id}").status_code == 404 and client.delete(f"/api/history/{turn_id}").status_code == 404


def test_history_api_requires_the_token_when_configured(stub, monkeypatch):
    client = stub(StubEngine())
    monkeypatch.setenv("APP_API_TOKEN", "t" * 32)
    assert client.get("/api/history").status_code == 401 and client.get("/api/history/export").status_code == 401
    assert client.get("/api/history", headers={"Authorization": "Bearer " + "t" * 32}).status_code == 200


def test_session_id_is_validated(stub):
    client = stub(StubEngine())
    assert client.post("/api/ask", json={"question": "병력 규모는?", "session_id": "bad id!"}).status_code == 422


def test_old_databases_gain_the_askers_rating_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript(chat_history.SCHEMA_V1)
        for version in range(2, 5):
            for statement in chat_history.MIGRATIONS[version]:
                db.execute(statement)
        db.execute("PRAGMA user_version=4")
        db.execute("INSERT INTO turns (id, created_at, session_id, question, status, answer, record, rating) "
                   "VALUES ('t1', '2026-10-01T00:00:00+00:00', '', '질문', 'answered', '답', '{\"sources\": []}', 1)")
    turn = chat_history.ChatHistoryStore(path).get("t1")
    assert (turn["rating"], turn["user_rating"], turn["user_note"]) == (1, None, "")

"""보고서 형식 답변과 실시간 출력: 프롬프트, 답변 조립, 모델 응답 스트림 해석, SSE 엔드포인트."""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

import ai_transport
import app as app_mod
import ask_api
import rag_answer
from performance import UsageMetrics
from rag_settings import RagSettings, runtime_values


def hit(n, text="북한 특수작전군 병력은 20만여 명으로 평가된다.", **over):
    return {"chunk_id": f"c{n}", "title": "2022년 국방백서", "edition": "", "year": 2022, "page_start": 20 + n,
            "page_end": 20 + n, "section_path": "제1장", "content_type": "text", "text": text, "score": 0.9,
            "document_id": f"d{n}", **over}


class FakeRetriever:
    def __init__(self, hits):
        self.hits, self.calls = hits, []

    def search(self, question, **kwargs):
        self.calls.append(kwargs)
        return self.hits[: kwargs.get("k", 6)]


def test_spare_hits_replace_garbled_ones_up_to_k(monkeypatch):
    import ai_transport as transport
    monkeypatch.setattr(transport, "chat", lambda *a, **k: {"choices": [{"message": {"content": "답 [1]"}}]})
    garbled = "o䄳㺔㾻䌇㵽䁇䅤㿎㪁o䅤䀶䋧o䅤䃔㯡㫠㼂㷍䁼䁌㩁㻛䌝"
    eng = engine([hit(1, garbled), hit(2, garbled)] + [hit(n) for n in range(3, 12)])
    res = eng.answer("병력 규모는?", k=4, runtime=runtime(), style="report")
    assert len(res["sources"]) == 4 and res["unreadable_sources"] == 2
    assert [s["chunk_id"] for s in res["sources"]] == ["c3", "c4", "c5", "c6"]
    assert eng.retriever.calls[0]["k"] == 4 + RagSettings().spare_hits


def engine(hits=None):
    eng = rag_answer.AnswerEngine.__new__(rag_answer.AnswerEngine)
    eng.client = type("Client", (), {"metrics": UsageMetrics()})()
    eng.retriever = FakeRetriever([hit(1), hit(2, "전차 4,300여 대를 보유한다.")] if hits is None else hits)
    return eng


def runtime(**over):
    route = {"provider": "ollama", "model": "qwen3:14b", "endpoint": "http://127.0.0.1:11436/v1", "api_key": ""}
    return {"chat": route, "vision": {**route, "model": "qwen3-vl:8b"}, "rerank": False,
            "context_chars": 700, "max_tokens": 1500, **over}


# ---- 프롬프트 -----------------------------------------------------------

def test_brief_prompt_is_unchanged_and_report_prompt_keeps_grounding_rules():
    assert rag_answer.system_prompt("brief") == rag_answer.SYSTEM_PROMPT
    report = rag_answer.system_prompt("report")
    assert report != rag_answer.SYSTEM_PROMPT
    for rule in ["[근거]에 있는 내용만", rag_answer.NOT_FOUND, "[1], [2]처럼", "근거에 적힌 그대로"]:
        assert rule in report                      # 형식이 바뀌어도 근거 규칙은 그대로다
    for part in ["마크다운", "## ", "핵심 요약", "표", "참고 및 한계", "분량을 채우"]:
        assert part in report
    with pytest.raises(ValueError):
        rag_answer.system_prompt("essay")


def test_style_selects_prompt_and_token_budget(monkeypatch):
    seen = []

    def fake_chat(route, messages, max_tokens, metrics, operation="chat"):
        seen.append((messages[0]["content"], max_tokens))
        return {"choices": [{"message": {"content": "## 제목\n\n**핵심 요약** 20만여 명이다. [1]"}}]}

    monkeypatch.setattr(ai_transport, "chat", fake_chat)
    eng = engine()
    brief = eng.answer("병력 규모는?", runtime=runtime(), style="brief")
    report = eng.answer("병력 규모는?", runtime=runtime(max_tokens=2500), style="report")
    assert seen[0] == (rag_answer.SYSTEM_PROMPT, 1500)
    assert seen[1] == (rag_answer.system_prompt("report"), 2500)
    assert brief["style"] == "brief" and report["style"] == "report" and report["cited"] == [1]
    assert eng.answer("병력 규모는?", runtime=runtime())["style"] == "brief"      # 기본값은 기존 동작


# ---- 실시간 출력 --------------------------------------------------------

def test_think_filter_hides_reasoning_across_chunk_boundaries():
    f = rag_answer.ThinkFilter()
    out = "".join(f.feed(p) for p in ["<thi", "nk>속으로 생각", "한다</th", "ink>\n\n## 제", "목 <b", "r> 끝"]) + f.flush()
    assert out == "## 제목 <br> 끝"
    f = rag_answer.ThinkFilter()
    assert "".join(f.feed(p) for p in ["답 1 < 2", " 이다"]) + f.flush() == "답 1 < 2 이다"
    f = rag_answer.ThinkFilter()
    assert "".join(f.feed(p) for p in ["<think>끝나지 않은 생각"]) + f.flush() == ""


def test_stream_yields_sources_then_text_then_the_same_result_as_answer(monkeypatch):
    pieces = ["<think>생각</think>", "## 병력 규모\n\n", "**핵심 요약** 20만여 명이다. [1]\n\n", "| 구분 | 값 |\n|---|---|\n| 병력 | 20만여 명 [1] |"]
    monkeypatch.setattr(ai_transport, "chat_stream", lambda route, messages, max_tokens, metrics, operation="chat", outcome=None: iter(pieces))
    monkeypatch.setattr(ai_transport, "chat", lambda *a, **k: {"choices": [{"message": {"content": "".join(pieces)}}]})
    events = list(engine().answer_stream("병력 규모는?", runtime=runtime(), style="report"))
    kinds = [e["event"] for e in events]
    assert kinds[0] == "sources" and kinds[-1] == "done" and set(kinds[1:-1]) == {"delta"}
    assert [s["n"] for s in events[0]["sources"]] == [1, 2] and events[0]["model"] == "qwen3:14b"
    streamed = "".join(e["text"] for e in events[1:-1])
    done = events[-1]
    assert "생각" not in streamed and streamed == done["answer"]
    whole = engine().answer("병력 규모는?", runtime=runtime(), style="report")
    for key in ("answer", "cited", "unverified", "model", "style", "used_images"):
        assert done[key] == whole[key]
    assert done["cited"] == [1] and done["unverified"] == []


def test_stream_without_hits_answers_not_found_without_calling_the_model(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("모델을 부르면 안 된다")

    monkeypatch.setattr(ai_transport, "chat_stream", boom)
    events = list(engine(hits=[]).answer_stream("없는 내용?", runtime=runtime(), style="report"))
    assert [e["event"] for e in events] == ["sources", "done"]
    assert events[-1]["answer"] == rag_answer.NOT_FOUND and events[-1]["sources"] == []


# ---- 모델 응답 스트림 해석 ----------------------------------------------

def fake_stream(monkeypatch, lines, captured):
    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def iter_lines(self):
            return iter(lines)

    @contextmanager
    def stream(method, url, **kwargs):
        captured.update(url=url, body=kwargs["json"], headers=kwargs["headers"])
        yield Response()

    monkeypatch.setattr(ai_transport.httpx, "stream", stream)
    monkeypatch.setattr(ai_transport, "require_gpu", lambda route: None)
    monkeypatch.setattr(ai_transport, "ensure_ollama_gpu", lambda route: None)


def test_ollama_stream_is_parsed_and_usage_recorded(monkeypatch):
    captured, metrics = {}, UsageMetrics()
    fake_stream(monkeypatch, [json.dumps({"message": {"content": "가"}}), "", json.dumps({"message": {"content": "나"}}),
                              json.dumps({"message": {"content": ""}, "done": True, "prompt_eval_count": 10, "eval_count": 2})], captured)
    route = {"provider": "ollama", "model": "qwen3:14b", "endpoint": "http://127.0.0.1:11436/v1", "api_key": ""}
    assert list(ai_transport.chat_stream(route, [{"role": "user", "content": "q"}], 100, metrics)) == ["가", "나"]
    assert captured["url"].endswith("/api/chat") and captured["body"]["stream"] is True
    assert captured["body"]["options"]["num_predict"] == 100
    event = metrics.events[-1]
    assert event["status"] == "ok" and event["usage"] == {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}


def test_openai_stream_is_parsed_and_key_sent(monkeypatch):
    captured, metrics = {}, UsageMetrics()
    chunk = lambda text: "data: " + json.dumps({"choices": [{"delta": {"content": text}}]})
    fake_stream(monkeypatch, [chunk("가"), "", ": keep-alive", chunk("나"), "data: " + json.dumps({"choices": [{"delta": {}}]}),
                              "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}}),
                              "data: [DONE]", chunk("무시")], captured)
    route = {"provider": "api", "model": "remote", "endpoint": "https://api.example/v1", "api_key": "KEY"}
    assert list(ai_transport.chat_stream(route, [{"role": "user", "content": "q"}], 100, metrics)) == ["가", "나"]
    assert captured["url"] == "https://api.example/v1/chat/completions" and captured["body"]["stream"] is True
    assert captured["headers"] == {"Authorization": "Bearer KEY"}
    assert metrics.events[-1]["usage"]["total_tokens"] == 9


def test_failed_stream_is_recorded_and_raised(monkeypatch):
    metrics = UsageMetrics()

    @contextmanager
    def stream(method, url, **kwargs):
        raise ai_transport.httpx.ConnectError("refused")
        yield

    monkeypatch.setattr(ai_transport.httpx, "stream", stream)
    monkeypatch.setattr(ai_transport, "require_gpu", lambda route: None)
    route = {"provider": "api", "model": "remote", "endpoint": "https://api.example/v1", "api_key": ""}
    with pytest.raises(ai_transport.httpx.HTTPError):
        list(ai_transport.chat_stream(route, [{"role": "user", "content": "q"}], 100, metrics))
    assert metrics.events[-1]["status"] == "failed"


# ---- 웹 API -------------------------------------------------------------

class StubEngine:
    def __init__(self, events=None, error=None):
        self.events, self.error, self.calls = events or [], error, []

    def answer_stream(self, question, k, year, use_vlm, runtime, style):
        self.calls.append({"question": question, "k": k, "style": style, "max_tokens": runtime["max_tokens"]})
        yield from self.events
        if self.error:
            raise self.error

    def answer(self, question, k, year, use_vlm, runtime, style="brief"):
        self.calls.append({"question": question, "k": k, "style": style, "max_tokens": runtime["max_tokens"]})
        return {"answer": "답", "sources": [], "cited": [], "model": "m", "used_images": [], "unverified": [],
                "timing": {"search": 0, "generate": 0}, "style": style}


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    holder = {}

    def install(engine):
        holder["engine"] = engine
        route = {"provider": "ollama", "model": "qwen3:14b", "endpoint": "http://x/v1", "api_key": ""}
        monkeypatch.setattr(ask_api, "_ask_runtime", lambda style: (engine, {"chat": route, "vision": route, "rerank": False,
                            **runtime_values(RagSettings(), style, local=True)}))
        return TestClient(app_mod.app)

    return install


def frames(text):
    out = []
    for block in text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((fields["event"], json.loads(fields["data"])))
    return out


def test_stream_endpoint_emits_sse_frames_and_figure_urls(stub):
    source = {"n": 1, "figure_id": "abcdef1234567890abcd", "title": "t"}
    eng = StubEngine([{"event": "sources", "sources": [source], "model": "qwen3:14b"},
                      {"event": "delta", "text": "## 제목\n"}, {"event": "delta", "text": "본문 [1]"},
                      {"event": "done", "answer": "## 제목\n본문 [1]", "sources": [dict(source)], "cited": [1]}])
    r = stub(eng).post("/api/ask/stream", json={"question": "병력 규모는?", "k": 8, "style": "report"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    got = frames(r.text)
    assert [name for name, _ in got] == ["sources", "delta", "delta", "done"]
    assert got[0][1]["sources"][0]["image_url"] == "/api/figures/abcdef1234567890abcd"
    assert got[1][1]["text"] == "## 제목\n"                       # 줄바꿈이 프레임을 깨지 않는다
    assert got[3][1]["sources"][0]["image_url"] and got[3][1]["reranker"] == ""
    assert eng.calls == [{"question": "병력 규모는?", "k": 8, "style": "report", "max_tokens": RagSettings().report_max_tokens}]


def test_stream_endpoint_reports_failures_without_leaking_details(stub):
    eng = StubEngine([{"event": "sources", "sources": [], "model": "m"}], error=RuntimeError("db password=hunter2"))
    r = stub(eng).post("/api/ask/stream", json={"question": "병력 규모는?"})
    got = frames(r.text)
    assert got[-1][0] == "error" and "hunter2" not in r.text and got[-1][1]["detail"]


def test_style_defaults_to_report_and_is_validated(stub):
    eng = StubEngine()
    client = stub(eng)
    assert client.post("/api/ask", json={"question": "병력 규모는?"}).json()["style"] == "report"
    assert client.post("/api/ask", json={"question": "병력 규모는?", "style": "brief"}).json()["style"] == "brief"
    assert [(c["k"], c["max_tokens"]) for c in eng.calls] == [(8, 2500), (6, 1500)]   # 형식별 기본값
    assert client.post("/api/ask", json={"question": "병력 규모는?", "style": "essay"}).status_code == 422
    assert client.post("/api/ask/stream", json={"question": "병력 규모는?", "style": "essay"}).status_code == 422

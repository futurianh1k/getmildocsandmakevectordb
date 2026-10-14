"""RAG 조정값(관리자 설정): 기본값, 검증, 저장, 답변 엔진 반영, 길이 상한에서 끊긴 답변 표시, 웹 API."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import ai_transport
import app as app_mod
import ask_api
import rag_answer
import rag_settings
from performance import UsageMetrics
from rag_settings import RagSettings, RagSettingsStore
from test_report_answer import StubEngine, engine, fake_stream, hit, runtime


# ---- 기본값과 검증 ------------------------------------------------------

def test_defaults_keep_the_previous_fixed_values():
    s = RagSettings()
    assert (s.report_max_tokens, s.brief_max_tokens, s.report_k, s.brief_k) == (2500, 1500, 8, 6)
    # 로컬·보고서는 1,000 → 600(2026-10-14): 실측 토큰 비율로 보면 1,000자는 8,192토큰 문맥을 넘어 지시문이 잘렸다.
    assert (s.context_chars_api, s.context_chars_local_report, s.context_chars_local_brief) == (1100, 600, 700)
    assert (s.search_candidates, s.rerank_top, s.spare_hits) == (40, 20, 6)
    assert (s.trend_pool, s.trend_per_document, s.trend_min_sources) == (20, 2, 8)
    assert s.figure_images is True and s.figure_score_min == 0.95


@pytest.mark.parametrize("values", [
    {"report_max_tokens": 10}, {"report_max_tokens": 10**6}, {"report_k": 0}, {"figure_score_min": 1.5},
    {"rerank_top": 50, "search_candidates": 40},          # 재정렬 대상이 후보보다 많을 수 없다
    {"report_k": 18, "spare_hits": 6, "rerank_top": 20},  # 재정렬 뒤에 근거 수만큼 남지 않는다
    {"trend_pool": 30, "rerank_top": 20},
    {"trend_pool": 5, "trend_min_sources": 8},            # 후보가 최소 근거 수보다 적다
    {"unknown_field": 1},
])
def test_invalid_values_are_rejected(values):
    with pytest.raises(ValidationError):
        RagSettings(**values)


def test_runtime_values_follow_style_and_model_location():
    s = RagSettings(report_max_tokens=4000, report_k=10, context_chars_local_report=800)
    report = rag_settings.runtime_values(s, "report", local=True)
    assert (report["max_tokens"], report["k"], report["context_chars"]) == (4000, 10, 800)
    assert report["tuning"] is s
    assert rag_settings.runtime_values(s, "brief", local=True)["context_chars"] == 700
    assert rag_settings.runtime_values(s, "report", local=False)["context_chars"] == 1100


def test_budget_flags_settings_that_overflow_the_local_context():
    prompt_chars = {"report": 1500, "brief": 800}
    fits = rag_settings.budget(RagSettings(), local=True, context_tokens=8192, prompt_chars=prompt_chars)
    assert [row["style"] for row in fits] == ["report", "brief"] and all(row["fits"] for row in fits)
    over = rag_settings.budget(RagSettings(report_max_tokens=6000), local=True, context_tokens=8192, prompt_chars=prompt_chars)
    assert over[0]["fits"] is False and over[1]["fits"] is True
    assert over[0]["prompt_tokens"] + 6000 > 8192
    # 문맥 크기를 모르는 API 모델은 판정하지 않는다.
    assert all(row["fits"] is None for row in
               rag_settings.budget(RagSettings(report_max_tokens=6000), local=False, context_tokens=None, prompt_chars=prompt_chars))


def test_field_specs_describe_every_setting_for_the_form():
    specs = rag_settings.field_specs()
    assert [f["name"] for f in specs] == list(RagSettings.model_fields)
    by_name = {f["name"]: f for f in specs}
    assert by_name["report_max_tokens"] == {**by_name["report_max_tokens"], "type": "integer", "minimum": 256,
                                            "maximum": 16000, "default": 2500}
    assert by_name["figure_images"]["type"] == "boolean"
    assert all(f["title"] and f["description"] and f["group"] for f in specs)


# ---- 저장 ---------------------------------------------------------------

def test_store_round_trip_reset_and_tolerates_a_broken_file(tmp_path, caplog):
    store = RagSettingsStore(tmp_path / "rag-settings.json")
    assert store.load() == RagSettings() and store.customized() is False
    store.save(RagSettings(report_max_tokens=4000))
    assert store.load().report_max_tokens == 4000 and store.customized() is True and store.problem() == ""
    assert json.loads(store.path.read_text())["report_max_tokens"] == 4000

    # 이전 버전이 남긴 모르는 항목은 무시하고, 아는 항목은 살린다.
    store.path.write_text(json.dumps({"report_max_tokens": 3000, "removed_option": 1}))
    assert store.load().report_max_tokens == 3000

    for broken in ["{not json", json.dumps({"report_max_tokens": 5})]:
        store.path.write_text(broken)
        caplog.clear()
        assert store.load() == RagSettings()        # 질의응답은 기본값으로 계속 동작한다
        assert store.problem()                      # 관리자 화면에 알릴 이유가 있다
        assert "rag-settings.json" in caplog.text   # 그러나 조용히 넘어가지 않는다

    store.reset()
    assert store.customized() is False and store.load() == RagSettings()
    store.reset()                                   # 파일이 없어도 오류가 아니다


# ---- 답변 엔진 반영 -----------------------------------------------------

def answered(monkeypatch, content="답 [1]", finish_reason="stop"):
    monkeypatch.setattr(ai_transport, "chat", lambda *a, **k: {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}]})


def test_search_uses_the_tuned_candidate_counts(monkeypatch):
    answered(monkeypatch)
    tuning = RagSettings(search_candidates=80, rerank_top=30, spare_hits=2)
    eng = engine([hit(n) for n in range(1, 12)])
    eng.answer("병력 규모는?", k=4, runtime=runtime(tuning=tuning), style="report")
    call = eng.retriever.calls[0]
    assert (call["k"], call["candidates"], call["rerank_top"]) == (4 + 2, 80, 30)


def test_trend_question_uses_the_tuned_pool(monkeypatch):
    answered(monkeypatch)
    tuning = RagSettings(trend_pool=12, trend_per_document=1, trend_min_sources=3)
    hits = [hit(n, document_id=f"d{n // 2}", year=2010 + n) for n in range(12)]   # 문서마다 2개씩
    eng = engine(hits)
    res = eng.answer("병사 봉급은 어떻게 변해왔나?", k=2, runtime=runtime(tuning=tuning), style="report")
    assert eng.retriever.calls[0]["k"] == 12
    assert len(res["sources"]) == 3 and len({s["chunk_id"] for s in res["sources"]}) == 3


def test_trend_question_prefers_and_lists_the_newest_editions_first(monkeypatch):
    """'최신판 우선'은 추이 질문에도 적용된다. 최신판 가산을 켠 채 고르고, [1]번이 가장 최근 판이다."""
    answered(monkeypatch)
    tuning = RagSettings(trend_pool=12, trend_per_document=1, trend_min_sources=3)
    # 검색 결과(점수순)에 연도가 섞여 있다. 리랭커를 쓰면 최신판 가산이 있어도 점수순이 연도순과 다를 수 있다.
    hits = [hit(n, document_id=f"d{year}", year=year) for n, year in enumerate([2018, 2026, 2014, 2022, 2024])]
    eng = engine(hits)
    res = eng.answer("병사 봉급은 어떻게 변해왔나?", k=2, runtime=runtime(tuning=tuning), style="report")
    assert eng.retriever.calls[0].get("prefer_recent", True) is True
    assert [s["year"] for s in res["sources"]] == [2026, 2018, 2014]      # 점수 상위 3개를 고른 뒤 최신판부터
    assert [s["n"] for s in res["sources"]] == [1, 2, 3]


def test_the_prompt_asks_for_the_newest_material_first():
    for style in ("brief", "report"):
        assert "최신 자료부터" in rag_answer.system_prompt(style)


def test_trend_question_reads_every_year_as_text_with_the_chat_model(monkeypatch, tmp_path):
    """추이 질문은 여러 판의 표를 함께 읽어야 한다. 1번 판의 표 이미지 한 장만 붙이면 답이 그 해에서 멈춘다."""
    seen = []

    def fake_chat(route, messages, max_tokens, metrics, operation="chat"):
        seen.append((route["model"], isinstance(messages[-1]["content"], str)))
        return {"choices": [{"message": {"content": "답 [1][2]"}}]}

    monkeypatch.setattr(ai_transport, "chat", fake_chat)
    image = tmp_path / "f.png"
    image.write_bytes(b"png")
    hits = [hit(n, document_id=f"d{n}", year=2014 + n, image_path=str(image), figure_id=f"{n}" * 20, content_type="table")
            for n in range(4)]
    res = engine(hits).answer("병사 봉급 인상 추이", runtime=runtime(), style="report")
    assert res["trend"] and res["used_images"] == [] and seen == [("qwen3:14b", True)]


def test_figure_images_can_be_turned_off(monkeypatch, tmp_path):
    seen = []

    def fake_chat(route, messages, max_tokens, metrics, operation="chat"):
        seen.append(route["model"])
        return {"choices": [{"message": {"content": "답 [1]"}}]}

    monkeypatch.setattr(ai_transport, "chat", fake_chat)
    image = tmp_path / "f.png"
    image.write_bytes(b"png")
    figure = hit(1, image_path=str(image), figure_id="a" * 20, content_type="figure")
    on = engine([figure]).answer("도표의 병력은?", runtime=runtime(), style="brief")
    off = engine([figure]).answer("도표의 병력은?", runtime=runtime(tuning=RagSettings(figure_images=False)), style="brief")
    assert on["used_images"] == [1] and off["used_images"] == []
    assert seen == ["qwen3-vl:8b", "qwen3:14b"]


def test_answer_cut_at_the_token_limit_is_marked(monkeypatch):
    answered(monkeypatch, finish_reason="length")
    assert engine().answer("병력 규모는?", runtime=runtime(), style="report")["truncated"] is True
    answered(monkeypatch)
    assert engine().answer("병력 규모는?", runtime=runtime(), style="report")["truncated"] is False


def test_streamed_answer_cut_at_the_token_limit_is_marked(monkeypatch):
    def cut(route, messages, max_tokens, metrics, operation="chat", outcome=None):
        yield "끊긴 답 [1]"
        outcome["truncated"] = True

    monkeypatch.setattr(ai_transport, "chat_stream", cut)
    done = list(engine().answer_stream("병력 규모는?", runtime=runtime(), style="report"))[-1]
    assert done["event"] == "done" and done["truncated"] is True


@pytest.mark.parametrize("provider,lines", [
    ("ollama", [json.dumps({"message": {"content": "가"}}),
                json.dumps({"message": {"content": ""}, "done": True, "done_reason": "length"})]),
    ("api", ["data: " + json.dumps({"choices": [{"delta": {"content": "가"}}]}),
             "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "length"}]}), "data: [DONE]"]),
])
def test_model_stream_reports_the_length_stop(monkeypatch, provider, lines):
    fake_stream(monkeypatch, lines, {})
    route = {"provider": provider, "model": "m", "endpoint": "http://127.0.0.1:11436/v1", "api_key": ""}
    outcome = {}
    assert list(ai_transport.chat_stream(route, [{"role": "user", "content": "q"}], 5, UsageMetrics(), outcome=outcome)) == ["가"]
    assert outcome == {"truncated": True}


# ---- 웹 API -------------------------------------------------------------

@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    monkeypatch.setattr(rag_settings, "store", RagSettingsStore(tmp_path / "rag-settings.json"))
    monkeypatch.setattr(ask_api, "_answer_models", lambda: {"local": True, "context_tokens": 8192, "chat_model": "qwen3:14b"})
    return TestClient(app_mod.app)


def test_settings_api_reads_saves_and_resets(client):
    view = client.get("/api/rag/settings").json()
    assert view["settings"] == view["defaults"] == RagSettings().model_dump() and view["customized"] is False
    assert view["fields"] and view["models"]["context_tokens"] == 8192 and view["problem"] == ""
    assert all(row["fits"] for row in view["budget"])

    saved = client.put("/api/rag/settings", json={**view["settings"], "report_max_tokens": 6000})
    assert saved.status_code == 200 and saved.json()["settings"]["report_max_tokens"] == 6000
    assert saved.json()["customized"] is True and saved.json()["budget"][0]["fits"] is False
    assert rag_settings.store.load().report_max_tokens == 6000
    assert client.get("/api/rag/settings").json()["settings"]["report_max_tokens"] == 6000

    reset = client.delete("/api/rag/settings")
    assert reset.status_code == 200 and reset.json()["settings"] == view["defaults"] and reset.json()["customized"] is False


def test_settings_api_rejects_invalid_values_and_keeps_the_saved_ones(client):
    defaults = RagSettings().model_dump()
    assert client.put("/api/rag/settings", json={**defaults, "report_max_tokens": 1}).status_code == 422
    r = client.put("/api/rag/settings", json={**defaults, "rerank_top": 100})
    assert r.status_code == 422 and "후보" in json.dumps(r.json(), ensure_ascii=False)
    assert client.put("/api/rag/settings", json={**defaults, "surprise": 1}).status_code == 422
    assert rag_settings.store.customized() is False


def test_settings_api_requires_the_token_when_configured(client, monkeypatch):
    monkeypatch.setenv("APP_API_TOKEN", "secret-token")
    assert client.get("/api/rag/settings").status_code == 401
    assert client.put("/api/rag/settings", json=RagSettings().model_dump()).status_code == 401
    assert client.get("/api/rag/settings", headers={"X-API-Token": "secret-token"}).status_code == 200


def test_ask_uses_saved_k_unless_the_request_names_one(client, monkeypatch):
    rag_settings.store.save(RagSettings(report_k=10, brief_k=3, report_max_tokens=4000))
    eng = StubEngine()
    route = {"provider": "ollama", "model": "qwen3:14b", "endpoint": "http://x/v1", "api_key": ""}
    monkeypatch.setattr(ask_api, "_ask_runtime", lambda style: (eng, {
        "chat": route, "vision": route, "rerank": False,
        **rag_settings.runtime_values(rag_settings.store.load(), style, local=True)}))
    client.post("/api/ask", json={"question": "병력 규모는?"})
    client.post("/api/ask", json={"question": "병력 규모는?", "style": "brief"})
    client.post("/api/ask", json={"question": "병력 규모는?", "k": 5})
    assert [(c["k"], c["max_tokens"]) for c in eng.calls] == [(10, 4000), (3, 1500), (5, 4000)]
    assert client.post("/api/ask", json={"question": "병력 규모는?", "k": 21}).status_code == 422

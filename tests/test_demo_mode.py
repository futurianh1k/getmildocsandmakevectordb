"""오프라인 데모 모드(demo_mode.py)와 합성데이터: 모델 서버 없이 질문 → 검색 → 발췌형 답변 → 근거 검증이 돈다."""
import importlib
import json

import pytest
from fastapi.testclient import TestClient

import demo_mode


def test_hash_embedding_is_stable_and_normalized():
    a, b = demo_mode.embed_one("병장 월 봉급"), demo_mode.embed_one("병장 월 봉급")
    assert a == b and len(a) == demo_mode.DIMENSION
    assert abs(sum(v * v for v in a) - 1.0) < 1e-6
    # 질문 지시문은 모든 질문에 같으므로 벡터에 영향을 주지 않는다
    assert demo_mode.embed_one("Instruct: 찾아라\nQuery: 병장 월 봉급") == a


def test_rerank_scores_share_of_question_terms():
    scores = demo_mode.rerank("병장 월 봉급은 얼마인가?", ["병장 월 봉급은 150만 원이다.", "예비군 훈련 시간", ""])
    assert scores[0] > 0.6 and scores[1] == 0.0 and scores[2] == 0.0
    assert demo_mode.rerank("무엇인가?", ["아무 문장"]) == [0.0]   # 내용어가 없는 질문


def _messages(question: str, sources: list[tuple[str, str]], report: bool = False) -> list[dict]:
    body = "\n\n".join(f"[{i}] {label}\n{text}" for i, (label, text) in enumerate(sources, 1))
    system = "### 참고 및 한계" if report else "짧게 답하라"
    return [{"role": "system", "content": system},
            {"role": "user", "content": f"[근거]\n{body}\n\n[질문]\n{question}"}]


def test_compose_cites_sentences_and_table_rows():
    sources = [("2026 백서 | p.2 | 본문", "2026년 병장 기준 월 봉급은 150.0만 원이다. 봉급은 매월 지급한다."),
               ("2026 백서 | p.2 | 표", "[표 4-1] 병장 월 봉급 변화\n연도 | 병장 월 봉급(만 원)\n2024 | 125.0\n2026 | 150.0"),
               ("2023 지침 | p.1 | 본문", "예비군 훈련은 하루 동안 실시한다.")]
    answer = demo_mode.compose(_messages("병장 월 봉급은 얼마인가?", sources))
    assert answer.startswith("2026년 병장 기준 월 봉급은 150.0만 원이다. [1]")
    assert "병장 월 봉급 변화 - 2024: 병장 월 봉급(만 원) 125.0. [2]" in answer
    assert "[3]" not in answer                         # 질문과 겹치지 않는 근거는 쓰지 않는다
    report = demo_mode.compose(_messages("병장 월 봉급은 얼마인가?", sources, report=True))
    assert report.startswith("## 병장 월 봉급은 얼마인가") and "### 참고 및 한계" in report and "합성데이터" in report


def test_compose_refuses_without_overlap():
    sources = [("백서", "2026년 국방비는 59.8조 원이다.")]
    assert demo_mode.compose(_messages("오늘 서울 날씨는?", sources)) == demo_mode.NOT_FOUND


def test_offline_routes_bypass_http(monkeypatch):
    import ai_transport
    from rag_index import FuriosaClient
    monkeypatch.setattr("httpx.post", lambda *a, **k: pytest.fail("오프라인 모드가 HTTP 를 부르면 안 된다"))
    route = demo_mode.CHAT_ROUTE
    msgs = _messages("봉급은?", [("백서", "병장 봉급은 150만 원이다.")])
    assert ai_transport.chat(route, msgs, 100, None)["choices"][0]["message"]["content"].endswith("[1]")
    monkeypatch.setattr(demo_mode.time, "sleep", lambda _s: None)
    outcome = {}
    assert "".join(ai_transport.chat_stream(route, msgs, 100, None, outcome=outcome)).endswith("[1]")
    assert outcome == {"truncated": False}
    client = FuriosaClient(embedding_endpoint=demo_mode.ENDPOINT, embedding_model="m", embedding_provider="offline")
    assert client.rerank("봉급", ["봉급", "훈련"], route=demo_mode.RERANK_ROUTE) == [1.0, 0.0]


@pytest.fixture(scope="module")
def demo_dir(tmp_path_factory):
    """합성데이터를 처음부터 만든다(스크립트 전체를 검사한다)."""
    out = tmp_path_factory.mktemp("demo")
    script = importlib.import_module("scripts.make_synthetic_data")
    script.main(["--out", str(out)])
    return out


def test_synthetic_data_builds_dataset_and_index(demo_dir):
    meta = json.loads((demo_dir / "vectordb" / "index_metadata.json").read_text(encoding="utf-8"))
    assert meta["status"] == "ready" and meta["embedding"]["provider"] == "offline" and meta["dataset_path"] == "dataset"
    chunks = [json.loads(line) for line in (demo_dir / "dataset" / "chunks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {c["title"] for c in chunks} >= {"[합성] 2026 국방백서", "[합성] 2023 예비전력 운영 지침"}
    assert all(c["title"].startswith("[합성]") for c in chunks)
    assert any(c["content_type"] == "table" for c in chunks)
    assert not any(str(demo_dir) in c.get("source_path", "") for c in chunks)   # 만든 PC 의 경로가 남지 않는다


def test_demo_mode_answers_through_the_web_api(demo_dir, monkeypatch):
    import ask_api
    monkeypatch.setenv("MND_DEMO", "1")
    for name, value in {"DEMO_DIR": demo_dir, "DATASET_DIR": demo_dir / "dataset", "DB_DIR": demo_dir / "vectordb"}.items():
        monkeypatch.setattr(demo_mode, name, value)
    monkeypatch.setattr(demo_mode.time, "sleep", lambda _s: None)
    ask_api.close()
    import app
    try:
        with TestClient(app.app) as c:
            status = c.get("/api/rag/status").json()
            assert status["demo"] and status["index_ready"] and 2026 in status["years"]
            r = c.post("/api/ask", json={"question": "병장 월 봉급은 얼마인가?", "style": "brief"}).json()
            assert "150.0만 원" in r["answer"] and r["sources"][0]["title"] == "[합성] 2026 국방백서"
            assert r["reranker"] == demo_mode.RERANK_ROUTE["model"]
            old = c.post("/api/ask", json={"question": "병장 월 봉급은 얼마인가?", "style": "brief", "year": 2022}).json()
            assert "67.6만 원" in old["answer"]                   # 발간 연도를 고르면 그 판에서 찾는다
            refused = c.post("/api/ask", json={"question": "오늘 서울 날씨는?", "style": "report"}).json()
            assert refused["answer"] == demo_mode.NOT_FOUND and not refused["sources"]
            stream = c.post("/api/ask/stream", json={"question": "예비군 동원훈련 시간은?", "style": "brief"}).text
            assert "28시간" in stream and "event: done" in stream
    finally:
        ask_api.close()

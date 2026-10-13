"""리랭커 선택: 사용 안 함 / API / 로컬. 설정 저장, 경로 결정, 요청 형식, 로컬 서버 계약."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import local_rerank_server as server
import model_control
import rag_index
from model_control import API_RERANK, LOCAL_RERANK
from performance import UsageMetrics
from test_model_control import host, manager


def gpu_control(monkeypatch, tmp_path, machine=None):
    machine = machine or host(24564, 24564)
    control = manager(monkeypatch, tmp_path, machine)
    return control, control.defaults(machine)["choices"]


# ---- 설정 ---------------------------------------------------------------

def test_catalog_offers_api_and_local_rerankers(monkeypatch):
    monkeypatch.delenv("LOCAL_RERANK_ENDPOINT", raising=False)
    entries = {e["id"]: e for e in model_control.base_catalog() if "rerank" in e["roles"]}
    assert set(entries) == {API_RERANK, LOCAL_RERANK}
    assert entries[API_RERANK]["provider"] == "api" and entries[API_RERANK]["model"].endswith("Reranker-8B")
    assert entries[LOCAL_RERANK]["provider"] == "transformers"
    assert entries[LOCAL_RERANK]["endpoint"] == "http://127.0.0.1:8410/v1"
    # 리랭커는 답변·임베딩 역할 목록에 섞이지 않는다
    assert all(e["roles"] == ["rerank"] for e in entries.values())


def test_default_is_off_and_legacy_boolean_settings_still_load(monkeypatch, tmp_path):
    control, choices = gpu_control(monkeypatch, tmp_path)
    assert control.settings()["rerank"] == "" and control.rerank_route() is None
    for stored, expected in [(True, API_RERANK), (False, ""), (None, "")]:
        control.path.write_text(json.dumps({"version": 1, "mode": "auto", "choices": choices, "rerank": stored}))
        assert control.settings()["rerank"] == expected


def test_auto_mode_accepts_either_reranker(monkeypatch, tmp_path):
    control, choices = gpu_control(monkeypatch, tmp_path)
    for choice, provider in [(LOCAL_RERANK, "transformers"), (API_RERANK, "api")]:
        assert control.save("auto", choices, choice)["rerank"] == choice
        route = control.rerank_route()
        assert route["provider"] == provider and route["id"] == choice
    assert control.rerank_route()["api_key"] == "TEST-SECRET"
    assert control.save("auto", choices, "")["rerank"] == "" and control.rerank_route() is None
    assert control.save("auto", choices, True)["rerank"] == API_RERANK      # 이전 화면이 보내던 불리언


def test_mode_restricts_reranker_location(monkeypatch, tmp_path):
    control, choices = gpu_control(monkeypatch, tmp_path)
    assert control.save("local", choices, LOCAL_RERANK)["rerank"] == LOCAL_RERANK
    with pytest.raises(ValueError, match="리랭"):
        control.save("local", choices, API_RERANK)
    api_choices = dict(model_control.API_DEFAULTS)
    assert control.save("api", api_choices, API_RERANK)["rerank"] == API_RERANK
    with pytest.raises(ValueError, match="리랭"):
        control.save("api", api_choices, LOCAL_RERANK)
    with pytest.raises(ValueError, match="리랭"):
        control.save("auto", choices, "ollama:text:qwen3:14b")               # 리랭커가 아닌 모델
    with pytest.raises(ValueError, match="리랭"):
        control.save("auto", choices, "nope:reranker")


def test_local_reranker_needs_a_gpu_and_falls_back_to_api_without_one(monkeypatch, tmp_path):
    control, _ = gpu_control(monkeypatch, tmp_path, host())
    with pytest.raises(ValueError, match="GPU"):
        control.save("auto", dict(model_control.API_DEFAULTS), LOCAL_RERANK)
    # GPU 장비에서 저장한 설정 파일을 GPU 없는 장비로 옮긴 경우: 다른 역할과 같이 API 로 돌린다
    control.path.write_text(json.dumps({"version": 1, "mode": "auto", "choices": dict(model_control.API_DEFAULTS),
                                        "rerank": LOCAL_RERANK}))
    assert control.rerank_route()["id"] == API_RERANK


def test_unready_reranker_is_reported_not_silently_skipped(monkeypatch, tmp_path):
    control, choices = gpu_control(monkeypatch, tmp_path)
    control.save("auto", choices, LOCAL_RERANK)
    next(e for e in control.catalog()["entries"] if e["id"] == LOCAL_RERANK)["ready"] = False
    with pytest.raises(ValueError, match="리랭커"):
        control.rerank_route()
    assert control.rerank_route(require_ready=False)["id"] == LOCAL_RERANK


def test_view_exposes_reranker_without_keys(monkeypatch, tmp_path):
    machine = {**host(24564, 24564), "cpu": {}}
    control, choices = gpu_control(monkeypatch, tmp_path, machine)
    control.save("auto", choices, API_RERANK)
    view = control.view()
    assert view["settings"]["rerank"] == API_RERANK and view["rerank"]["id"] == API_RERANK
    assert "TEST-SECRET" not in json.dumps(view)
    assert set(view["effective"]) == set(model_control.ROLES)               # 기존 역할 목록은 그대로
    control.save("auto", choices, "")
    assert control.view()["rerank"] is None


@pytest.mark.parametrize("with_key", [False, True])
def test_local_reranker_server_readiness_is_probed(monkeypatch, tmp_path, with_key):
    if with_key:
        monkeypatch.setenv("LOCAL_API_KEY", "local-key")
    else:
        monkeypatch.delenv("LOCAL_API_KEY", raising=False)
    monkeypatch.setattr(model_control, "inventory", lambda **_: host(24564, 24564))
    monkeypatch.setattr(model_control, "_ollama_status", lambda item: {"name": item[0], "provider": "ollama",
                        "endpoint": item[1], "online": False, "models": [], "loaded": []})
    online = {"value": True}

    def fake_get(url, **kwargs):
        # 키가 없으면 Authorization 헤더를 아예 보내지 않아야 한다("Bearer " 는 잘못된 헤더 값이다).
        assert kwargs.get("headers") == ({"Authorization": "Bearer local-key"} if with_key else {})
        if not online["value"]:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"data": [{"id": "Qwen/Qwen3-Reranker-0.6B"}]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(model_control.httpx, "get", fake_get)
    control = model_control.ModelControl(tmp_path / "settings.json")
    entry = next(e for e in control.catalog(refresh=True)["entries"] if e["id"] == LOCAL_RERANK)
    assert entry["ready"] and entry["status"] == "ready"
    online["value"] = False
    entry = next(e for e in control.catalog(refresh=True)["entries"] if e["id"] == LOCAL_RERANK)
    assert not entry["ready"] and entry["status"] == "server_offline"


# ---- 요청 형식 ----------------------------------------------------------

def capture(monkeypatch, scores):
    calls = []

    def post(url, headers=None, timeout=None, json=None):
        calls.append({"url": url, "headers": headers, "json": json})
        results = [{"index": i, "relevance_score": scores[d]} for i, d in enumerate(json["documents"])]
        return httpx.Response(200, json={"results": list(reversed(results))}, request=httpx.Request("POST", url))

    monkeypatch.setattr(rag_index.httpx, "post", post)
    return calls


def test_local_route_sends_one_batched_request_and_restores_order(monkeypatch):
    calls = capture(monkeypatch, {"a": 0.1, "b": 0.9, "c": 0.5})
    client = rag_index.FuriosaClient(metrics=UsageMetrics())
    route = {"provider": "transformers", "endpoint": "http://127.0.0.1:8410/v1", "model": "local-reranker", "api_key": ""}
    assert client.rerank("질문", ["a", "b", "c"], route=route) == [0.1, 0.9, 0.5]
    assert len(calls) == 1 and calls[0]["url"] == "http://127.0.0.1:8410/v1/rerank"
    assert calls[0]["json"] == {"model": "local-reranker", "query": "질문", "documents": ["a", "b", "c"]}
    assert calls[0]["headers"] == {}                       # 로컬 서버로 API 키를 보내지 않는다


def test_api_route_uses_its_own_endpoint_key_and_per_document_requests(monkeypatch):
    calls = capture(monkeypatch, {"a": 0.1, "b": 0.9})
    client = rag_index.FuriosaClient(metrics=UsageMetrics())
    route = {"provider": "api", "endpoint": "https://api.example/v1", "model": "remote-reranker", "api_key": "KEY"}
    assert client.rerank("질문", ["a", "b"], route=route) == [0.1, 0.9]
    assert sorted(c["json"]["documents"][0] for c in calls) == ["a", "b"]
    assert all(c["url"] == "https://api.example/v1/rerank" and c["headers"] == {"Authorization": "Bearer KEY"}
               and c["json"]["model"] == "remote-reranker" for c in calls)


def test_incomplete_rerank_response_is_an_error(monkeypatch):
    def post(url, headers=None, timeout=None, json=None):
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.5}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(rag_index.httpx, "post", post)
    client = rag_index.FuriosaClient(metrics=UsageMetrics())
    route = {"provider": "transformers", "endpoint": "http://127.0.0.1:8410/v1", "model": "m", "api_key": ""}
    with pytest.raises(ValueError, match="리랭커"):
        client.rerank("질문", ["a", "b"], route=route)


# ---- 로컬 서버 ----------------------------------------------------------

def test_local_reranker_refuses_missing_gpu_before_loading_weights(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False)))
    with pytest.raises(ValueError, match="GPU"):
        server.Engine("model", "cuda:0", tmp_path, 8, 2048, True)


def test_prompt_follows_the_reranker_template():
    text = server.format_pair("지시", "질문", "문서")
    assert text == "<Instruct>: 지시\n<Query>: 질문\n<Document>: 문서"
    assert server.PREFIX.startswith("<|im_start|>system") and server.SUFFIX.endswith("</think>\n\n")


def test_local_reranker_contract_and_auth(monkeypatch):
    seen = []

    def score(query, documents):
        seen.append((query, documents))
        return [0.25 + 0.5 * i for i in range(len(documents))], 11

    monkeypatch.setattr(server, "engine", SimpleNamespace(model_name="local-reranker", score=score, status=lambda: {"ok": True}))
    monkeypatch.delenv("LOCAL_API_KEY", raising=False)
    with TestClient(server.app) as client:
        result = client.post("/v1/rerank", json={"model": "local-reranker", "query": "질문", "documents": ["가", "나"]})
        assert result.status_code == 200
        body = result.json()
        assert body["results"] == [{"index": 0, "relevance_score": 0.25}, {"index": 1, "relevance_score": 0.75}]
        assert body["usage"] == {"prompt_tokens": 11, "total_tokens": 11} and seen == [("질문", ["가", "나"])]
        assert client.get("/v1/models").json()["data"][0]["id"] == "local-reranker"
        assert client.get("/healthz").status_code == 200
        for bad in [{"model": "wrong", "query": "q", "documents": ["d"]}, {"model": "local-reranker", "query": " ", "documents": ["d"]},
                    {"model": "local-reranker", "query": "q", "documents": []},
                    {"model": "local-reranker", "query": "q", "documents": ["d"] * 257}]:
            assert client.post("/v1/rerank", json=bad).status_code == 400
        monkeypatch.setenv("LOCAL_API_KEY", "test-only")
        payload = {"model": "local-reranker", "query": "q", "documents": ["d"]}
        assert client.post("/v1/rerank", json=payload).status_code == 401
        assert client.post("/v1/rerank", json=payload, headers={"Authorization": "Bearer test-only"}).status_code == 200

import hashlib
import json

import httpx
import pytest

import ai_transport
import model_control
from hardware import recommend
from performance import UsageMetrics


def host(*memory):
    return {"local_ai_allowed": bool(memory), "gpu": {"devices": [
        {"index": i, "uuid": f"GPU-{i}", "memory_total_mib": n} for i, n in enumerate(memory)]}}


def manager(monkeypatch, tmp_path, machine):
    monkeypatch.setattr(model_control, "inventory", lambda **_: machine)
    monkeypatch.setattr(model_control, "DEFAULT_LLM_API_KEY", "TEST-SECRET")
    control = model_control.ModelControl(tmp_path / "settings.json")
    entries = model_control.base_catalog()
    for entry in entries:
        entry.update(ready=True)
    monkeypatch.setattr(control, "catalog", lambda **_: {"entries": entries, "servers": []})
    return control


def test_gpu_missing_auto_routes_persisted_local_choices_to_api(monkeypatch, tmp_path):
    control = manager(monkeypatch, tmp_path, host())
    settings = control.defaults(host(24564, 24564))
    for role in model_control.ROLES:
        assert control.route(role, settings)["provider"] == "api"
    settings["mode"] = "local"
    with pytest.raises(ValueError, match="GPU"):
        control.route("chat", settings)
    with pytest.raises(ValueError, match="GPU"):
        control.save("auto", control.defaults(host(24564, 24564))["choices"])


def test_asymmetric_vram_planning_and_selection(monkeypatch, tmp_path):
    machine = host(24564, 8000)
    assert recommend(machine["gpu"]["devices"])["placements"][1]["models"] == ["qwen3-vl:4b-instruct"]
    control = manager(monkeypatch, tmp_path, machine)
    settings = control.defaults(machine)
    assert settings["choices"]["chat"].endswith("14b")
    assert settings["choices"]["vision"].endswith("4b-instruct")
    settings["choices"]["vision"] = "ollama:vision:qwen3-vl:8b-instruct"
    with pytest.raises(ValueError, match="메모리"):
        control.save("auto", settings["choices"])
    tiny = host(2000)
    assert set(control.defaults(tiny)["choices"].values()) == set(model_control.API_DEFAULTS.values())
    assert control.defaults(host(24564))["choices"]["vision"].startswith("ollama:text:")


def test_settings_roles_persistence_and_local_api_exclusion(monkeypatch, tmp_path):
    machine = host(24564, 24564)
    control = manager(monkeypatch, tmp_path, machine)
    choices = control.defaults(machine)["choices"]
    saved = control.save("local", choices)
    assert json.loads(control.path.read_text()) == saved
    before = control.route("chat", saved)
    swapped = {**choices, "chat": "ollama:text:qwen3:8b"}
    control.save("local", swapped)
    assert before["model"] == "qwen3:14b"  # An in-flight request keeps its selected route.
    assert control.route("chat")["model"] == "qwen3:8b"
    with pytest.raises(ValueError, match="리랭"):
        control.save("local", swapped, True)
    with pytest.raises(ValueError):
        control.save("local", {**swapped, "embedding": swapped["chat"]})
    with pytest.raises(ValueError, match="API 모델"):
        control.save("local", model_control.API_DEFAULTS)


def test_database_provider_and_query_identity(monkeypatch, tmp_path):
    from rag_index import QUERY_INSTRUCT
    monkeypatch.setattr(model_control, "ROOT", tmp_path)
    db = tmp_path / "db"
    db.mkdir()
    monkeypatch.setenv("RAG_DB_DIR", str(db))
    control = model_control.ModelControl(tmp_path / "settings.json")
    route = {"model": "qwen3-embedding:4b", "endpoint": "http://localhost:11436/v1", "provider": "ollama"}
    identity = {"model": route["model"], "endpoint": route["endpoint"], "provider": "ollama",
                "query_instruction_sha256": hashlib.sha256(QUERY_INSTRUCT.encode()).hexdigest()}
    metadata = {"embedding": identity, "status": "ready", "dimension": 2560, "stats": {"points": 19}}
    path = db / "index_metadata.json"
    path.write_text(json.dumps(metadata))
    assert control.database(route)["ready"]
    identity["provider"] = "openai"
    path.write_text(json.dumps(metadata))
    assert not control.database(route)["ready"]
    identity["provider"] = "ollama"
    identity["query_instruction_sha256"] = "old-prompt"
    path.write_text(json.dumps(metadata))
    assert not control.database(route)["ready"]


def test_public_view_never_returns_keys(monkeypatch, tmp_path):
    machine = {**host(), "cpu": {}}
    control = manager(monkeypatch, tmp_path, machine)
    assert "TEST-SECRET" not in json.dumps(control.view())


@pytest.mark.parametrize("vram,accepted", [(100, True), (0, False), (50, False)])
def test_embedding_gpu_preflight_has_no_prompt_and_rejects_cpu(monkeypatch, vram, accepted):
    monkeypatch.setattr(ai_transport, "inventory", lambda: host(24564))
    ai_transport._validated.clear()
    calls, loaded = [], False
    def handle(request):
        nonlocal loaded
        body = json.loads(request.content) if request.content else None
        calls.append((request.url.path, body))
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "embed:4b", "size": 100, "size_vram": vram}] if loaded else []})
        if request.url.path == "/api/embed":
            assert body["input"] == []
            loaded = True
        return httpx.Response(200, json={})
    real_client = httpx.Client
    monkeypatch.setattr(ai_transport.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    route = {"provider": "ollama", "model": "embed:4b", "endpoint": "http://model/v1", "roles": ["embedding"]}
    if accepted:
        ai_transport.ensure_ollama_gpu(route)
    else:
        with pytest.raises(ValueError, match="CPU fallback"):
            ai_transport.ensure_ollama_gpu(route)
        assert calls[-1][1]["keep_alive"] == 0
    assert not any(body and (body.get("messages") or body.get("prompt")) for _, body in calls)


def test_gpu_missing_blocks_local_chat_before_http(monkeypatch):
    monkeypatch.setattr(ai_transport, "inventory", lambda: host())
    with pytest.raises(ValueError, match="API"):
        ai_transport.chat({"provider": "ollama"}, [], 64, UsageMetrics())


def test_native_multimodal_and_actual_usage():
    converted = ai_transport.ollama_messages([{"role": "user", "content": [
        {"type": "text", "text": "인식해"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}])
    assert converted == [{"role": "user", "content": "인식해", "images": ["AA=="]}]
    assert ai_transport.ollama_usage({}, True) is None
    assert ai_transport.ollama_usage({"prompt_eval_count": 20, "eval_count": 3}, True)["total_tokens"] == 23


def test_catalog_uses_capabilities_and_excludes_cloud_aliases(monkeypatch, tmp_path):
    def server(item):
        name, endpoint = item
        models = [{"name": "gemma4:12b", "capabilities": ["completion", "vision"], "size": 8_000_000_000},
                  {"name": "remote-cloud:latest", "capabilities": ["completion"], "size": 0}]
        return {"name": name, "endpoint": endpoint, "online": True, "models": models if name == "existing" else [], "loaded": []}
    monkeypatch.setattr(model_control, "_ollama_status", server)
    entries = model_control.ModelControl(tmp_path / "settings.json").catalog()["entries"]
    gemma = next(e for e in entries if e["id"] == "ollama:existing:gemma4:12b")
    assert set(gemma["roles"]) == {"chat", "vision", "ocr"}
    assert not any("remote-cloud" in e["id"] for e in entries)

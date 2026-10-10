import asyncio
import json

import httpx
import pymupdf
import pytest

import ocr_scanned as ocr


def _target(tmp_path, pages=6):
    pdf = tmp_path / "scanned.pdf"
    with pymupdf.open() as doc:
        for _ in range(pages):
            doc.new_page()
        doc.save(pdf)
    return {"key": "test-file", "path": str(pdf), "name": pdf.name, "title": "백서",
            "pages": list(range(1, pages + 1)), "n_pages": pages}


def test_two_servers_process_each_uncached_page_once_and_resume(tmp_path, monkeypatch):
    target = _target(tmp_path)
    cache = tmp_path / "ocr"
    folder = cache / target["key"]
    folder.mkdir(parents=True)
    (folder / "p0001.md").write_text("기존 OCR", encoding="utf-8")
    old_meta = '{"model":"old-model","dpi":150}'
    (folder / "meta.json").write_text(old_meta, encoding="utf-8")
    monkeypatch.setattr(ocr, "find_targets", lambda *_: [target])
    monkeypatch.setattr(ocr, "DEFAULT_LLM_API_KEY", "do-not-send")
    monkeypatch.delenv("OCR_API_KEY", raising=False)
    requests = []
    active = {}

    async def handle(request):
        body = json.loads(request.content)
        port = request.url.port
        active[port] = active.get(port, 0) + 1
        assert active[port] == 1  # concurrency=2: 각 GPU에는 한 페이지씩만 보낸다
        requests.append((request, body))
        await asyncio.sleep(0.001)
        active[port] -= 1
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                              "message": {"content": "```markdown\n국방の 정책\n```"}}]})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(ocr.httpx, "AsyncClient", lambda **kw: original_client(
        transport=httpx.MockTransport(handle), **kw))
    options = dict(endpoints=["http://127.0.0.1:8100/v1", "http://127.0.0.1:8101/v1"],
                   model="local-ocr", ocr_dir=cache, max_tokens=1234)
    stats = asyncio.run(ocr.run(tmp_path, 2, "", 0, **options))
    assert stats["ok"] == 5 and stats["failed"] == 0
    assert stats["kana_fixed"] == 5
    assert len(requests) == 5
    assert {r.url.port for r, _ in requests} == {8100, 8101}
    assert all(r.url.path == "/v1/chat/completions" for r, _ in requests)
    assert all("authorization" not in r.headers for r, _ in requests)
    assert all(b["model"] == "local-ocr" and b["max_tokens"] == 1234 for _, b in requests)
    assert (folder / "p0001.md").read_text(encoding="utf-8") == "기존 OCR"
    assert (folder / "meta.json").read_text(encoding="utf-8") == old_meta
    for page in range(2, 7):
        assert (folder / f"p{page:04d}.md").read_text(encoding="utf-8") == "국방의 정책"
        meta = json.loads((folder / f"p{page:04d}.json").read_text(encoding="utf-8"))
        assert meta["model"] == "local-ocr" and meta["max_tokens"] == 1234
    assert not list(folder.glob("*.tmp"))
    resumed = asyncio.run(ocr.run(tmp_path, 2, "", 0, **options))
    assert resumed["ok"] == 0 and len(requests) == 5


def test_ocr_configuration_keeps_remote_credentials_off_local_servers(monkeypatch):
    monkeypatch.setenv("OCR_ENDPOINTS", " http://localhost:8100/v1/,http://localhost:8101/v1 ")
    monkeypatch.setattr(ocr, "DEFAULT_LLM_API_KEY", "remote-key")
    monkeypatch.delenv("OCR_API_KEY", raising=False)
    assert ocr._endpoints(None) == ["http://localhost:8100/v1", "http://localhost:8101/v1"]
    assert ocr._endpoints(["http://custom:9000/v1"]) == ["http://custom:9000/v1"]
    assert ocr._headers("http://localhost:8100/v1", None) == {}
    assert ocr._headers(ocr.DEFAULT_LLM_ENDPOINT.rstrip("/"), None) == {"Authorization": "Bearer remote-key"}
    monkeypatch.setenv("OCR_API_KEY", "local-key")
    assert ocr._headers("http://localhost:8100/v1", None) == {"Authorization": "Bearer local-key"}
    assert ocr._headers(ocr.DEFAULT_LLM_ENDPOINT.rstrip("/"), "") == {}


def test_legacy_run_uses_furiosa_defaults(tmp_path, monkeypatch):
    target = _target(tmp_path, pages=1)
    monkeypatch.setattr(ocr, "find_targets", lambda *_: [target])
    monkeypatch.setattr(ocr, "OCR_DIR", tmp_path / "ocr")
    monkeypatch.setattr(ocr, "DEFAULT_LLM_API_KEY", "remote-key")
    for name in ("OCR_ENDPOINTS", "OCR_MODEL", "OCR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    captured = []

    def handle(request):
        captured.append(request)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                              "message": {"content": "국방 정책"}}]})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(ocr.httpx, "AsyncClient", lambda **kw: original_client(
        transport=httpx.MockTransport(handle), **kw))
    stats = asyncio.run(ocr.run(tmp_path, 1, "", 0))
    assert stats["ok"] == 1
    assert str(captured[0].url) == ocr.DEFAULT_LLM_ENDPOINT.rstrip("/") + "/chat/completions"
    assert captured[0].headers["authorization"] == "Bearer remote-key"
    assert json.loads(captured[0].content)["model"] == ocr.VLM_MODEL


@pytest.mark.parametrize("concurrency,limit", [(0, 0), (1, -1)])
def test_invalid_limits_fail_before_creating_cache(tmp_path, concurrency, limit):
    with pytest.raises(ValueError):
        asyncio.run(ocr.run(tmp_path, concurrency, "", limit, ocr_dir=tmp_path / "ocr"))
    assert not (tmp_path / "ocr").exists()


def test_truncated_output_is_not_cached_as_completed(tmp_path, monkeypatch):
    target = _target(tmp_path, pages=1)
    monkeypatch.setattr(ocr, "find_targets", lambda *_: [target])
    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"choices": [
        {"finish_reason": "length", "message": {"content": "절반만 옮긴 글"}}]}))
    monkeypatch.setattr(ocr.httpx, "AsyncClient", lambda **kw: original_client(transport=transport, **kw))
    cache = tmp_path / "ocr"
    stats = asyncio.run(ocr.run(tmp_path, 1, "", 0, endpoints=["http://localhost:8100/v1"],
                               model="local-ocr", ocr_dir=cache))
    assert stats["failed"] == 1 and stats["ok"] == 0
    assert not (cache / target["key"] / "p0001.md").exists()

"""1단계 보안 하드닝: 인증, 경로·URL·엔드포인트 검증, BM25 직렬화."""
from __future__ import annotations

import json
import pickle
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import bm25_store
import security

TOKEN = "s3cret-token-for-tests"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    monkeypatch.delenv("ALLOWED_LLM_ENDPOINTS", raising=False)
    return TestClient(app_mod.app)


# ---- 인증 ---------------------------------------------------------------

def test_api_open_when_no_token_configured(client):
    assert client.get("/api/jobs").status_code == 200


def test_api_requires_token_when_configured(client, monkeypatch):
    monkeypatch.setenv("APP_API_TOKEN", TOKEN)
    assert client.get("/api/jobs").status_code == 401
    assert client.get("/api/models").status_code == 401
    assert client.put("/api/models/settings", json={"mode": "api", "choices": {}}).status_code == 401
    assert client.post("/api/ocr/start", json={}).status_code == 401


def test_bearer_header_and_x_header_accepted(client, monkeypatch):
    monkeypatch.setenv("APP_API_TOKEN", TOKEN)
    assert client.get("/api/jobs", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert client.get("/api/jobs", headers={"X-API-Token": TOKEN}).status_code == 200
    assert client.get("/api/jobs", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_health_page_and_static_stay_public(client, monkeypatch):
    monkeypatch.setenv("APP_API_TOKEN", TOKEN)
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/static/auth.js").status_code == 200


def test_login_sets_httponly_cookie_that_authorizes_requests(client, monkeypatch):
    monkeypatch.setenv("APP_API_TOKEN", TOKEN)
    assert client.post("/api/auth/login", json={"token": "wrong"}).status_code == 401
    r = client.post("/api/auth/login", json={"token": TOKEN})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/jobs").status_code == 200  # TestClient가 쿠키를 보관한다


def test_login_without_configured_token_is_noop(client):
    assert client.post("/api/auth/login", json={"token": ""}).status_code == 200


def test_is_loopback():
    assert security.is_loopback("127.0.0.1") and security.is_loopback("localhost") and security.is_loopback("::1")
    assert not security.is_loopback("0.0.0.0") and not security.is_loopback("10.0.0.5")


def test_refuse_public_bind_without_token(monkeypatch):
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        security.check_bind("0.0.0.0")
    security.check_bind("127.0.0.1")
    monkeypatch.setenv("APP_API_TOKEN", TOKEN)
    security.check_bind("0.0.0.0")


# ---- output_root ---------------------------------------------------------

def test_output_root_must_stay_inside_data_dir(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    assert security.resolve_output_root(str(data / "runs"), data) == (data / "runs").resolve()
    for bad in ["/etc", str(tmp_path), str(data / ".." / "evil"), "/tmp/outside"]:
        with pytest.raises(ValueError):
            security.resolve_output_root(bad, data)


def test_output_root_rejects_symlink_escape(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "outside").mkdir()
    (data / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    with pytest.raises(ValueError):
        security.resolve_output_root(str(data / "link" / "runs"), data)


def test_start_job_rejects_output_root_outside_data(client, tmp_path):
    r = client.post("/api/jobs/start", json={"output_root": str(tmp_path / "elsewhere")})
    assert r.status_code == 400
    assert not (tmp_path / "elsewhere").exists()


# ---- start_url -----------------------------------------------------------

@pytest.mark.parametrize("url", ["https://www.mnd.go.kr/mnd/173/subview.do", "https://mnd.go.kr/x"])
def test_start_url_allows_mnd(url):
    assert security.validate_start_url(url) == url


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data", "file:///etc/passwd", "https://evil.example/mnd.go.kr",
    "https://mnd.go.kr.evil.example/", "https://user@evil.example/", "javascript:alert(1)", "",
])
def test_start_url_rejects_others(url):
    with pytest.raises(ValueError):
        security.validate_start_url(url)


def test_start_url_extra_hosts_via_env(monkeypatch):
    monkeypatch.setenv("CRAWL_ALLOWED_HOSTS", "archive.example.org")
    assert security.validate_start_url("https://archive.example.org/list")


def test_start_job_rejects_foreign_start_url(client):
    r = client.post("/api/jobs/start", json={"start_url": "http://169.254.169.254/"})
    assert r.status_code == 400


def test_start_job_rejects_start_url_blocked_by_crawl_policy(client, monkeypatch):
    import crawl_policy

    async def fetch(url, agent):
        return 200, "User-agent: *\nDisallow: /\n"

    monkeypatch.setattr(app_mod, "build_policy", lambda delay: crawl_policy.CrawlPolicy("TestBot/1.0", fetch=fetch))
    started = []
    monkeypatch.setattr(app_mod, "_run_job", lambda job: started.append(job))
    r = client.post("/api/jobs/start", json={})
    assert r.status_code == 400 and "robots.txt" in r.json()["detail"]
    assert not started


def test_missing_registry_is_a_clear_400_not_a_500(client, monkeypatch, tmp_path):
    import agency_registry
    monkeypatch.setattr(agency_registry, "DEFAULT_PATH", tmp_path / "none.json")
    r = client.post("/api/jobs/start", json={})
    assert r.status_code == 400 and "레지스트리" in r.json()["detail"]


# ---- LLM endpoint --------------------------------------------------------

def test_llm_endpoint_allowlist(monkeypatch):
    monkeypatch.setenv("ALLOWED_LLM_ENDPOINTS", "http://gpu.internal:8000/v1/")
    allowed = security.allowed_llm_endpoints()
    assert security.validate_llm_endpoint("http://gpu.internal:8000/v1", allowed)
    assert security.validate_llm_endpoint("http://gpu.internal:8000/v1/", allowed)
    with pytest.raises(ValueError):
        security.validate_llm_endpoint("http://attacker.example/v1", allowed)
    with pytest.raises(ValueError):
        security.validate_llm_endpoint("http://169.254.169.254/v1", allowed)


def test_llm_test_rejects_unknown_endpoint(client):
    r = client.post("/api/llm/test", json={"endpoint": "http://attacker.example/v1", "model": "m"})
    assert r.status_code == 400


def test_start_job_rejects_unknown_llm_endpoint(client):
    r = client.post("/api/jobs/start", json={"use_llm": True, "use_selected_model": False,
                                             "llm_endpoint": "http://attacker.example/v1", "llm_model": "m"})
    assert r.status_code == 400


# ---- 오류 응답 -----------------------------------------------------------

def test_ask_does_not_leak_exception_repr(client, monkeypatch):
    import model_control

    def boom(*a, **k):
        raise RuntimeError("secret-internal-host:5432 password=hunter2")

    monkeypatch.setattr(model_control.control, "settings", boom)
    r = client.post("/api/ask", json={"question": "테스트 질문"})
    assert r.status_code == 502
    assert "hunter2" not in r.text and "secret-internal-host" not in r.text


# ---- BM25 직렬화 ---------------------------------------------------------

DATA = {"chunk_ids": ["a", "b"], "corpus": [["국방", "백서"], ["북한", "전차"]]}


def test_bm25_json_round_trip(tmp_path):
    bm25_store.save(tmp_path, DATA["chunk_ids"], DATA["corpus"])
    assert (tmp_path / "bm25.json").exists() and not (tmp_path / "bm25.pkl").exists()
    assert bm25_store.exists(tmp_path)
    assert bm25_store.load(tmp_path) == DATA


def test_bm25_legacy_pickle_loads_safely(tmp_path):
    (tmp_path / "bm25.pkl").write_bytes(pickle.dumps(DATA))
    assert bm25_store.exists(tmp_path)
    assert bm25_store.load(tmp_path) == DATA


def test_bm25_malicious_pickle_is_refused(tmp_path):
    marker = tmp_path / "pwned"

    class Evil:
        def __reduce__(self):
            return (Path.write_text, (marker, "x"))

    (tmp_path / "bm25.pkl").write_bytes(pickle.dumps({"chunk_ids": [], "corpus": Evil()}))
    with pytest.raises(ValueError):
        bm25_store.load(tmp_path)
    assert not marker.exists()


def test_bm25_missing_raises(tmp_path):
    assert not bm25_store.exists(tmp_path)
    with pytest.raises(FileNotFoundError):
        bm25_store.load(tmp_path)


def test_bm25_json_preferred_over_pickle(tmp_path):
    (tmp_path / "bm25.pkl").write_bytes(pickle.dumps({"chunk_ids": ["old"], "corpus": [["x"]]}))
    bm25_store.save(tmp_path, ["new"], [["y"]])
    assert bm25_store.load(tmp_path)["chunk_ids"] == ["new"]

from pathlib import Path

from rag import chunk_text, guess_toc
from storage import resolve_job_path, sanitize_filename, to_job_relative


def test_sanitize_filename():
    assert sanitize_filename('A/B:C*D?') == 'A_B_C_D_'


def test_chunk_overlap():
    text = '가' * 3000
    chunks = chunk_text(text, 1000, 100)
    assert len(chunks) >= 3
    assert all(chunks)


def test_guess_toc():
    t = '목차\n제1장 개요\n1. 추진 배경\n2. 주요 내용\n본문'
    out = guess_toc(t)
    assert '제1장 개요' in out
    assert '1. 추진 배경' in out


# ---------------------------------------------------------------------------
# 경로 이식성: documents.jsonl/metadata.json에 적힌 local_path 등이 작업 폴더를 옮겨도
# (Windows → Linux, 호스트 ↔ 컨테이너 마운트 경로 변경) 계속 찾아지는지 확인한다.
# ---------------------------------------------------------------------------

def _make_job(tmp_path: Path) -> tuple[Path, Path]:
    job_dir = tmp_path / "20261009_000000_abcdef"
    real_file = job_dir / "documents" / "제목" / "첨부.pdf"
    real_file.parent.mkdir(parents=True)
    real_file.write_bytes(b"%PDF-1.4 fake")
    return job_dir, real_file


def test_to_job_relative_round_trips(tmp_path):
    job_dir, real_file = _make_job(tmp_path)
    rel = to_job_relative(real_file, job_dir)
    assert rel == "documents/제목/첨부.pdf"
    assert resolve_job_path(job_dir, rel) == real_file.resolve()


def test_resolve_job_path_same_machine_absolute_still_works(tmp_path):
    """v1.1 이전 포맷(절대경로)이 같은 머신에 남아 있으면 그대로 찾는다."""
    job_dir, real_file = _make_job(tmp_path)
    stored = str(real_file.resolve())
    assert resolve_job_path(job_dir, stored).exists()


def test_resolve_job_path_foreign_machine_absolute_path(tmp_path):
    """다른 머신(예: Windows 개발 PC)에서 쓴 절대경로를 복사해 온 경우: 그 머신의 경로 그대로는
    존재하지 않지만, 작업 폴더 이름(job_dir.name) 뒤쪽 구조가 같으면 현재 job_dir에서 찾아낸다."""
    job_dir, real_file = _make_job(tmp_path)
    foreign = f"/home/다른사용자/project/data/runs/{job_dir.name}/documents/제목/첨부.pdf"
    resolved = resolve_job_path(job_dir, foreign)
    assert resolved == real_file.resolve()
    assert resolved.exists()


def test_resolve_job_path_windows_style_absolute_path(tmp_path):
    """Windows 경로(드라이브 문자 + 백슬래시)도 같은 방식으로 복구된다.
    POSIX의 Path는 백슬래시를 구분자로 보지 않으므로, 이 테스트가 깨지면 그 가정이 틀렸다는 뜻이다."""
    job_dir, real_file = _make_job(tmp_path)
    win_path = f"C:\\Users\\누군가\\project\\data\\runs\\{job_dir.name}\\documents\\제목\\첨부.pdf"
    resolved = resolve_job_path(job_dir, win_path)
    assert resolved == real_file.resolve()
    assert resolved.exists()


def test_resolve_job_path_windows_relative_path(tmp_path):
    job_dir, real_file = _make_job(tmp_path)
    assert resolve_job_path(job_dir, r"documents\제목\첨부.pdf") == real_file


def test_crawlconfig_custom_endpoint_omitted_key_is_empty():
    from models import CrawlConfig
    assert CrawlConfig(llm_endpoint="http://localhost:8100/v1").llm_api_key == ""


def test_resolve_job_path_unresolvable_does_not_crash(tmp_path):
    """작업 폴더 이름이 바뀌어 추적할 수 없는 경로는 예외 없이, 존재하지 않는 Path를 돌려준다."""
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    resolved = resolve_job_path(job_dir, "/completely/unrelated/machine/path/x.pdf")
    assert not resolved.exists()


# ---------------------------------------------------------------------------
# .env의 LLM_API_KEY는 .env가 가리키는 엔드포인트에만 쓴다. 호출자가 다른 엔드포인트를
# 지정했는데 키를 비웠다면, 그 키를 엉뚱한 서버로 보내지 않는다(SSRF로 키 유출 방지).
# ---------------------------------------------------------------------------

def test_crawlconfig_custom_endpoint_does_not_borrow_default_key(monkeypatch):
    import models as models_mod
    monkeypatch.setattr(models_mod, "DEFAULT_LLM_API_KEY", "REAL-SECRET")
    cfg = models_mod.CrawlConfig(llm_endpoint="http://attacker.example/v1", llm_api_key="")
    assert cfg.llm_api_key == ""


def test_crawlconfig_default_endpoint_uses_default_key(monkeypatch):
    import models as models_mod
    monkeypatch.setattr(models_mod, "DEFAULT_LLM_API_KEY", "REAL-SECRET")
    cfg = models_mod.CrawlConfig(llm_endpoint="", llm_api_key="")
    assert cfg.llm_api_key == "REAL-SECRET"
    # 명시적으로 기본 엔드포인트와 같은 문자열을 넣은 경우도 동일하게 취급한다.
    cfg2 = models_mod.CrawlConfig(llm_endpoint=models_mod.DEFAULT_LLM_ENDPOINT, llm_api_key="")
    assert cfg2.llm_api_key == "REAL-SECRET"


def test_crawlconfig_explicit_key_is_kept_regardless_of_endpoint(monkeypatch):
    import models as models_mod
    monkeypatch.setattr(models_mod, "DEFAULT_LLM_API_KEY", "REAL-SECRET")
    cfg = models_mod.CrawlConfig(llm_endpoint="http://self-hosted.internal/v1", llm_api_key="caller-key")
    assert cfg.llm_api_key == "caller-key"


def test_llm_test_endpoint_drops_key_for_custom_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_mod
    monkeypatch.setattr(app_mod, "DEFAULT_LLM_API_KEY", "REAL-SECRET")
    captured = {}

    async def fake_test_llm(endpoint, api_key, model, timeout=20.0):
        captured.update(endpoint=endpoint, api_key=api_key, model=model)
        return {"ok": True, "message": "stub"}

    monkeypatch.setattr(app_mod, "test_llm", fake_test_llm)
    monkeypatch.setenv("ALLOWED_LLM_ENDPOINTS", "http://self-hosted.internal/v1")
    client = TestClient(app_mod.app)
    r = client.post("/api/llm/test", json={"endpoint": "http://self-hosted.internal/v1", "model": "m"})
    assert r.status_code == 200
    assert captured["api_key"] == ""


def test_llm_test_endpoint_keeps_key_for_default_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_mod
    monkeypatch.setattr(app_mod, "DEFAULT_LLM_API_KEY", "REAL-SECRET")
    captured = {}

    async def fake_test_llm(endpoint, api_key, model, timeout=20.0):
        captured.update(endpoint=endpoint, api_key=api_key, model=model)
        return {"ok": True, "message": "stub"}

    monkeypatch.setattr(app_mod, "test_llm", fake_test_llm)
    client = TestClient(app_mod.app)
    r = client.post("/api/llm/test", json={"model": "m"})  # endpoint 생략 → 기본값
    assert r.status_code == 200
    assert captured["api_key"] == "REAL-SECRET"


def test_figure_route_uses_separate_asset_directory(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_mod
    import ask_api
    fid = "abcdef1234567890abcd"
    assets = tmp_path / "cached-images"
    assets.mkdir()
    (assets / f"{fid}.png").write_bytes(b"image-fixture")
    monkeypatch.setattr(ask_api, "RAG_DATASET_DIR", tmp_path / "new-chunks")
    monkeypatch.setattr(ask_api, "RAG_FIGURES_DIR", assets)
    client = TestClient(app_mod.app)
    response = client.get(f"/api/figures/{fid}")
    assert response.status_code == 200
    assert response.content == b"image-fixture"
    assert client.get("/api/figures/invalid-id").status_code == 400


def test_server_start_restores_jobs_and_warms_the_index_and_stop_closes_it(monkeypatch):
    """시작·종료 처리는 app.lifespan 하나에 모여 있다(라우터의 on_event 는 lifespan 이 있으면 무시된다)."""
    from fastapi.testclient import TestClient
    import app as app_mod
    import ask_api
    import model_api
    calls = []

    async def restore(name):
        calls.append(name)
    monkeypatch.setattr(app_mod, "restore_finished_crawls", lambda: restore("crawls"))
    monkeypatch.setattr(model_api, "restore_model_jobs", lambda: restore("model jobs"))
    monkeypatch.setattr(ask_api, "warm", lambda: calls.append("warm"))
    monkeypatch.setattr(ask_api, "close", lambda: calls.append("close"))
    with TestClient(app_mod.app):
        assert calls == ["crawls", "model jobs", "warm"]
    assert calls[-1] == "close"

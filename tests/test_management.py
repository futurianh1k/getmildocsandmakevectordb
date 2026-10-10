import asyncio
import json
import threading
import time
from pathlib import Path

import pymupdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import model_api
import model_control
import rag_index
from performance import UsageMetrics, write_json
from version_store import VersionStore


class Embedder:
    embedding_model = "test-embed"
    embed_base = "http://localhost:9999/v1"
    embedding_provider = "openai"
    def __init__(self):
        self.metrics = UsageMetrics()
    async def embed(self, texts):
        return [[1., 0., .5] for _ in texts]


def setup_dataset(root, text="정책 자료"):
    folder = root / "dataset/sample"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "chunks.jsonl").write_text(json.dumps({"chunk_id": "one", "title": "2026 자료", "text": text,
        "embed_text": text, "year": 2026, "page_start": 1, "page_end": 1}, ensure_ascii=False) + "\n")
    return folder


def route():
    return {"id": "api:test", "model": "test-embed", "endpoint": "http://localhost:9999/v1", "provider": "api", "roles": ["embedding"], "ready": True}


def ready_version(store, version, monkeypatch):
    monkeypatch.setattr(rag_index, "tokenize", str.split)
    rag_index.build_index(Path(version["dataset"]["snapshot_path"]), Path(version["path"]), Embedder())
    store.update(version["id"], status="ready")


def test_dataset_snapshot_rebuilds_and_activation_preserve_prior_versions(tmp_path, monkeypatch):
    folder = setup_dataset(tmp_path)
    store = VersionStore(tmp_path)
    data = store.datasets()[0]
    first = store.create(data["id"], data["sha256"], route(), "첫 버전")
    ready_version(store, first, monkeypatch)
    store.activate(first["id"], route())
    original = Path(first["path"]) / "index_metadata.json"
    original_bytes = original.read_bytes()
    setup_dataset(tmp_path, "변경된 정책")
    with pytest.raises(ValueError, match="변경"):
        store.create(data["id"], data["sha256"], route(), "낡은 선택")
    changed = store.datasets()[0]
    second = store.create(changed["id"], changed["sha256"], route(), "두 번째")
    assert first["path"] != second["path"] and second["parent_id"] == first["id"]
    assert Path(first["dataset"]["snapshot_path"], "chunks.jsonl").read_bytes() != (folder / "chunks.jsonl").read_bytes()
    with pytest.raises(ValueError, match="준비 완료"):
        store.activate(second["id"], route())
    ready_version(store, second, monkeypatch)
    assert store.selected(route())["id"] == first["id"]
    store.activate(second["id"], route())
    assert VersionStore(tmp_path).selected(route())["id"] == second["id"]
    assert original.read_bytes() == original_bytes
    with pytest.raises(ValueError, match="동일한"):
        store.activate(second["id"], {**route(), "model": "another-embed"})
    store.activate(first["id"], route())
    assert store.selected(route())["id"] == first["id"]


def test_managed_database_requires_activation_and_detects_manifest_corruption(tmp_path, monkeypatch):
    setup_dataset(tmp_path)
    store = VersionStore(tmp_path)
    d = store.datasets()[0]
    version = store.create(d["id"], d["sha256"], route(), "test")
    ready_version(store, version, monkeypatch)
    monkeypatch.setattr(model_control, "ROOT", tmp_path)
    monkeypatch.setenv("RAG_DB_DIR", str(tmp_path / "vectordb"))
    control = model_control.ModelControl(tmp_path / "settings.json")
    assert not control.database(route())["ready"]
    store.activate(version["id"], route())
    assert control.database(route())["version_id"] == version["id"]
    manifest = Path(version["path"]) / "index_metadata.json"
    metadata = json.loads(manifest.read_text())
    metadata["dataset_sha256"] = "changed"
    write_json(manifest, metadata)
    assert store.versions()[0]["status"] == "invalid"
    assert not control.database(route())["ready"]


def test_model_revision_must_match_before_activation(tmp_path, monkeypatch):
    setup_dataset(tmp_path)
    store = VersionStore(tmp_path)
    d = store.datasets()[0]
    r = {**route(), "digest": "original"}
    version = store.create(d["id"], d["sha256"], r, "revision")
    ready_version(store, version, monkeypatch)
    with pytest.raises(ValueError, match="리비전"):
        store.activate(version["id"], {**r, "digest": "updated"})
    store.activate(version["id"], r)
    assert store.selected({**r, "digest": "updated"}) is None


@pytest.fixture
def isolated_api(monkeypatch, tmp_path):
    monkeypatch.setattr(model_api, "ROOT", tmp_path)
    monkeypatch.setattr(model_api, "JOBS", {})
    monkeypatch.setattr(model_api, "_cancel_events", {})
    monkeypatch.setattr(model_api, "_pdf_cache", None)
    monkeypatch.setattr(model_api, "_pdf_stamp", None)
    monkeypatch.setattr(model_api, "versions", VersionStore(tmp_path))
    app = FastAPI()
    app.include_router(model_api.router)
    return TestClient(app)


def test_operation_metadata_notes_errors_and_restart_recovery(isolated_api, tmp_path):
    job = model_api.new_job("test", "api:test", lambda j: j.update(result={"ok": True}), {"document": "fixture.pdf"}, synchronous=True)
    assert job["created_at"] and job["started_at"] and job["finished_at"] and job["logs"]
    edited = isolated_api.patch(f"/api/models/jobs/{job['id']}", json={"name": "연결 확인", "notes": "운영 전 검사"})
    assert edited.status_code == 200
    model_api.JOBS.clear()
    saved = isolated_api.get(f"/api/models/jobs/{job['id']}").json()
    assert saved["notes"] == "운영 전 검사" and saved["inputs"]["document"] == "fixture.pdf"
    assert isolated_api.get(f"/api/models/jobs/{job['id']}/report").headers["content-disposition"].startswith("attachment")
    job["status"] = "running"
    model_api.persist_job(job)
    asyncio.run(model_api.restore_model_jobs())
    assert isolated_api.get(f"/api/models/jobs/{job['id']}").json()["status"] == "interrupted"
    failed = model_api.new_job("test", "api:bad", lambda j: (_ for _ in ()).throw(ValueError("확인 실패")), synchronous=True)
    assert failed["status"] == "failed" and "확인 실패" in failed["error"] and failed["finished_at"]


def test_running_operation_can_be_stopped(isolated_api):
    started = threading.Event()
    def worker(j):
        started.set()
        while True:
            model_api.check_cancel(j)
            time.sleep(.01)
    job = model_api.new_job("download", "test", worker)
    assert started.wait(2)
    assert isolated_api.post(f"/api/models/jobs/{job['id']}/stop").status_code == 200
    for _ in range(100):
        if model_api.JOBS[job["id"]]["status"] == "cancelled":
            break
        time.sleep(.01)
    assert isolated_api.get(f"/api/models/jobs/{job['id']}").json()["status"] == "cancelled"


def test_failed_ocr_preserves_actual_reported_tokens(isolated_api, tmp_path):
    def worker(job):
        output = tmp_path / "ocr-failed"
        job["output"] = str(output)
        usage = UsageMetrics(output / "requests.jsonl")
        usage.record(operation="ocr", model="fixture", endpoint="http://localhost/v1", seconds=1,
                     usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5})
        raise ValueError("출력 상한")
    job = model_api.new_job("ocr", "fixture", worker, synchronous=True)
    assert job["status"] == "failed"
    assert job["api_usage"]["operations"]["ocr"]["reported_total_tokens"] == 5


def test_original_page_pdf_validation_and_recent_crawl_discovery(isolated_api, tmp_path):
    folder = tmp_path / "data/runs-recent-2022-2026/job"
    folder.mkdir(parents=True)
    source = folder / "original.pdf"
    pdf = pymupdf.open()
    pdf.new_page().insert_text((40, 40), "Original page")
    pdf.save(source)
    pdf.close()
    (folder / "documents.jsonl").write_text(json.dumps({"status": "OK", "title": "2026 자료", "source_url": "https://source/1",
        "attachments": [{"local_path": "original.pdf", "display_title": "원문"}]}) + "\n")
    documents = isolated_api.get("/api/ocr/documents").json()
    assert len(documents) == 1
    identifier = documents[0]["id"]
    image = isolated_api.get(f"/api/ocr/documents/{identifier}/pages/1")
    assert image.status_code == 200 and image.content.startswith(b"\x89PNG")
    assert isolated_api.get(f"/api/ocr/documents/{identifier}/pdf").content.startswith(b"%PDF")
    assert isolated_api.get(f"/api/ocr/documents/{identifier}/pages/2").status_code == 400
    assert isolated_api.get(f"/api/ocr/documents/{identifier}/pages/1?dpi=5000").status_code == 400
    assert isolated_api.get("/api/ocr/documents/not-registered/pdf").status_code == 404


def test_crawl_history_metadata_and_interrupted_custom_root_restore(monkeypatch, tmp_path):
    import app as module
    from models import CrawlConfig
    monkeypatch.setattr(module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(module, "JOBS", {})
    folder = tmp_path / "custom-runs/job"
    folder.mkdir(parents=True)
    job = module.Job("persisted", CrawlConfig(year_start=2022, year_end=2026), folder)
    job.status = "RUNNING"
    module.JOBS[job.job_id] = job
    result = asyncio.run(module.edit_crawl(job.job_id, module.CrawlHistoryEdit(name="최근 자료", notes="비교 실험")))
    assert result["notes"] == "비교 실험"
    module.JOBS.clear()
    asyncio.run(module.restore_finished_crawls())
    assert module.JOBS["persisted"].status == "INTERRUPTED"
    assert module.JOBS["persisted"].name == "최근 자료"


def test_legacy_crawl_is_not_labelled_completed(monkeypatch, tmp_path):
    import app as module
    monkeypatch.setattr(module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(module, "JOBS", {})
    folder = tmp_path / "data/runs/legacy"
    folder.mkdir(parents=True)
    (folder / "job_config.json").write_text(json.dumps({"year_start": 2022, "year_end": 2026}))
    (folder / "documents.jsonl").write_text(json.dumps({"status": "OK", "attachments": [{"local_path": "one.pdf"}]}) + "\n")
    asyncio.run(module.restore_finished_crawls())
    job = module.JOBS["legacy"]
    assert job.status == "IMPORTED" and job.progress["attachments"] == 1
    assert job.created_at == ""  # No invented execution timestamp.

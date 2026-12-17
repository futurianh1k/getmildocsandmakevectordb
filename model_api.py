"""Model downloads, index builds and an OCR workbench backed by persisted jobs."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import copy
import uuid
from pathlib import Path

import httpx
import pymupdf
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from ai_transport import chat, ollama_base, require_gpu
from hardware import inventory
from model_control import ROOT, control
from performance import StageTimer, UsageMetrics, utc_now, write_json
from version_store import store as versions, read_json

router = APIRouter()
METRICS_DIR = ROOT / "dataset/performance/model-control-20261010"
metrics = UsageMetrics(METRICS_DIR / "live-requests.jsonl")
JOBS: dict[str, dict] = {}
_jobs_lock = threading.RLock()
_pdf_lock = threading.Lock()
_pdf_cache = None
_pdf_stamp = None
_cancel_events: dict[str, threading.Event] = {}


class HistoryEdit(BaseModel):
    name: str = Field("", max_length=200)
    notes: str = Field("", max_length=4000)


class IndexRequest(BaseModel):
    dataset_id: str = ""
    dataset_sha256: str = ""
    model_id: str = ""
    name: str = Field("", max_length=200)
    notes: str = Field("", max_length=4000)


def persist_job(job):
    with _jobs_lock:
        write_json(ROOT / "data/model-jobs" / f"{job['id']}.json", copy.deepcopy(dict(job)))


def progress_job(job, message):
    with _jobs_lock:
        job["progress"] = message
        job.setdefault("logs", []).append({"time": utc_now(), "message": message})
        job["logs"] = job["logs"][-200:]
        if time.monotonic() - job.get("_persist_at", 0) > 1:
            job["_persist_at"] = time.monotonic()
            persist_job(job)


def check_cancel(job):
    if _cancel_events.get(job["id"], threading.Event()).is_set():
        raise InterruptedError("사용자가 작업 중지를 요청했습니다.")


class ModelSettings(BaseModel):
    mode: str = "auto"
    choices: dict[str, str]
    # 리랭커 모델 id, 또는 ""(사용 안 함). 이전 화면이 보내던 불리언도 받는다(true = API 리랭커).
    rerank: bool | str = Field("", max_length=100)


class ModelAction(BaseModel):
    model_id: str


class OCRRequest(BaseModel):
    document_id: str
    page_start: int = Field(1, ge=1)
    page_end: int = Field(1, ge=1)
    dpi: int = Field(150, ge=100, le=300)


def new_job(kind: str, model_id: str, worker, inputs=None, *, synchronous=False) -> dict:
    with _jobs_lock:
        if any(j["kind"] == kind and j["model_id"] == model_id and j["status"] in {"queued", "running"} for j in JOBS.values()):
            raise HTTPException(409, "같은 모델의 작업이 이미 진행 중입니다.")
        job = {"id": uuid.uuid4().hex, "kind": kind, "model_id": model_id, "status": "queued", "progress": "대기", "pages": [],
               "created_at": utc_now(), "started_at": None, "finished_at": None, "inputs": inputs or {},
               "name": "", "notes": "", "logs": [], "cancellable": not synchronous}
        JOBS[job["id"]] = job
        if kind == "index" and job["inputs"].get("version_id"):
            job["version_id"] = job["inputs"]["version_id"]
        _cancel_events[job["id"]] = threading.Event()
        persist_job(job)

    def run():
        timer = StageTimer()
        job.update(status="running", started_at=timer.started_utc)
        progress_job(job, "작업 시작")
        try:
            check_cancel(job)
            worker(job)
            check_cancel(job)
            job.update(status="complete", progress="완료")
        except InterruptedError as exc:
            job.update(status="cancelled", error=str(exc), progress="중지됨")
        except Exception as exc:
            job.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            job["resources"] = timer.finish()
            job["finished_at"] = job["resources"]["finished_utc"]
            if kind == "ocr" and job.get("output"):
                request_log = Path(job["output"]) / "requests.jsonl"
                if request_log.exists():
                    recorded = UsageMetrics()
                    recorded.events = [json.loads(line) for line in request_log.read_text().splitlines() if line.strip()]
                    job["api_usage"] = recorded.summary()
            if kind == "index" and job.get("database"):
                stage = read_json(METRICS_DIR / job["id"] / f"index-{Path(job['database']).name}.json")
                if stage:
                    job["child_process"] = stage
                    job["api_usage"] = stage.get("api_usage")
            job.pop("_persist_at", None)
            if job.get("version_id"):
                versions.update(job["version_id"], status="ready" if job["status"] == "complete" else job["status"],
                                finished_at=job["finished_at"], job_id=job["id"], error=job.get("error", ""))
            persist_job(job)
            if job.get("output"):
                write_json(Path(job["output"]) / "report.json", job)
            control.expires = 0
    if synchronous:
        run()
    else:
        threading.Thread(target=run, daemon=True, name=f"model-{kind}-{job['id'][:8]}").start()
    return dict(job)


def action_route(model_id: str) -> dict:
    entry = next((e for e in control.catalog()["entries"] if e["id"] == model_id), None)
    if not entry:
        raise HTTPException(404, "등록된 모델이 아닙니다.")
    from model_control import api_key
    entry = {**entry, "api_key": api_key(entry)}
    try:
        require_gpu(entry)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return entry


@router.get("/api/system/status")
async def hardware_status():
    import asyncio
    return await asyncio.to_thread(inventory)


@router.get("/api/models")
async def models_view(refresh: bool = False):
    import asyncio
    view = await asyncio.to_thread(control.view, refresh)
    import demo_mode
    if demo_mode.enabled():   # 오프라인 데모: 질문에 실제로 쓰는 CPU 대체 모델과 합성데이터 DB 를 보여 준다
        demo_routes = {"chat": demo_mode.CHAT_ROUTE, "vision": demo_mode.CHAT_ROUTE, "embedding": demo_mode.EMBED_ROUTE}
        view = {**view, "effective": {**view.get("effective", {}), **demo_routes}, "rerank": demo_mode.RERANK_ROUTE,
                "database": demo_mode.database(), "demo": True}
    return view


@router.put("/api/models/settings")
async def save_settings(req: ModelSettings):
    import asyncio
    def worker(job):
        job["result"] = control.save(req.mode, req.choices, req.rerank)
    job = await asyncio.to_thread(new_job, "settings", ", ".join(req.choices.values()), worker,
        {"mode": req.mode, "choices": req.choices, "rerank": req.rerank}, synchronous=True)
    if job["status"] != "complete":
        raise HTTPException(400, job["error"])
    return await asyncio.to_thread(control.view)


@router.post("/api/models/prepare")
async def prepare_model(req: ModelAction):
    route = action_route(req.model_id)
    if route["provider"] != "ollama":
        raise HTTPException(400, "이 버튼은 Ollama 모델 다운로드용입니다. API/vLLM은 설정된 서버에서 준비하세요.")
    def worker(job):
        with httpx.Client(timeout=600) as client:
            with client.stream("POST", ollama_base(route["endpoint"]) + "/api/pull",
                               json={"model": route["model"], "stream": True}) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    check_cancel(job)
                    if not line:
                        continue
                    data = json.loads(line)
                    if data.get("error"):
                        raise ValueError(data["error"])
                    job.update(completed_bytes=data.get("completed"), total_bytes=data.get("total"))
                    progress_job(job, data.get("status", "다운로드"))
    return new_job("download", req.model_id, worker, {"model": route["model"], "provider": route["provider"], "endpoint": route["endpoint"], "model_revision": route.get("digest")})


@router.post("/api/models/test")
async def test_model(req: ModelAction):
    import asyncio
    route = action_route(req.model_id)
    def work(request_metrics):
        timer = StageTimer()
        if "embedding" in route["roles"]:
            from rag_index import FuriosaClient
            client = FuriosaClient(metrics=request_metrics, embedding_endpoint=route["endpoint"], embedding_model=route["model"],
                                   embedding_provider="ollama" if route["provider"] == "ollama" else "openai")
            client.embed_headers = {"Authorization": f"Bearer {route['api_key']}"} if route["api_key"] else {}
            vectors = asyncio.run(client.embed(["국방 정책 문서 검색 연결 검사"]))
            return {"ok": True, "dimension": len(vectors[0]), "model": route["model"], "resources": timer.finish()}
        if "rerank" in route["roles"]:
            from rag_index import FuriosaClient
            scores = FuriosaClient(metrics=request_metrics).rerank(
                "북한 특수작전군 병력 규모", ["북한 특수작전군 병력은 20만여 명으로 평가된다.", "국방부 청사 주차장 이용 안내"], route=route)
            ordered = "관련 문서를 더 높게 평가함" if scores[0] > scores[1] else "관련 문서를 더 높게 평가하지 못함"
            return {"ok": scores[0] > scores[1], "model": route["model"], "resources": timer.finish(),
                    "message": f"관련 {scores[0]:.3f} / 무관 {scores[1]:.3f} · {ordered}"}
        if route["provider"] == "paddle":
            return {"ok": True, "model": route["label"], "message": "OCR 샘플 페이지로 인식 결과를 확인하세요."}
        response = chat(route, [{"role": "user", "content": "준비되었습니다. 라고만 답해."}], 64, request_metrics)
        return {"ok": True, "model": route["model"], "answer": response["choices"][0]["message"]["content"],
                "usage": response.get("usage"), "local_metrics": response.get("local_metrics"), "resources": timer.finish()}
    try:
        def recorded(job):
            request_metrics = UsageMetrics(ROOT / "data/model-jobs" / f"{job['id']}-requests.jsonl")
            try:
                job["result"] = work(request_metrics)
            finally:
                job["api_usage"] = request_metrics.summary()
        job = await asyncio.to_thread(new_job, "test", req.model_id, recorded,
            {"model": route["model"], "provider": route["provider"], "endpoint": route["endpoint"]}, synchronous=True)
        if job["status"] != "complete":
            raise HTTPException(502, job["error"])
        return {**job["result"], "job_id": job["id"]}
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(502, str(exc)) from exc


@router.get("/api/models/jobs")
async def model_jobs():
    with _jobs_lock:
        current = {key: dict(value) for key, value in JOBS.items()}
        for path in (ROOT / "data/model-jobs").glob("*.json"):
            if path.stem not in current:
                try:
                    current[path.stem] = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
        for job in current.values():
            resources = job.get("resources", {})
            job.setdefault("created_at", resources.get("started_utc"))
            job.setdefault("started_at", resources.get("started_utc"))
            job.setdefault("finished_at", resources.get("finished_utc"))
            job.setdefault("inputs", {k: job[k] for k in ("document", "model", "provider", "database") if k in job})
        return [{k: v for k, v in job.items() if k not in {"pages", "logs", "_persist_at"}} for job in sorted(current.values(),
                key=lambda j: j.get("created_at") or "", reverse=True)]


@router.get("/api/models/jobs/{job_id}")
async def model_job(job_id: str):
    import asyncio
    with _jobs_lock:
        if job_id in JOBS:
            job = copy.deepcopy(dict(JOBS[job_id]))
        else:
            job = None
    if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        raise HTTPException(404, "작업을 찾을 수 없습니다.")
    path = ROOT / "data/model-jobs" / f"{job_id}.json"
    if job is None and path.exists():
        job = json.loads(path.read_text())
    if job is None:
        raise HTTPException(404, "작업을 찾을 수 없습니다.")
    if job.get("kind") == "ocr" and not job.get("document_id"):
        def resolve_original():
            source = job.get("inputs", {}).get("source_path")
            if job.get("pages"):
                page = job["pages"][0]
                source = source or page.get("metrics", {}).get("metrics", {}).get("path")
                if job.get("output"):
                    source = source or read_json(Path(job["output"]) / f"p{page['page']:04d}.json").get("source")
            documents = pdf_documents()
            found = [d for d in documents if d["path"] == source] if source else [d for d in documents if d["name"] == job.get("document")]
            if len(found) == 1:
                job["document_id"] = found[0]["id"]
        await asyncio.to_thread(resolve_original)
    for key, resource in (("created_at", "started_utc"), ("started_at", "started_utc"), ("finished_at", "finished_utc")):
        job.setdefault(key, job.get("resources", {}).get(resource))
    return {k: v for k, v in job.items() if not k.startswith("_")}


@router.patch("/api/models/jobs/{job_id}")
async def edit_model_job(job_id: str, req: HistoryEdit):
    job = await model_job(job_id)
    with _jobs_lock:
        job = JOBS.get(job_id, job)
        job.update(name=req.name, notes=req.notes)
        persist_job(job)
    return job


@router.post("/api/models/jobs/{job_id}/stop")
async def stop_model_job(job_id: str):
    job = JOBS.get(job_id)
    if not job or job["status"] not in {"queued", "running"} or not job.get("cancellable"):
        raise HTTPException(409, "중지 가능한 실행 중인 작업이 아닙니다.")
    _cancel_events[job_id].set()
    progress_job(job, "중지 요청 · 진행 중인 모델 요청이 끝나면 중지합니다.")
    return {"ok": True}


@router.get("/api/models/jobs/{job_id}/report")
async def job_report(job_id: str):
    job = await model_job(job_id)
    return Response(json.dumps({k: v for k, v in job.items() if not k.startswith("_")}, ensure_ascii=False, indent=2),
                    media_type="application/json", headers={"Content-Disposition": f'attachment; filename="job-{job_id}.json"'})


async def restore_model_jobs():
    """서버 시작 때(app.lifespan) 부른다."""
    import asyncio
    # A terminated worker is not silently presented as still running after a restart.
    for path in (ROOT / "data/model-jobs").glob("*.json"):
        saved = read_json(path)
        if saved.get("status") in {"queued", "running"} and saved.get("id") not in JOBS:
            saved.update(status="interrupted", progress="서버 재시작으로 중단됨", finished_at=utc_now(), cancellable=False)
            write_json(path, saved)
            if saved.get("version_id"):
                versions.update(saved["version_id"], status="interrupted", finished_at=saved["finished_at"])
    # CLI-built indexes also belong in the operation timeline when actual build metadata exists.
    for version in await asyncio.to_thread(versions.versions):
        if not version.get("imported") or version.get("job_id"):
            continue
        metadata = read_json(Path(version["path"]) / "index_metadata.json")
        if not metadata.get("stats"):
            continue
        identifier = hashlib.sha256((version["path"] + str(version.get("created_at"))
            + str(version["dataset"].get("sha256"))).encode()).hexdigest()[:32]
        target = ROOT / "data/model-jobs" / f"{identifier}.json"
        if not target.exists():
            write_json(target, {"id": identifier, "kind": "index", "name": version["name"], "notes": "기존 CLI 색인 기록",
                "model_id": version["embedding"]["model"], "status": "complete" if version["status"] == "ready" else "failed",
                "created_at": version.get("created_at"), "started_at": version.get("created_at"),
                "finished_at": version.get("finished_at"), "progress": "기존 색인 기록 가져옴", "pages": [], "cancellable": False,
                "inputs": {"model": version["embedding"], "dataset": version["dataset"], "database": version["path"], "version_id": version["id"]},
                "database": version["path"], "resources": metadata["stats"].get("resources", {}), "stats": metadata["stats"], "imported": True})
        versions.update(version["id"], job_id=identifier)


@router.get("/api/vector/versions")
async def vector_versions():
    import asyncio
    def view():
        records = versions.versions()
        try:
            current = control.database(control.route("embedding", require_ready=False)).get("path")
        except ValueError:
            current = None
        return [{**v, "in_use": v["path"] == current} for v in records]
    return await asyncio.to_thread(view)


@router.get("/api/vector/datasets")
async def vector_datasets():
    import asyncio
    return await asyncio.to_thread(versions.datasets)


@router.patch("/api/vector/versions/{version_id}")
async def edit_vector_version(version_id: str, req: HistoryEdit):
    try:
        versions.versions()
        versions.update(version_id, name=req.name, notes=req.notes)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True}


@router.post("/api/vector/versions/{version_id}/activate")
async def activate_vector_version(version_id: str):
    import asyncio
    def work():
        route = control.route("embedding", require_ready=False)
        return versions.activate(version_id, route)
    try:
        value = await asyncio.to_thread(work)
        new_job("activate", value["embedding"]["model"], lambda job: job.update(result={"version_id": value["id"]}),
                {"version_id": value["id"], "database": value["path"], "dataset": value["dataset"]}, synchronous=True)
        return value
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/models/index")
async def build_model_index(req: IndexRequest = IndexRequest()):
    import asyncio
    try:
        route = await asyncio.to_thread(action_route, req.model_id) if req.model_id else await asyncio.to_thread(control.route, "embedding")
        if "embedding" not in route["roles"] or not route.get("ready"):
            raise ValueError("사용 가능한 임베딩 모델을 선택하세요.")
        datasets = await asyncio.to_thread(versions.datasets)
        dataset = next((d for d in datasets if d["id"] == req.dataset_id), None) if req.dataset_id else next(
            (d for d in datasets if d["path"] == str(Path(os.getenv("RAG_DATASET_DIR", "dataset/rebuild-20261010")).resolve())), None)
        if not dataset:
            raise ValueError("등록된 데이터셋을 선택하세요.")
        version = await asyncio.to_thread(versions.create, dataset["id"], req.dataset_sha256 or dataset["sha256"], route, req.name, req.notes)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    def worker(job):
        job.update(database=version["path"], version_id=version["id"])
        versions.update(version["id"], status="building", job_id=job["id"])
        progress_job(job, "벡터DB 새 버전 구축 시작")
        command = [sys.executable, str(ROOT / "build_vectordb.py"), "--stage", "index",
                   "--dataset", version["dataset"]["snapshot_path"], "--db", version["path"], "--embedding-endpoint", route["endpoint"],
                   "--embedding-model", route["model"], "--embedding-provider", "ollama" if route["provider"] == "ollama" else "openai",
                   "--metrics-dir", str(METRICS_DIR / job["id"])]
        env = {**os.environ, "EMBED_API_KEY": route["api_key"]}
        with subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as proc:
            def watch():
                while proc.poll() is None:
                    if _cancel_events[job["id"]].wait(.5):
                        proc.terminate()
                        return
            threading.Thread(target=watch, daemon=True).start()
            for line in proc.stdout:
                progress_job(job, line.strip()[-500:])
            check_cancel(job)
            if proc.wait():
                raise RuntimeError("벡터DB 생성 실패. 단계별 성능 기록과 마지막 로그를 확인하세요.")
        job["stats"] = json.loads((Path(version["path"]) / "build_stats.json").read_text())
        metadata_path = Path(version["path"]) / "index_metadata.json"
        metadata = read_json(metadata_path)
        metadata.update(version_id=version["id"], dataset_version=version["dataset"]["version"],
                        model_revision=version["model_revision"], parent_id=version["parent_id"])
        write_json(metadata_path, metadata)
    try:
        return new_job("index", route["id"], worker, {"model": route["model"], "provider": route["provider"],
            "endpoint": route["endpoint"], "dataset": version["dataset"], "version_id": version["id"], "database": version["path"]})
    except HTTPException:
        versions.update(version["id"], status="failed", error="동일 모델의 색인 작업이 이미 진행 중")
        raise


def pdf_documents() -> list[dict]:
    global _pdf_cache, _pdf_stamp
    with _pdf_lock:
        roots = sorted((ROOT / "data").glob("runs*"))
        manifests = [p for root in roots for p in root.glob("*/documents.jsonl")]
        stamp = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in manifests)
        if _pdf_cache is not None and stamp == _pdf_stamp:
            return _pdf_cache
        from dataset_builder import load_documents, select_files
        docs, seen = [], set()
        for document in [d for root in roots for d in load_documents(root)]:
            for source in select_files(document, include_en=False):
                path = Path(source["path"])
                if path in seen or not path.exists() or path.suffix.lower() != ".pdf":
                    continue
                seen.add(path)
                try:
                    with pymupdf.open(path) as pdf:
                        count = len(pdf)
                    docs.append({"id": hashlib.sha256(str(path).encode()).hexdigest()[:20], "name": source["name"],
                                 "title": document.get("title", ""), "pages": count, "path": str(path), "sha256": source.get("sha256", "")})
                except (OSError, RuntimeError):
                    continue
        _pdf_cache = docs
        _pdf_stamp = stamp
        return docs


@router.get("/api/ocr/documents")
async def ocr_documents():
    import asyncio
    return [{k: v for k, v in d.items() if k not in {"path", "sha256"}} for d in await asyncio.to_thread(pdf_documents)]


def find_pdf(document_id: str):
    document = next((d for d in pdf_documents() if d["id"] == document_id), None)
    if not document:
        raise HTTPException(404, "등록된 원문을 찾을 수 없습니다.")
    return document


@router.get("/api/ocr/documents/{document_id}/pdf")
async def original_pdf(document_id: str):
    import asyncio
    document = await asyncio.to_thread(find_pdf, document_id)
    return FileResponse(document["path"], media_type="application/pdf", headers={"Content-Disposition": "inline"})


@router.get("/api/ocr/documents/{document_id}/pages/{page}")
async def original_page(document_id: str, page: int, dpi: int = 120):
    import asyncio
    def render():
        document = find_pdf(document_id)
        if not 1 <= page <= document["pages"] or not 72 <= dpi <= 200:
            raise HTTPException(400, "올바른 PDF 페이지와 해상도를 선택하세요.")
        with pymupdf.open(document["path"]) as pdf:
            return pdf[page-1].get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False).tobytes("png")
    return Response(await asyncio.to_thread(render), media_type="image/png")


@router.post("/api/ocr/start")
async def start_ocr(req: OCRRequest):
    import asyncio
    try:
        route = control.route("ocr")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    document = next((d for d in await asyncio.to_thread(pdf_documents) if d["id"] == req.document_id), None)
    if not document or not req.page_start <= req.page_end <= document["pages"] or req.page_end - req.page_start >= 10:
        raise HTTPException(400, "등록된 PDF에서 1~10쪽의 올바른 페이지 범위를 선택하세요.")
    def worker(job):
        from ocr_scanned import PROMPT
        out = ROOT / "dataset/ocr-workbench" / job["id"]
        out.mkdir(parents=True, exist_ok=True)
        job.update(model=route["model"], provider=route["provider"], document=document["name"],
                   document_id=document["id"], page_start=req.page_start, page_end=req.page_end, dpi=req.dpi, output=str(out))
        if route["provider"] == "paddle":
            from ocr_local import file_hash
            sha = document["sha256"] or file_hash(Path(document["path"]))
            pages = [{"path": document["path"], "name": document["name"], "sha256": sha, "key": sha[:16],
                      "page": p, "n_pages": document["pages"]} for p in range(req.page_start, req.page_end + 1)]
            manifest = out / "manifest.json"
            write_json(manifest, {"dpi": req.dpi, "pages": pages})
            gpu = inventory()["gpu"]["devices"][-1]["index"]
            result = subprocess.run([str(ROOT / ".venv-ocr/bin/python"), str(ROOT / "ocr_local.py"), "run",
                "--backend", "paddle", "--manifest", str(manifest), "--device", f"gpu:{gpu}", "--language", route["model"],
                "--out", str(out)], capture_output=True, text=True, cwd=ROOT, timeout=600)
            if result.returncode:
                raise RuntimeError(result.stderr[-500:])
            for page in pages:
                check_cancel(job)
                base = out / page["key"] / f"p{page['page']:04d}"
                job["pages"].append({"page": page["page"], "text": base.with_suffix(".md").read_text(),
                                     "metrics": json.loads(base.with_suffix(".json").read_text())})
        else:
            request_metrics = UsageMetrics(out / "requests.jsonl")
            with pymupdf.open(document["path"]) as pdf:
                for p in range(req.page_start, req.page_end + 1):
                    check_cancel(job)
                    progress_job(job, f"PDF {p} / {req.page_end}쪽 인식 중")
                    timer = StageTimer()
                    png = pdf[p-1].get_pixmap(dpi=req.dpi, colorspace=pymupdf.csRGB, alpha=False).tobytes("png")
                    response = chat(route, [{"role": "user", "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
                        {"type": "text", "text": PROMPT}]}], 4096, request_metrics, operation="ocr")
                    text = response["choices"][0]["message"]["content"]
                    page = {"page": p, "text": text, "usage": response.get("usage"), "resources": timer.finish()}
                    if response["choices"][0].get("finish_reason") == "length":
                        page["incomplete"] = True
                        job["pages"].append(page)
                        (out / f"p{p:04d}.draft.md").write_text(text, encoding="utf-8")
                        raise ValueError("전사가 출력 상한에서 잘렸습니다. 표시된 초안의 반복·누락을 확인하고 다른 OCR 모델로 비교하세요.")
                    job["pages"].append(page)
                    (out / f"p{p:04d}.md").write_text(text, encoding="utf-8")
                    write_json(out / f"p{p:04d}.json", {**page, "model": route["model"], "provider": route["provider"],
                               "source": document["path"], "dpi": req.dpi})
            job["api_usage"] = request_metrics.summary()
    return new_job("ocr", route["id"], worker, {"document_id": document["id"], "document": document["name"],
        "source_path": document["path"], "page_start": req.page_start, "page_end": req.page_end, "dpi": req.dpi,
        "model": route["model"], "provider": route["provider"], "model_revision": route.get("digest")})

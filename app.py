from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import re
import shutil
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

import bm25_store
import chat_history
import manifest
import rag_settings
import security
from crawl_policy import build_policy
from crawler import run_crawl
from llm import test_llm
from models import CrawlConfig, DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT, DEFAULT_LLM_MODEL

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_RUN_ROOT = BASE_DIR / "data" / "runs"
DEFAULT_RUN_ROOT.mkdir(parents=True, exist_ok=True)
# 이전 버전 documents.csv는 원문 전체(수십만 자)를 한 칸에 담고 있어 기본 한도(131072)를 넘는다.
csv.field_size_limit(2**31 - 1)

logger = logging.getLogger(__name__)
# API 문서도 /api 아래에 두어 로그인·역할 판정을 거치게 한다(관리자 전용).
app = FastAPI(title="MND Policy Archive Builder", version="1.0.0", docs_url="/api/docs", redoc_url=None,
              openapi_url="/api/openapi.json")
app.middleware("http")(security.auth_middleware)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
from model_api import router as model_router
app.include_router(model_router)
from history_api import router as history_router
app.include_router(history_router)
from eval_api import router as eval_router
app.include_router(eval_router)
from auth_api import router as auth_router
app.include_router(auth_router)


class StartRequest(BaseModel):
    start_url: str = "https://www.mnd.go.kr/mnd/173/subview.do"
    output_root: str = str(DEFAULT_RUN_ROOT)
    category: str = "전체"
    year_start: int | None = Field(None, ge=1900, le=2100)
    year_end: int | None = Field(None, ge=1900, le=2100)
    headless: bool = True
    overwrite: bool = False
    max_pages: int = Field(0, ge=0, le=10000)
    max_items: int = Field(0, ge=0, le=100000)
    delay_sec: float = Field(1.2, ge=0.2, le=60)
    timeout_ms: int = Field(30000, ge=5000, le=180000)
    convert_to_pdf: bool = True
    enable_rag: bool = True
    chunk_size: int = Field(1200, ge=200, le=20000)
    chunk_overlap: int = Field(150, ge=0, le=5000)
    use_llm: bool = False
    llm_endpoint: str = DEFAULT_LLM_ENDPOINT
    llm_api_key: str = ""
    llm_model: str = DEFAULT_LLM_MODEL
    use_selected_model: bool = True

    @model_validator(mode="after")
    def validate_year_range(self):
        if (self.year_start is None) != (self.year_end is None) or (self.year_start is not None and self.year_start > self.year_end):
            raise ValueError("시작·종료 연도를 함께 지정하고 시작 연도를 종료 연도 이하로 설정하세요.")
        return self


class LLMTestRequest(BaseModel):
    endpoint: str = DEFAULT_LLM_ENDPOINT
    api_key: str = ""
    model: str = DEFAULT_LLM_MODEL


class Job:
    def __init__(self, job_id: str, config: CrawlConfig, job_dir: Path):
        self.job_id = job_id
        self.config = config
        self.job_dir = job_dir
        self.status = "QUEUED"
        self.created_at = datetime.now().astimezone().isoformat(timespec="seconds")
        self.finished_at = ""
        self.logs: list[dict[str, str]] = []
        self.progress: dict[str, Any] = {"processed": 0, "ok": 0, "partial": 0, "failed": 0, "skipped": 0, "attachments": 0, "chunks": 0, "page": 1, "current": "대기"}
        self.stop_event = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.error = ""
        self.name = ""
        self.notes = ""
        self.started_at = ""

    def public(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "job_dir": str(self.job_dir),
            "config": self.config.public_dict(),
            "progress": self.progress,
            "logs": self.logs[-250:],
            "error": self.error,
            "name": self.name, "notes": self.notes, "started_at": self.started_at,
            "artifacts": self.artifacts(),
        }

    def artifacts(self) -> dict[str, bool]:
        return {
            "documents_csv": (self.job_dir / "documents.csv").exists(),
            "documents_jsonl": (self.job_dir / "documents.jsonl").exists(),
            "rag_chunks_jsonl": (self.job_dir / "rag_chunks.jsonl").exists(),
            "run_log": (self.job_dir / "run.log").exists(),
            "performance_json": (self.job_dir / "performance.json").exists(),
            "filtered_documents_jsonl": (self.job_dir / "filtered_documents.jsonl").exists(),
        }


JOBS: dict[str, Job] = {}


def persist_crawl(job):
    from performance import write_json
    write_json(job.job_dir / "job_status.json", job.public())
    write_json(BASE_DIR / "data/crawl-jobs" / f"{job.job_id}.json", {"job_dir": str(job.job_dir)})


@app.on_event("startup")
async def restore_finished_crawls():
    # 완료 작업은 서버 재시작 뒤에도 웹 결과와 다운로드 링크를 복구한다.
    from dataclasses import fields
    allowed = {f.name for f in fields(CrawlConfig)}
    paths = set((BASE_DIR / "data").glob("runs*/*/job_config.json"))
    paths.update((BASE_DIR / "data").glob("runs*/*/job_status.json"))
    for pointer in (BASE_DIR / "data/crawl-jobs").glob("*.json"):
        try:
            paths.add(Path(json.loads(pointer.read_text())["job_dir"]) / "job_status.json")
        except (OSError, ValueError, KeyError):
            continue
    folders = sorted({p.parent for p in paths if p.exists()}, key=lambda p: p.stat().st_mtime)
    for folder in folders:
        try:
            path = folder / "job_status.json"
            if path.exists():
                saved = json.loads(path.read_text())
            else:
                # Legacy runs have no terminal state: do not pretend a crawl completed.
                saved = {"job_id": folder.name, "status": "IMPORTED", "config": json.loads((folder / "job_config.json").read_text()),
                         "created_at": "", "finished_at": "", "logs": [], "error": "", "progress": {}}
                log = folder / "run.log"
                if log.exists():
                    lines = log.read_text(errors="replace").splitlines()
                    saved["logs"] = [{"time": line.split(" ", 1)[0], "level": "INFO", "message": line}
                                     for line in lines[-250:]]
                    if lines and "T" in lines[0].split(" ", 1)[0]:
                        saved["created_at"] = lines[0].split(" ", 1)[0]
                source = folder / "documents.jsonl"
                if source.exists():
                    rows = [json.loads(line) for line in source.read_text().splitlines() if line.strip()]
                    saved["progress"] = {"processed": len(rows), "ok": sum(r.get("status") == "OK" for r in rows),
                        "partial": sum(r.get("status") == "PARTIAL" for r in rows), "failed": sum(r.get("status") == "FAILED" for r in rows),
                        "attachments": sum(len(r.get("attachments") or []) for r in rows)}
            if saved["status"] in {"RUNNING", "QUEUED"}:
                saved.update(status="INTERRUPTED", error="서버 재시작으로 중단되었습니다. 설정을 불러와 새 수집을 시작하세요.")
            config = {k: v for k, v in saved["config"].items() if k in allowed}
            config["llm_api_key"] = ""
            job = Job(saved["job_id"], CrawlConfig(**config), folder)
            for key in ("status", "created_at", "started_at", "finished_at", "progress", "logs", "error", "name", "notes"):
                if key in saved:
                    setattr(job, key, saved[key])
            JOBS[job.job_id] = job
            persist_crawl(job)
        except (OSError, ValueError, KeyError, TypeError):
            continue


async def _run_job(job: Job):
    from performance import StageTimer, write_json
    timer = StageTimer()
    job.status = "RUNNING"
    job.started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    persist_crawl(job)
    log_file = job.job_dir / "run.log"

    async def emit(level: str, message: str):
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        item = {"time": stamp, "level": level, "message": message}
        job.logs.append(item)
        job.logs = job.logs[-1000:]
        with log_file.open("a", encoding="utf-8") as f:
            f.write(f"{stamp} [{level}] {message}\n")

    async def progress(data: dict[str, Any]):
        job.progress.update(data)
        persist_crawl(job)

    try:
        counters = await run_crawl(job.config, job.job_dir, job.stop_event, emit, progress)
        job.progress.update(counters)
        job.status = "STOPPED" if job.stop_event.is_set() else "COMPLETED"
    except Exception as e:
        job.status = "FAILED"
        job.error = repr(e)
        await emit("ERROR", f"작업 전체 실패: {e!r}")
    finally:
        job.finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
        write_json(job.job_dir / "performance.json", {"status": job.status, "job_id": job.job_id,
            "year_start": job.config.year_start, "year_end": job.config.year_end,
            "counters": job.progress, "resources": timer.finish(), "error": job.error,
            "llm_enabled": job.config.use_llm, "model_tokens": 0 if not job.config.use_llm else None})
        persist_crawl(job)
        try:
            # 전역 매니페스트(중복·개정판)를 새 수집분까지 반영해 다시 만든다. 실패해도 수집 결과는 유지한다.
            await asyncio.to_thread(manifest.write_manifest, BASE_DIR / "data")
        except Exception:  # 매니페스트는 다시 만들 수 있다. 어떤 오류든 수집 결과에는 영향을 주지 않는다.
            logger.exception("전역 매니페스트 갱신 실패")


@app.get("/", response_class=HTMLResponse)
async def index():
    return (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")


@app.get("/health")
async def health():
    return {"ok": True, "service": "mnd-policy-archive"}


@app.post("/api/jobs/start")
async def start_job(req: StartRequest):
    values = req.model_dump(exclude={"use_selected_model"})
    if req.use_llm and req.use_selected_model:
        from model_control import control
        try:
            route = await asyncio.to_thread(control.route, "chat")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        values.update(llm_endpoint=route["endpoint"], llm_model=route["model"],
                      llm_api_key=route["api_key"], llm_provider=route["provider"])
    try:
        security.validate_start_url(req.start_url)
        output_root = security.resolve_output_root(req.output_root, BASE_DIR / "data")
        if req.use_llm and not req.use_selected_model:
            security.validate_llm_endpoint(req.llm_endpoint, await asyncio.to_thread(security.allowed_llm_endpoints))
        # 시작 주소가 robots.txt 등으로 막혀 있으면 작업을 만들기 전에 알려 준다.
        allowed = await build_policy(req.delay_sec).check(req.start_url)
        if not allowed.allowed:
            raise ValueError(f"수집 정책 차단: {allowed.reason}")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    cfg = CrawlConfig(**values)
    if cfg.chunk_overlap >= cfg.chunk_size:
        raise HTTPException(400, "chunk_overlap은 chunk_size보다 작아야 한다.")
    if cfg.use_llm and (not cfg.llm_endpoint or not cfg.llm_model):
        raise HTTPException(400, "LLM 사용 시 endpoint와 model이 필요하다.")

    job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    job_dir = output_root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "job_config.json").write_text(json.dumps(cfg.public_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    job = Job(job_id, cfg, job_dir)
    JOBS[job_id] = job
    persist_crawl(job)
    job.task = asyncio.create_task(_run_job(job))
    return job.public()


@app.get("/api/jobs")
async def list_jobs():
    return [j.public() for j in sorted(JOBS.values(), key=lambda j: j.created_at, reverse=True)]


class CrawlHistoryEdit(BaseModel):
    name: str = Field("", max_length=200)
    notes: str = Field("", max_length=4000)


@app.patch("/api/jobs/{job_id}")
async def edit_crawl(job_id: str, req: CrawlHistoryEdit):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없습니다.")
    job.name, job.notes = req.name, req.notes
    persist_crawl(job)
    return job.public()


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없다.")
    return job.public()


@app.post("/api/jobs/{job_id}/stop")
async def stop_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없다.")
    job.stop_event.set()
    return {"ok": True, "message": "중지 요청을 전달했다."}


@app.get("/api/jobs/{job_id}/documents")
async def job_documents(job_id: str, limit: int = 200):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없다.")
    path = job.job_dir / "documents.csv"
    if not path.exists():
        return []
    rows = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        for i, row in enumerate(csv.DictReader(f)):
            # 대시보드 응답 크기 제한: 원문은 길이만 보여준다.
            # 이전 버전 CSV에는 original_text_chars 열이 없고 원문 전체가 들어 있다.
            row["original_text_chars"] = int(row.get("original_text_chars") or len(row.get("original_text") or ""))
            row.pop("original_text", None)
            rows.append(row)
            if len(rows) >= min(limit, 1000):
                break
    return rows


@app.get("/api/jobs/{job_id}/artifact/{name}")
async def get_artifact(job_id: str, name: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없다.")
    mapping = {
        "documents.csv": job.job_dir / "documents.csv",
        "documents.jsonl": job.job_dir / "documents.jsonl",
        "rag_chunks.jsonl": job.job_dir / "rag_chunks.jsonl",
        "run.log": job.job_dir / "run.log",
        "job_config.json": job.job_dir / "job_config.json",
        "performance.json": job.job_dir / "performance.json",
        "filtered_documents.jsonl": job.job_dir / "filtered_documents.jsonl",
        "job_status.json": job.job_dir / "job_status.json",
    }
    path = mapping.get(name)
    if not path or not path.exists():
        raise HTTPException(404, "파일이 없다.")
    return FileResponse(path, filename=path.name)


@app.get("/api/jobs/{job_id}/archive.zip")
async def archive_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없다.")
    archive_base = job.job_dir.parent / f"{job.job_id}_archive"
    zip_path = Path(str(archive_base) + ".zip")
    if not zip_path.exists() or zip_path.stat().st_mtime < job.job_dir.stat().st_mtime:
        if zip_path.exists():
            zip_path.unlink()
        shutil.make_archive(str(archive_base), "zip", root_dir=job.job_dir)
    return FileResponse(zip_path, filename=zip_path.name)


@app.post("/api/llm/test")
async def llm_test(req: LLMTestRequest):
    endpoint = req.endpoint or DEFAULT_LLM_ENDPOINT
    try:
        security.validate_llm_endpoint(endpoint, await asyncio.to_thread(security.allowed_llm_endpoints))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # .env의 API 키는 .env가 가리키는 엔드포인트에만 쓴다. 다른 엔드포인트를 요청했는데
    # 키를 비웠다면 그 키를 보내지 않는다 — 그러지 않으면 공격자가 endpoint만 자기 서버로
    # 바꿔 보내서 서버가 가진 진짜 LLM_API_KEY를 Authorization 헤더로 받아갈 수 있다(SSRF).
    api_key = req.api_key or (DEFAULT_LLM_API_KEY if endpoint == DEFAULT_LLM_ENDPOINT else "")
    return await test_llm(endpoint, api_key, req.model or DEFAULT_LLM_MODEL)


# ---------------------------------------------------------------------------
# RAG 질의응답
# ---------------------------------------------------------------------------

RAG_DB_DIR = Path(os.getenv("RAG_DB_DIR") or str(BASE_DIR / "vectordb"))
RAG_DATASET_DIR = Path(os.getenv("RAG_DATASET_DIR") or str(BASE_DIR / "dataset"))
RAG_FIGURES_DIR = Path(os.getenv("RAG_FIGURES_DIR") or str(RAG_DATASET_DIR / "figures"))
FIGURE_ID_RE = re.compile(r"^[0-9a-f]{20}$")
_engine = None
_engine_lock = threading.Lock()
_managed_engines = {}


def _get_managed_engine(route, database):
    from model_api import metrics
    from rag_index import FuriosaClient
    from rag_answer import AnswerEngine
    key = database["path"]
    with _engine_lock:
        if key not in _managed_engines:
            client = FuriosaClient(metrics=metrics, embedding_endpoint=route["endpoint"], embedding_model=route["model"],
                                   embedding_provider="ollama" if route["provider"] == "ollama" else "openai")
            client.embed_headers = {"Authorization": f"Bearer {route['api_key']}"} if route.get("api_key") else {}
            _managed_engines[key] = AnswerEngine(Path(key), client)
        return _managed_engines[key]


def _get_engine():
    """검색 엔진은 무거워(색인 로드·형태소 분석기) 한 번만 만든다.
    Qdrant 로컬 모드는 한 프로세스만 폴더를 열 수 있어, 서버 실행 중에는 rag_index.py CLI를 함께 쓸 수 없다."""
    global _engine
    with _engine_lock:
        if _engine is None:
            if not (RAG_DB_DIR / "qdrant").exists() or not bm25_store.exists(RAG_DB_DIR):
                raise HTTPException(503, "검색 색인이 없다. dataset_builder.py → rag_index.py build 를 먼저 실행한다.")
            from rag_answer import AnswerEngine
            _engine = AnswerEngine(RAG_DB_DIR)
        return _engine


@app.on_event("startup")
async def _warm_rag() -> None:
    # 첫 질문이 느리지 않도록 색인을 미리 올린다(없으면 조용히 건너뜀)
    def warm():
        from model_control import control
        route = control.route("embedding")
        database = control.database(route)
        if database["ready"]:
            _get_managed_engine(route, database)
    threading.Thread(target=lambda: _safe(warm), daemon=True).start()


@app.on_event("shutdown")
async def _close_rag() -> None:
    with _engine_lock:
        for engine in _managed_engines.values():
            engine.close()
        _managed_engines.clear()


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


class AskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    # 근거 수. 생략하면 관리자 설정의 형식별 근거 수를 쓴다.
    k: int | None = Field(None, ge=1, le=20)
    year: int | None = None
    style: Literal["report", "brief"] = "report"
    # 한 화면에서 이어진 질문을 묶는 값(대화 기록 분석용). 브라우저가 만든다.
    session_id: str = Field("", max_length=64, pattern=r"^[A-Za-z0-9_-]*$")


def _ask_runtime(style: str):
    """질문에 쓸 검색 엔진과 모델 경로. 준비되지 않은 것이 있으면 ValueError/HTTPException 으로 알린다."""
    from model_control import control
    settings = control.settings()
    routes = {role: control.route(role, settings, require_ready=role != "vision") for role in ("embedding", "chat", "vision")}
    database = control.database(routes["embedding"])
    if not database["ready"]:
        raise HTTPException(409, "선택한 임베딩 모델의 벡터DB가 없습니다. 장비·모델 탭에서 벡터DB를 생성하세요.")
    local_answer = any(routes[r]["provider"] != "api" for r in ("chat", "vision"))
    # 리랭커를 골랐는데 준비되지 않았으면 조용히 건너뛰지 않고 알린다(ValueError → 400).
    reranker = control.rerank_route(settings)
    # 답변 길이·근거 수·근거당 글자 수 등은 관리자 설정(rag_settings)에서 온다. 로컬 모델의 문맥은 8,192토큰이라
    # 기본값은 실측(근거 8개×700자가 약 2,900토큰)에 맞춰 보고서에 근거당 1,000자를 준다.
    runtime = {**routes, "rerank": reranker or False, "database": database.get("path", ""),
               **rag_settings.runtime_values(rag_settings.store.load(), style, local_answer)}
    return _get_managed_engine(routes["embedding"], database), runtime


def _decorate(result: dict, runtime: dict) -> dict:
    """화면이 쓰는 값을 덧붙인다: 도표 이미지 주소, 사용한 리랭커."""
    sources = [{**s, "image_url": f"/api/figures/{s['figure_id']}" if s.get("figure_id") else ""}
               for s in result.get("sources", [])]
    return {**result, "sources": sources, "reranker": runtime["rerank"]["model"] if runtime["rerank"] else ""}


ANSWER_FAILED = "답변 생성에 실패했습니다. 모델 서버 상태를 확인하세요."


def _asker(request: Request) -> dict:
    return getattr(request.state, "principal", None) or {}


def _remember(req: AskRequest, runtime: dict, result: dict | None, error: str = "", who: dict | None = None) -> str:
    """질문과 답을 대화 기록에 남긴다. 기록에 실패해도 답변은 그대로 나간다."""
    request = {"question": req.question.strip(), "year": req.year, "style": req.style, "k": req.k or runtime.get("k"),
               "session_id": req.session_id, "username": (who or {}).get("username", ""), "user_id": (who or {}).get("id", "")}
    try:
        return chat_history.store.record(request, result, runtime, error)
    except Exception:
        logger.exception("대화 기록 저장 실패")
        return ""


@app.post("/api/ask")
async def ask(req: AskRequest, request: Request):
    who = _asker(request)
    try:
        engine, runtime = await asyncio.to_thread(_ask_runtime, req.style)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except Exception:
        logger.exception("질의응답 준비 실패")
        await asyncio.to_thread(_remember, req, {}, None, ANSWER_FAILED, who)
        raise HTTPException(502, ANSWER_FAILED)
    try:
        res = await asyncio.to_thread(engine.answer, req.question.strip(), req.k or runtime["k"], req.year, True, runtime, req.style)
    except ValueError as e:
        await asyncio.to_thread(_remember, req, runtime, None, str(e), who)
        raise HTTPException(400, str(e)) from e
    except Exception:
        logger.exception("질의응답 처리 실패")
        await asyncio.to_thread(_remember, req, runtime, None, ANSWER_FAILED, who)
        raise HTTPException(502, ANSWER_FAILED)
    res = _decorate(res, runtime)
    return {**res, "history_id": await asyncio.to_thread(_remember, req, runtime, res, "", who)}


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/ask/stream")
async def ask_stream(req: AskRequest, request: Request):
    """답변을 생성되는 대로 보낸다(Server-Sent Events): sources → delta… → done, 실패하면 error."""
    who = _asker(request)
    try:
        engine, runtime = await asyncio.to_thread(_ask_runtime, req.style)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    def events():
        try:
            for event in engine.answer_stream(req.question.strip(), req.k or runtime["k"], req.year, True, runtime, req.style):
                name = event["event"]
                body = {k: v for k, v in event.items() if k != "event"}
                if name in {"sources", "done"}:
                    body = _decorate(body, runtime)
                if name == "done":
                    body = {**body, "history_id": _remember(req, runtime, body, "", who)}
                yield _sse(name, body)
        except ValueError as e:
            _remember(req, runtime, None, str(e), who)
            yield _sse("error", {"detail": str(e)})
        except Exception:
            logger.exception("질의응답 처리 실패")
            _remember(req, runtime, None, ANSWER_FAILED, who)
            yield _sse("error", {"detail": ANSWER_FAILED})

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _answer_models() -> dict:
    """지금 답변에 쓰는 모델이 로컬인지와 그 문맥 크기. 모델 설정에 문제가 있으면 모르는 것으로 둔다."""
    from model_control import control
    settings = control.settings()
    routes = [_safe(lambda role=role: control.route(role, settings, require_ready=False)) for role in ("chat", "vision")]
    chat_route = routes[0] or {}
    return {"local": any(r and r["provider"] != "api" for r in routes),
            "context_tokens": chat_route.get("context"), "chat_model": chat_route.get("model", "")}


def _rag_settings_view() -> dict:
    from rag_answer import STYLES
    settings, models = rag_settings.store.load(), _answer_models()
    return {"settings": settings.model_dump(), "defaults": rag_settings.RagSettings().model_dump(),
            "customized": rag_settings.store.customized(), "problem": rag_settings.store.problem(), "fields": rag_settings.field_specs(), "models": models,
            "budget": rag_settings.budget(settings, local=models["local"], context_tokens=models["context_tokens"],
                                          prompt_chars={style: len(prompt) for style, prompt in STYLES.items()})}


@app.get("/api/rag/settings")
async def get_rag_settings():
    return await asyncio.to_thread(_rag_settings_view)


@app.put("/api/rag/settings")
async def save_rag_settings(req: rag_settings.RagSettings):
    """값의 범위와 서로 맞는지는 RagSettings 가 검사한다(어긋나면 422). 다음 질문부터 적용된다."""
    await asyncio.to_thread(rag_settings.store.save, req)
    return await asyncio.to_thread(_rag_settings_view)


@app.delete("/api/rag/settings")
async def reset_rag_settings():
    await asyncio.to_thread(rag_settings.store.reset)
    return await asyncio.to_thread(_rag_settings_view)


@app.get("/api/figures/{figure_id}")
async def figure_image(figure_id: str):
    if not FIGURE_ID_RE.match(figure_id):
        raise HTTPException(400, "잘못된 도표 ID")
    path = RAG_FIGURES_DIR / f"{figure_id}.png"
    if not path.exists():
        from version_store import store
        path = next((Path(d["path"]) / "figures" / f"{figure_id}.png" for d in store.datasets()
                     if (Path(d["path"]) / "figures" / f"{figure_id}.png").exists()), path)
    if not path.exists():
        raise HTTPException(404, "도표 이미지가 없다.")
    return FileResponse(path, media_type="image/png")


@app.get("/api/rag/status")
async def rag_status(request: Request):
    from model_control import control
    try:
        route = await asyncio.to_thread(control.route, "embedding", require_ready=False)
        database = control.database(route)
    except ValueError:
        database = {"ready": False}
    from version_store import store
    dataset = database.get("dataset") or next((d for d in await asyncio.to_thread(store.datasets)
        if d["sha256"] == database.get("dataset_sha256")), {})
    stats_path = Path(dataset.get("snapshot_path") or dataset.get("path") or database.get("dataset_path") or RAG_DATASET_DIR) / "build_stats.json"
    stats = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.exists() else {}
    titles = dataset.get("titles") or sorted({f["title"] for f in stats.get("files", [])})
    years = sorted({int(y) for t in titles for y in re.findall(r"(19[5-9]\d|20[0-4]\d)", t)}, reverse=True)
    status = {
        "index_ready": database["ready"],
        "engine_loaded": database.get("path") in _managed_engines,
        "documents": titles,
        "years": years,
        "chunks": database.get("points", 0),
        "figure_chunks": stats.get("figure_chunks", 0),
    }
    # 색인 경로·데이터셋 내역은 운영 정보다. 질의응답만 쓰는 계정에는 주지 않는다.
    return {**status, "database": database} if _asker(request).get("role") == "admin" else status


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "127.0.0.1")
    security.check_bind(host)
    uvicorn.run("app:app", host=host, port=int(os.getenv("PORT", "8000")), reload=False)

from __future__ import annotations

import asyncio
import csv
import json
import os
import re
import shutil
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from crawler import run_crawl
from llm import test_llm
from models import CrawlConfig, DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT, DEFAULT_LLM_MODEL

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_RUN_ROOT = BASE_DIR / "data" / "runs"
DEFAULT_RUN_ROOT.mkdir(parents=True, exist_ok=True)
# 이전 버전 documents.csv는 원문 전체(수십만 자)를 한 칸에 담고 있어 기본 한도(131072)를 넘는다.
csv.field_size_limit(2**31 - 1)

app = FastAPI(title="MND Policy Archive Builder", version="1.0.0")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


class StartRequest(BaseModel):
    start_url: str = "https://www.mnd.go.kr/mnd/173/subview.do"
    output_root: str = str(DEFAULT_RUN_ROOT)
    category: str = "전체"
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
            "artifacts": self.artifacts(),
        }

    def artifacts(self) -> dict[str, bool]:
        return {
            "documents_csv": (self.job_dir / "documents.csv").exists(),
            "documents_jsonl": (self.job_dir / "documents.jsonl").exists(),
            "rag_chunks_jsonl": (self.job_dir / "rag_chunks.jsonl").exists(),
            "run_log": (self.job_dir / "run.log").exists(),
        }


JOBS: dict[str, Job] = {}


async def _run_job(job: Job):
    job.status = "RUNNING"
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


@app.get("/", response_class=HTMLResponse)
async def index():
    return (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")


@app.get("/health")
async def health():
    return {"ok": True, "service": "mnd-policy-archive"}


@app.post("/api/jobs/start")
async def start_job(req: StartRequest):
    cfg = CrawlConfig(**req.model_dump())
    if cfg.chunk_overlap >= cfg.chunk_size:
        raise HTTPException(400, "chunk_overlap은 chunk_size보다 작아야 한다.")
    if cfg.use_llm and (not cfg.llm_endpoint or not cfg.llm_model):
        raise HTTPException(400, "LLM 사용 시 endpoint와 model이 필요하다.")

    job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    root = Path(cfg.output_root).expanduser().resolve()
    job_dir = root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "job_config.json").write_text(json.dumps(cfg.public_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    job = Job(job_id, cfg, job_dir)
    JOBS[job_id] = job
    job.task = asyncio.create_task(_run_job(job))
    return job.public()


@app.get("/api/jobs")
async def list_jobs():
    return [j.public() for j in list(JOBS.values())[-30:]][::-1]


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
    return await test_llm(
        req.endpoint or DEFAULT_LLM_ENDPOINT,
        req.api_key or DEFAULT_LLM_API_KEY,
        req.model or DEFAULT_LLM_MODEL,
    )


# ---------------------------------------------------------------------------
# RAG 질의응답
# ---------------------------------------------------------------------------

RAG_DB_DIR = BASE_DIR / "vectordb"
RAG_DATASET_DIR = BASE_DIR / "dataset"
FIGURE_ID_RE = re.compile(r"^[0-9a-f]{20}$")
_engine = None
_engine_lock = threading.Lock()


def _get_engine():
    """검색 엔진은 무거워(색인 로드·형태소 분석기) 한 번만 만든다.
    Qdrant 로컬 모드는 한 프로세스만 폴더를 열 수 있어, 서버 실행 중에는 rag_index.py CLI를 함께 쓸 수 없다."""
    global _engine
    with _engine_lock:
        if _engine is None:
            if not (RAG_DB_DIR / "qdrant").exists() or not (RAG_DB_DIR / "bm25.pkl").exists():
                raise HTTPException(503, "검색 색인이 없다. dataset_builder.py → rag_index.py build 를 먼저 실행한다.")
            from rag_answer import AnswerEngine
            _engine = AnswerEngine(RAG_DB_DIR)
        return _engine


@app.on_event("startup")
async def _warm_rag() -> None:
    # 첫 질문이 느리지 않도록 색인을 미리 올린다(없으면 조용히 건너뜀)
    if (RAG_DB_DIR / "bm25.pkl").exists():
        threading.Thread(target=lambda: _safe(_get_engine), daemon=True).start()


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


class AskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    k: int = Field(6, ge=1, le=10)
    year: int | None = None


@app.post("/api/ask")
async def ask(req: AskRequest):
    engine = await asyncio.to_thread(_get_engine)
    try:
        res = await asyncio.to_thread(engine.answer, req.question.strip(), req.k, req.year)
    except Exception as e:
        raise HTTPException(502, f"답변 생성 실패: {e!r}")
    for s in res["sources"]:
        s["image_url"] = f"/api/figures/{s['figure_id']}" if s.get("figure_id") else ""
    return res


@app.get("/api/figures/{figure_id}")
async def figure_image(figure_id: str):
    if not FIGURE_ID_RE.match(figure_id):
        raise HTTPException(400, "잘못된 도표 ID")
    path = RAG_DATASET_DIR / "figures" / f"{figure_id}.png"
    if not path.exists():
        raise HTTPException(404, "도표 이미지가 없다.")
    return FileResponse(path, media_type="image/png")


@app.get("/api/rag/status")
async def rag_status():
    stats_path = RAG_DATASET_DIR / "build_stats.json"
    stats = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.exists() else {}
    titles = sorted({f["title"] for f in stats.get("files", [])})
    years = sorted({int(y) for t in titles for y in re.findall(r"(19[5-9]\d|20[0-4]\d)", t)}, reverse=True)
    return {
        "index_ready": (RAG_DB_DIR / "bm25.pkl").exists(),
        "engine_loaded": _engine is not None,
        "documents": titles,
        "years": years,
        "chunks": stats.get("chunks", 0),
        "figure_chunks": stats.get("figure_chunks", 0),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=False)

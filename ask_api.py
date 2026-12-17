"""질의응답 API: 질문(일반·실시간), RAG 조정값, 도표 이미지, 색인 상태. 검색 엔진은 벡터DB마다 한 번만 올린다."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

import chat_history
import demo_mode
import rag_settings

BASE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger(__name__)
router = APIRouter()

RAG_DATASET_DIR = Path(os.getenv("RAG_DATASET_DIR") or str(BASE_DIR / "dataset"))
RAG_FIGURES_DIR = Path(os.getenv("RAG_FIGURES_DIR") or str(RAG_DATASET_DIR / "figures"))
FIGURE_ID_RE = re.compile(r"^[0-9a-f]{20}$")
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
                                   embedding_provider=route["provider"] if route["provider"] in {"ollama", "offline"} else "openai")
            client.embed_headers = {"Authorization": f"Bearer {route['api_key']}"} if route.get("api_key") else {}
            _managed_engines[key] = AnswerEngine(Path(key), client)
        return _managed_engines[key]



def warm() -> None:
    """서버 시작 때(app.lifespan) 부른다."""
    # 첫 질문이 느리지 않도록 색인을 미리 올린다(없으면 조용히 건너뜀)
    def warm():
        if demo_mode.enabled():
            route, database = demo_mode.EMBED_ROUTE, demo_mode.database()
        else:
            from model_control import control
            route = control.route("embedding")
            database = control.database(route)
        if database["ready"]:
            _get_managed_engine(route, database)
    threading.Thread(target=lambda: _safe(warm), daemon=True).start()


def close() -> None:
    """서버 종료 때(app.lifespan) 부른다."""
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
    if demo_mode.enabled():
        return _demo_runtime(style)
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


def _demo_runtime(style: str):
    """오프라인 데모 모드: 합성데이터 벡터DB와 CPU 대체 모델(demo_mode)을 쓴다."""
    database = demo_mode.database()
    if not database["ready"]:
        raise HTTPException(409, "합성데이터 벡터DB가 없습니다. scripts/make_synthetic_data.py 로 만드세요.")
    routes = {"embedding": demo_mode.EMBED_ROUTE, "chat": demo_mode.CHAT_ROUTE, "vision": demo_mode.CHAT_ROUTE}
    runtime = {**routes, "rerank": demo_mode.RERANK_ROUTE, "database": database["path"],
               **rag_settings.runtime_values(rag_settings.store.load(), style, False)}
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


@router.post("/api/ask")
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
    history_id = await asyncio.to_thread(_remember, req, runtime, res, "", who)
    return {k: v for k, v in {**res, "history_id": history_id}.items() if k != "withheld"}


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/api/ask/stream")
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
                    body.pop("withheld", None)  # 관리자 전용 기록에는 남기고 질의응답 응답에서는 제외한다.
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
    if demo_mode.enabled():
        return {"local": False, "context_tokens": None, "chat_model": demo_mode.CHAT_ROUTE["model"]}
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


@router.get("/api/rag/settings")
async def get_rag_settings():
    return await asyncio.to_thread(_rag_settings_view)


@router.put("/api/rag/settings")
async def save_rag_settings(req: rag_settings.RagSettings):
    """값의 범위와 서로 맞는지는 RagSettings 가 검사한다(어긋나면 422). 다음 질문부터 적용된다."""
    await asyncio.to_thread(rag_settings.store.save, req)
    return await asyncio.to_thread(_rag_settings_view)


@router.delete("/api/rag/settings")
async def reset_rag_settings():
    await asyncio.to_thread(rag_settings.store.reset)
    return await asyncio.to_thread(_rag_settings_view)


@router.get("/api/figures/{figure_id}")
async def figure_image(figure_id: str):
    if not FIGURE_ID_RE.match(figure_id):
        raise HTTPException(400, "잘못된 도표 ID")
    path = RAG_FIGURES_DIR / f"{figure_id}.png"
    if not path.exists() and demo_mode.enabled():
        path = demo_mode.DATASET_DIR / "figures" / f"{figure_id}.png"
    if not path.exists():
        from version_store import store
        path = next((Path(d["path"]) / "figures" / f"{figure_id}.png" for d in store.datasets()
                     if (Path(d["path"]) / "figures" / f"{figure_id}.png").exists()), path)
    if not path.exists():
        raise HTTPException(404, "도표 이미지가 없다.")
    return FileResponse(path, media_type="image/png")


@router.get("/api/rag/status")
async def rag_status(request: Request):
    from model_control import control
    try:
        if demo_mode.enabled():
            database = await asyncio.to_thread(demo_mode.database)
        else:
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
        "demo": demo_mode.enabled(),
    }
    # 색인 경로·데이터셋 내역은 운영 정보다. 질의응답만 쓰는 계정에는 주지 않는다.
    return {**status, "database": database} if _asker(request).get("role") == "admin" else status

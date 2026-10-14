"""대화 기록 API: 목록·검색, 상세, 삭제, 통계, JSONL 내보내기."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import chat_history
import eval_cases

router = APIRouter()


@router.get("/api/history")
async def list_history(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), q: str = Query("", max_length=200),
                       status: Literal["", "answered", "not_found", "error"] = "",
                       rating: Literal["", "up", "down", "unrated"] = ""):
    return await asyncio.to_thread(chat_history.store.list, limit, offset, q, status, rating)


@router.get("/api/history/stats")
async def history_stats():
    return await asyncio.to_thread(chat_history.store.stats)


@router.get("/api/history/export")
async def export_history(format: Literal["records", "training"] = "records", approved: bool = False):
    name = f"chat-history-{format}{'-approved' if approved else ''}-{datetime.now():%Y%m%d-%H%M}.jsonl"
    return StreamingResponse(chat_history.store.export(format, approved), media_type="application/x-ndjson",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/api/history/{turn_id}")
async def get_history(turn_id: str):
    turn = await asyncio.to_thread(chat_history.store.get, turn_id)
    if turn is None:
        raise HTTPException(404, "기록이 없습니다.")
    return {**turn, "eval_case_id": await asyncio.to_thread(eval_cases.store.case_for_turn, turn_id)}


class Feedback(BaseModel):
    # up: 좋은 답, down: 아쉬운 답, null: 평가 지우기
    rating: Literal["up", "down"] | None
    note: str = Field("", max_length=2000)
    corrected_answer: str = Field("", max_length=20000)


@router.put("/api/history/{turn_id}/feedback")
async def save_feedback(turn_id: str, req: Feedback, request: Request):
    who = getattr(request.state, "principal", None) or {}
    rating = chat_history.RATINGS[req.rating] if req.rating else None
    if who.get("role") != "admin":   # 일반 유저는 자기가 받은 답만 평가한다. 남의 기록은 있는지도 알려 주지 않는다.
        turn = await asyncio.to_thread(chat_history.store.get, turn_id)
        if turn is None or not who.get("id") or turn["user_id"] != who["id"]:
            raise HTTPException(404, "기록이 없습니다.")
        # 고친 답은 재학습의 정답이 되므로 관리자만 적는다. 유저는 평가를 남기든 지우든 고친 답을 건드리지 못한다.
        if not await asyncio.to_thread(chat_history.store.rate, turn_id, rating, req.note):
            raise HTTPException(404, "기록이 없습니다.")
        return {"id": turn_id, "rating": rating}
    if not await asyncio.to_thread(chat_history.store.feedback, turn_id, rating, req.note, req.corrected_answer):
        raise HTTPException(404, "기록이 없습니다.")
    return await get_history(turn_id)


# ---- 내 기록(일반 유저도 쓴다: security.USER_API_PATHS) --------------------------
# 자기 질문과 답, 근거, 자기 평가만 준다. 관리자의 검수·고친 답과 실행 정보(모델·DB 경로)는 주지 않는다.
MY_SUMMARY = ("id", "created_at", "question", "status", "user_rating")
MY_DETAIL = ("id", "created_at", "question", "answer", "status", "style", "year", "sources", "cited", "user_rating", "user_note")


def _account_id(request: Request) -> str:
    who = getattr(request.state, "principal", None) or {}
    if not who.get("id"):
        raise HTTPException(400, "계정으로 로그인했을 때만 볼 수 있습니다.")
    return who["id"]


@router.get("/api/my/history")
async def my_history(request: Request, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), q: str = Query("", max_length=200)):
    found = await asyncio.to_thread(chat_history.store.list, limit, offset, q, "", "", _account_id(request))
    return {"total": found["total"], "items": [{k: t[k] for k in MY_SUMMARY} for t in found["items"]]}


@router.get("/api/my/history/{turn_id}")
async def my_turn(turn_id: str, request: Request):
    user_id = _account_id(request)
    turn = await asyncio.to_thread(chat_history.store.get, turn_id)
    if turn is None or turn["user_id"] != user_id:
        raise HTTPException(404, "기록이 없습니다.")
    return {k: turn.get(k) for k in MY_DETAIL}


@router.delete("/api/history/{turn_id}")
async def delete_history(turn_id: str):
    if not await asyncio.to_thread(chat_history.store.delete, turn_id):
        raise HTTPException(404, "기록이 없습니다.")
    return {"ok": True}

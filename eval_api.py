"""평가셋 API: 대화 기록을 평가 항목으로 올리고, 지금 설정으로 다시 실행해 기준 답과 비교한다."""
from __future__ import annotations

import asyncio
import threading

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import chat_history
import eval_cases

router = APIRouter()
_start_lock = threading.Lock()


class PromoteRequest(BaseModel):
    turn_id: str = Field(min_length=1, max_length=64)


class RunRequest(BaseModel):
    name: str = Field("", max_length=200)


@router.get("/api/eval/cases")
async def list_cases():
    return await asyncio.to_thread(eval_cases.store.cases)


@router.post("/api/eval/cases")
async def promote_case(req: PromoteRequest):
    turn = await asyncio.to_thread(chat_history.store.get, req.turn_id)
    if turn is None:
        raise HTTPException(404, "기록이 없습니다.")
    try:
        return await asyncio.to_thread(eval_cases.store.promote, turn)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/api/eval/cases/{case_id}")
async def delete_case(case_id: str):
    if not await asyncio.to_thread(eval_cases.store.delete_case, case_id):
        raise HTTPException(404, "평가 항목이 없습니다.")
    return {"ok": True}


def _answer(case: dict) -> tuple[dict, dict]:
    """질의응답 탭과 같은 경로로 답한다(지금 고른 모델·벡터DB·관리자 설정). 대화 기록에는 남기지 않는다."""
    import ask_api
    engine, runtime = ask_api._ask_runtime(case["style"])
    return engine.answer(case["question"], runtime["k"], case["year"], True, runtime, case["style"]), runtime


@router.get("/api/eval/runs")
async def list_runs():
    return await asyncio.to_thread(eval_cases.store.runs)


@router.post("/api/eval/runs")
async def start_run(req: RunRequest = RunRequest()):
    evals = eval_cases.store

    def start() -> dict:
        with _start_lock:
            if eval_cases.ACTIVE:
                raise HTTPException(409, "이미 진행 중인 평가 실행이 있습니다.")
            cases = evals.cases()
            if not cases:
                raise HTTPException(400, "평가셋이 비어 있습니다. 대화 기록에서 평가셋에 추가하세요.")
            run_id = evals.create_run(req.name or "이름 없는 실행")
        threading.Thread(target=eval_cases.run_cases, args=(evals, run_id, cases, _answer), daemon=True).start()
        return {"id": run_id, "total": len(cases)}

    return await asyncio.to_thread(start)


@router.get("/api/eval/runs/{run_id}")
async def get_run(run_id: str):
    run = await asyncio.to_thread(eval_cases.store.run, run_id)
    if run is None:
        raise HTTPException(404, "실행 기록이 없습니다.")
    return run


@router.delete("/api/eval/runs/{run_id}")
async def delete_run(run_id: str):
    if run_id in eval_cases.ACTIVE:
        raise HTTPException(409, "진행 중인 실행은 지울 수 없습니다.")
    if not await asyncio.to_thread(eval_cases.store.delete_run, run_id):
        raise HTTPException(404, "실행 기록이 없습니다.")
    return {"ok": True}

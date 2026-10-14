"""평가셋 API: 대화 기록을 평가 항목으로 올리고, 지금 설정으로 다시 실행해 기준 답과 비교한다."""
from __future__ import annotations

import asyncio
import threading

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import chat_history
import eval_candidates
import eval_cases

router = APIRouter()
_start_lock = threading.Lock()


class PromoteRequest(BaseModel):
    turn_id: str = Field(min_length=1, max_length=64)


class RunRequest(BaseModel):
    name: str = Field("", max_length=200)


class GenerateRequest(BaseModel):
    n: int = Field(60, ge=0, le=300)
    refusals: bool = True


class CandidateReview(BaseModel):
    action: Literal["approve", "reject"]
    question: str = Field("", max_length=500)
    answer: str = Field("", max_length=20000)
    note: str = Field("", max_length=2000)


# 후보 만들기는 몇 분 걸린다(로컬 모델이 청크마다 질문을 쓴다). 한 번에 하나만 돌린다.
_generation: dict = {"running": False, "done": 0, "total": 0, "report": None, "error": ""}


@router.get("/api/eval/candidates")
async def list_candidates(status: Literal["pending", "approved", "rejected"] = "pending"):
    # 상태를 먼저 떠 둔다. 목록을 읽은 뒤에 뜨면, 그 사이 끝난 생성이 '끝남'으로 보이면서 마지막 후보는 목록에 빠진다
    # (화면은 끝났으면 다시 읽지 않는다).
    generation = dict(_generation)
    items = await asyncio.to_thread(eval_candidates.store.items, status)
    return {"counts": await asyncio.to_thread(eval_candidates.store.counts), "items": items, "generation": generation}


@router.post("/api/eval/candidates/generate")
async def generate_candidates(req: GenerateRequest):
    # 확인과 표시 사이에 await 가 없어 이벤트 루프 안에서 한 요청만 통과한다.
    if _generation["running"]:
        raise HTTPException(409, "이미 후보를 만들고 있습니다.")
    _generation.update(running=True, done=0, total=req.n, report=None, error="")
    try:
        chunks, ask, model = await asyncio.to_thread(eval_candidates.local_generator)
    except ValueError as exc:
        _generation.update(running=False)
        raise HTTPException(400, str(exc)) from exc

    def work() -> None:
        try:
            report = eval_candidates.generate(eval_candidates.store, chunks, req.n, ask, model, refusals=req.refusals,
                                              progress=lambda done, total: _generation.update(done=done, total=total))
            _generation.update(report=report)
        except Exception as exc:
            _generation.update(error=str(exc))
        finally:
            _generation.update(running=False)
    threading.Thread(target=work, daemon=True).start()
    return dict(_generation)


@router.put("/api/eval/candidates/{candidate_id}")
async def review_candidate(candidate_id: str, req: CandidateReview, request: Request):
    reviewer = (getattr(request.state, "principal", None) or {}).get("username") or "-"
    try:
        result = await asyncio.to_thread(eval_candidates.store.review, candidate_id, req.action, reviewer, req.question, req.answer, req.note)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "후보가 없습니다.")
    return result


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

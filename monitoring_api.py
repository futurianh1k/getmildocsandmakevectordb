"""운영 감시 API(관리자 전용: security.USER_API_PATHS 에 없다). 점검 결과는 monitoring.py 가 data/monitoring/ 에 남긴다."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query

import monitoring

router = APIRouter()
ROOT = monitoring.ROOT


@router.get("/api/monitoring")
async def current():
    return await asyncio.to_thread(monitoring.status, ROOT)


@router.post("/api/monitoring/check")
async def check_now():
    """타이머를 기다리지 않고 지금 점검한다."""
    await asyncio.to_thread(monitoring.check, ROOT)
    return await asyncio.to_thread(monitoring.status, ROOT)


@router.get("/api/monitoring/daily")
async def daily(days: int = Query(7, ge=1, le=90)):
    return await asyncio.to_thread(monitoring.daily, ROOT, None, days)


@router.get("/api/monitoring/alerts")
async def alerts(limit: int = Query(100, ge=1, le=1000)):
    return await asyncio.to_thread(monitoring.alert_log, ROOT, limit)

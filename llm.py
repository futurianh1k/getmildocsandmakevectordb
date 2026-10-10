from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urljoin

import httpx


def _chat_url(endpoint: str) -> str:
    ep = endpoint.strip().rstrip("/")
    if ep.endswith("/chat/completions"):
        return ep
    if ep.endswith("/v1"):
        return ep + "/chat/completions"
    if "/v1/" in ep:
        return ep + "/chat/completions"
    return ep + "/v1/chat/completions"


def _strip_json_fence(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


async def test_llm(endpoint: str, api_key: str, model: str, timeout: float = 20.0) -> dict[str, Any]:
    if not endpoint or not model:
        return {"ok": False, "message": "endpoint와 model은 필수이다."}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "연결 확인이다. OK만 출력하라."}],
        "temperature": 0,
        "max_tokens": 8,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            r = await client.post(_chat_url(endpoint), headers=headers, json=payload)
        if r.status_code >= 400:
            return {"ok": False, "message": f"HTTP {r.status_code}: {r.text[:500]}"}
        data = r.json()
        msg = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        return {"ok": True, "message": msg or "연결 성공"}
    except Exception as e:
        return {"ok": False, "message": repr(e)}


async def enrich_metadata(
    endpoint: str,
    api_key: str,
    model: str,
    title: str,
    current: dict[str, str],
    page_text: str,
    document_text: str,
    timeout: float = 45.0,
    provider: str = "api",
) -> dict[str, str]:
    """선택한 API/Ollama/vLLM으로 누락 메타데이터/목차만 보강한다."""
    if not endpoint or not model:
        return current

    system = (
        "너는 대한민국 공공문서 메타데이터 정규화 도우미다. 추측하지 말고 제공된 텍스트에 명시된 정보만 사용한다. "
        "반드시 JSON 객체만 출력한다. 키는 department, publication_date, category, toc 이다. "
        "확인할 수 없는 값은 빈 문자열로 둔다. 목차는 원문 순서를 유지하고 줄바꿈 문자열로 반환한다."
    )
    limit = 2500 if provider != "api" else 7000
    user = f"""문서 제목: {title}
현재 추출값: {json.dumps(current, ensure_ascii=False)}

웹 상세 페이지 텍스트:
{page_text[:limit]}

문서 원문 앞부분:
{document_text[:limit]}
"""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0,
        "max_tokens": 1200,
    }
    try:
        import asyncio
        from ai_transport import chat
        from model_api import metrics
        route = {"model": model, "endpoint": endpoint, "api_key": api_key, "provider": provider,
                 "context": 8192, "roles": ["chat"]}
        data = await asyncio.to_thread(chat, route, payload["messages"], 1200, metrics, "metadata")
        content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        parsed = json.loads(_strip_json_fence(content))
        out = dict(current)
        for key in ("department", "publication_date", "category", "toc"):
            val = parsed.get(key)
            if (not out.get(key)) and isinstance(val, str):
                out[key] = val.strip()
        return out
    except Exception:
        return current

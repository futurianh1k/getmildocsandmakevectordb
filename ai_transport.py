"""Role-specific OpenAI/vLLM and native Ollama requests with actual usage metrics."""
from __future__ import annotations

import json
import threading
import time
from typing import Iterator

import httpx

from hardware import inventory

_gpu_lock = threading.Lock()
_validated: dict[tuple[str, str], float] = {}


def headers(route: dict) -> dict:
    key = route.get("api_key", "")
    return {"Authorization": f"Bearer {key}"} if key else {}


def ollama_base(endpoint: str) -> str:
    return endpoint.rstrip("/").removesuffix("/v1")


def require_gpu(route: dict) -> None:
    if route["provider"] != "api" and not inventory()["local_ai_allowed"]:
        raise ValueError("GPU를 사용할 수 없습니다. 이 장비는 API 모델만 사용할 수 있습니다.")


def ensure_ollama_gpu(route: dict) -> None:
    """Load without generating a prompt, then reject CPU or partial CPU offload."""
    require_gpu(route)
    key = (route["endpoint"], route["model"])
    with _gpu_lock:
        if _validated.get(key, 0) > time.monotonic():
            return
        base = ollama_base(route["endpoint"])
        with httpx.Client(timeout=180, headers=headers(route)) as http:
            loaded = http.get(base + "/api/ps")
            loaded.raise_for_status()
            matches = [m for m in loaded.json().get("models", []) if m.get("name") == route["model"]]
            if not matches:
                embedding = "embedding" in route.get("roles", []) or "embed" in route["model"] or "bge-" in route["model"]
                response = http.post(base + ("/api/embed" if embedding else "/api/generate"), json={"model": route["model"],
                    **({"input": [], "truncate": False} if embedding else {"stream": False}),
                    "keep_alive": "15m", "options": {"num_ctx": route.get("context", 8192), "num_gpu": 999}})
                response.raise_for_status()
                loaded = http.get(base + "/api/ps")
                loaded.raise_for_status()
                matches = [m for m in loaded.json().get("models", []) if m.get("name") == route["model"]]
            if not matches or not matches[0].get("size") or matches[0].get("size_vram", 0) < matches[0]["size"] * 0.95:
                http.post(base + "/api/generate", json={"model": route["model"], "stream": False, "keep_alive": 0})
                raise ValueError("Ollama 모델이 GPU에 충분히 올라가지 않았습니다. GPU 라이브러리·VRAM·context를 확인하세요. CPU fallback은 사용하지 않습니다.")
        _validated[key] = time.monotonic() + 15


def ollama_messages(messages: list[dict]) -> list[dict]:
    result = []
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            result.append({"role": message["role"], "content": content})
            continue
        texts, images = [], []
        for item in content:
            if item.get("type") == "text":
                texts.append(item["text"])
            elif item.get("type") == "image_url":
                url = item["image_url"]["url"]
                if not url.startswith("data:image/") or ";base64," not in url:
                    raise ValueError("로컬 VLM은 이미지 data URI만 읽습니다.")
                images.append(url.split(",", 1)[1])
            else:
                raise ValueError("지원하지 않는 메시지 형식입니다.")
        result.append({"role": message["role"], "content": "\n".join(texts), **({"images": images} if images else {})})
    return result


def ollama_usage(data: dict, completion: bool = False) -> dict | None:
    prompt = data.get("prompt_eval_count")
    output = data.get("eval_count") if completion else None
    usage = {}
    if isinstance(prompt, int):
        usage["prompt_tokens"] = prompt
    if isinstance(output, int):
        usage["completion_tokens"] = output
    if isinstance(prompt, int) and (not completion or isinstance(output, int)):
        usage["total_tokens"] = prompt + (output or 0)
    return usage or None


def _chat_request(route: dict, messages: list[dict], max_tokens: int, operation: str, stream: bool) -> tuple[str, dict]:
    """공급자별 대화 요청의 주소와 본문. 로컬 Ollama 는 GPU 로딩을 먼저 확인한다."""
    require_gpu(route)
    if route["provider"] == "ollama":
        ensure_ollama_gpu(route)
        return ollama_base(route["endpoint"]) + "/api/chat", {
            "model": route["model"], "messages": ollama_messages(messages), "stream": stream,
            "think": False, "keep_alive": "15m", "options": {"num_ctx": route.get("context", 8192),
                     "num_predict": max_tokens, "temperature": 0, "num_gpu": 999,
                     **({"repeat_penalty": 1.1} if operation == "ocr" else {})}}
    body = {"model": route["model"], "messages": messages, "max_tokens": max_tokens, "temperature": 0}
    if route["provider"] != "api":
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if stream:
        body.update(stream=True, stream_options={"include_usage": True})
    return route["endpoint"].rstrip("/") + "/chat/completions", body


def chat_stream(route: dict, messages: list[dict], max_tokens: int, metrics, operation="chat",
                outcome: dict | None = None) -> Iterator[str]:
    """답변 글을 생성되는 대로 조각으로 내보낸다. 끝나면 사용량을 기록한다.
    outcome 을 주면 끝난 뒤 truncated(길이 상한에 닿아 끊겼는지)를 채운다."""
    if route.get("provider") == "offline":     # 오프라인 데모 모드(demo_mode.py)
        import demo_mode
        yield from demo_mode.chat_stream(route, messages, max_tokens, outcome)
        return
    started, response, usage, finish = time.perf_counter(), None, None, None
    try:
        endpoint, body = _chat_request(route, messages, max_tokens, operation, stream=True)
        with httpx.stream("POST", endpoint, headers=headers(route), timeout=600, json=body) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if route["provider"] == "ollama":
                    if not line.strip():
                        continue
                    data = json.loads(line)
                    piece = data.get("message", {}).get("content") or ""
                    if data.get("done"):
                        usage = ollama_usage(data, completion=True)
                        finish = data.get("done_reason")
                else:
                    if not line.startswith("data:"):
                        continue   # 빈 줄과 ': keep-alive' 같은 주석
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    data = json.loads(payload)
                    usage = data.get("usage") or usage
                    choices = data.get("choices") or [{}]
                    piece = (choices[0].get("delta") or {}).get("content") or ""
                    finish = choices[0].get("finish_reason") or finish
                if piece:
                    yield piece
        if outcome is not None:
            outcome["truncated"] = finish == "length"
        metrics.record(operation=operation, model=route["model"], endpoint=route["endpoint"],
                       seconds=time.perf_counter() - started, usage=usage, http_status=response.status_code)
    except (httpx.HTTPError, ValueError, KeyError):
        metrics.record(operation=operation, model=route["model"], endpoint=route["endpoint"],
                       seconds=time.perf_counter() - started, status="failed",
                       http_status=response.status_code if response is not None else None)
        raise


def chat(route: dict, messages: list[dict], max_tokens: int, metrics, operation="chat") -> dict:
    if route.get("provider") == "offline":     # 오프라인 데모 모드(demo_mode.py)
        import demo_mode
        return demo_mode.chat(route, messages, max_tokens)
    endpoint, body = _chat_request(route, messages, max_tokens, operation, stream=False)
    started, response = time.perf_counter(), None
    try:
        response = httpx.post(endpoint, headers=headers(route), timeout=600, json=body)
        response.raise_for_status()
        data = response.json()
        if route["provider"] == "ollama":
            if not isinstance(data.get("message", {}).get("content"), str):
                raise ValueError("Ollama 응답에 텍스트가 없습니다.")
        elif not isinstance(data.get("choices"), list) or not data["choices"]:
            raise ValueError("모델 응답에 choices가 없습니다.")
        usage = ollama_usage(data, completion=True) if route["provider"] == "ollama" else data.get("usage")
        metrics.record(operation=operation, model=route["model"], endpoint=route["endpoint"],
                       seconds=time.perf_counter() - started, usage=usage, http_status=response.status_code)
        if route["provider"] == "ollama":
            return {"model": route["model"], "choices": [{"message": data["message"],
                    "finish_reason": "length" if data.get("done_reason") == "length" else "stop"}],
                    "usage": usage, "local_metrics": {k: data.get(k) for k in
                        ["total_duration", "load_duration", "prompt_eval_duration", "eval_duration"]}}
        return data
    except (httpx.HTTPError, ValueError, KeyError):
        metrics.record(operation=operation, model=route["model"], endpoint=route["endpoint"],
                       seconds=time.perf_counter() - started, status="failed",
                       http_status=response.status_code if response is not None else None)
        raise

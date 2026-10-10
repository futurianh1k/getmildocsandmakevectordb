"""CUDA 11.8 / Transformers로 단일 LLM을 서빙하는 온프레미스 검증용 서버.

GPU 0: .venv-models/bin/python local_llm_server.py --model Qwen/Qwen3-8B
OpenAI 호환 /v1/chat/completions, 정확한 생성 토큰 수와 GPU 메모리를 반환한다.
"""
from __future__ import annotations

import argparse
import os
import threading
import time
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Local Qwen LLM")
lock = threading.Lock()
engine = None


class ChatRequest(BaseModel):
    model: str
    messages: list[dict]
    max_tokens: int = 1024
    temperature: float = 0
    stream: bool = False
    chat_template_kwargs: dict | None = None


class Engine:
    def __init__(self, model: str, device: str, cache: Path, max_context: int, offline: bool):
        import torch
        if not device.startswith("cuda") or not torch.cuda.is_available():
            raise ValueError("로컬 LLM은 CUDA GPU가 필요합니다. GPU 없는 장비는 웹 UI의 API 모드를 사용하세요.")
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch, self.name, self.device, self.max_context = torch, model, device, max_context
        started = time.perf_counter()
        self.tokenizer = AutoTokenizer.from_pretrained(model, cache_dir=str(cache), local_files_only=offline)
        self.model = AutoModelForCausalLM.from_pretrained(model, cache_dir=str(cache), local_files_only=offline,
                    dtype=torch.bfloat16 if device.startswith("cuda") else torch.float32,
                    attn_implementation="sdpa").to(device).eval()
        if device.startswith("cuda"):
            torch.cuda.synchronize(device)
            torch.cuda.reset_peak_memory_stats(device)
        self.initialization_seconds = time.perf_counter() - started
        self.requests = self.prompt_tokens = self.completion_tokens = 0
        self.generation_seconds = 0.0

    def prepare_inputs(self, request: ChatRequest):
        # Retrieval answers do not need a hidden thinking budget by default.
        thinking = bool((request.chat_template_kwargs or {}).get("enable_thinking", False))
        return self.tokenizer.apply_chat_template(request.messages, tokenize=True, add_generation_prompt=True,
                   return_dict=True, return_tensors="pt", enable_thinking=thinking).to(self.device)

    def chat(self, request: ChatRequest) -> dict:
        inputs = self.prepare_inputs(request)
        prompt_tokens = inputs["input_ids"].shape[1]
        if prompt_tokens + request.max_tokens > self.max_context:
            raise ValueError(f"prompt + max_tokens exceeds context {self.max_context}")
        started = time.perf_counter()
        with self.torch.inference_mode():
            output = self.model.generate(**inputs, max_new_tokens=request.max_tokens,
                                        do_sample=request.temperature > 0,
                                        **({"temperature": request.temperature} if request.temperature > 0 else {}))
        generated = output[0, prompt_tokens:]
        text = self.tokenizer.decode(generated, skip_special_tokens=True).strip()
        seconds = time.perf_counter() - started
        count = len(generated)
        self.requests += 1
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += count
        self.generation_seconds += seconds
        eos = self.model.generation_config.eos_token_id
        eos = eos if isinstance(eos, list) else [eos]
        finished = int(generated[-1]) in eos if count else True
        return {"id": f"local-{time.time_ns()}", "object": "chat.completion", "model": self.name,
                "choices": [{"index": 0, "finish_reason": "stop" if finished else "length",
                             "message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": count, "total_tokens": prompt_tokens + count},
                "local_metrics": {"generation_seconds": seconds, "completion_tokens_per_second": count / seconds}}

    def status(self):
        return {"model": self.name, "device": self.device, "max_context": self.max_context,
                "initialization_seconds": self.initialization_seconds, "requests": self.requests,
                "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                "generation_seconds": self.generation_seconds,
                "peak_gpu_allocated_mib": self.torch.cuda.max_memory_allocated(self.device) / 2**20
                if self.device.startswith("cuda") else None}


def authorize(authorization):
    key = os.getenv("LOCAL_API_KEY")
    if key and authorization != f"Bearer {key}":
        raise HTTPException(401, "API key required")


@app.get("/healthz")
def health(authorization: str | None = Header(default=None)):
    authorize(authorization)
    with lock:
        return engine.status()


@app.get("/v1/models")
def models(authorization: str | None = Header(default=None)):
    authorize(authorization)
    return {"object": "list", "data": [{"id": engine.name, "object": "model", "owned_by": "local"}]}


@app.post("/v1/chat/completions")
def chat(request: ChatRequest, authorization: str | None = Header(default=None)):
    authorize(authorization)
    if request.model != engine.name or request.stream:
        raise HTTPException(400, "Model mismatch or streaming unsupported")
    if not request.messages or not 1 <= request.max_tokens <= engine.max_context or request.temperature < 0:
        raise HTTPException(400, "Invalid messages/token limit/temperature")
    if not getattr(engine, "supports_images", False) and any(not isinstance(m.get("content"), str) for m in request.messages):
        raise HTTPException(400, "This LLM endpoint accepts text only; use a VLM endpoint for images")
    try:
        with lock:
            return engine.chat(request)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        if "out of memory" in str(exc).lower():
            engine.torch.cuda.empty_cache()
            raise HTTPException(503, "GPU memory exhausted; reduce image/context limits or free other models") from exc
        raise


def main():
    global engine
    import uvicorn

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="Qwen/Qwen3-8B")
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--cache", type=Path, default=Path("dataset/model-cache"))
    ap.add_argument("--max-context", type=int, default=8192)
    ap.add_argument("--port", type=int, default=8300)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    if args.max_context < 1:
        ap.error("max-context must be positive")
    args.cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(args.cache.resolve()))
    engine = Engine(args.model, args.device, args.cache, args.max_context, args.offline)
    print(engine.status(), flush=True)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()

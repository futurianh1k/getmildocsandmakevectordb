"""Qwen3 임베딩을 로컬 GPU에서 OpenAI 호환 /v1/embeddings로 제공한다.

.venv-models/bin/python local_embedding_server.py --device cuda:1 --port 8200
모델 캐시는 dataset/model-cache. --offline으로 다운로드 없이 시작할 수 있다.
"""
from __future__ import annotations

import argparse
import os
import threading
import time
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Local Qwen3 Embeddings")
lock = threading.Lock()
engine = None


class EmbeddingRequest(BaseModel):
    model: str
    input: list[str] | str
    encoding_format: str = "float"


class Engine:
    def __init__(self, model: str, device: str, cache: Path, batch: int, max_length: int, offline: bool, release_cache: bool = False):
        import torch
        if not device.startswith("cuda") or not torch.cuda.is_available():
            raise ValueError("로컬 임베딩은 CUDA GPU가 필요합니다. GPU 없는 장비는 API를 사용하세요.")
        from transformers import AutoModel, AutoTokenizer

        self.torch = torch
        self.model_name, self.device, self.batch, self.max_length = model, device, batch, max_length
        self.release_cache = release_cache
        self.requests = self.tokens = self.texts = 0
        self.inference_seconds = 0.0
        started = time.perf_counter()
        self.tokenizer = AutoTokenizer.from_pretrained(model, padding_side="left", cache_dir=str(cache),
                                                        local_files_only=offline)
        dtype = torch.bfloat16 if device.startswith("cuda") else torch.float32
        self.model = AutoModel.from_pretrained(model, torch_dtype=dtype, attn_implementation="sdpa",
                                              cache_dir=str(cache), local_files_only=offline).to(device).eval()
        self.dimension = self.model.config.hidden_size
        if device.startswith("cuda"):
            torch.cuda.synchronize(device)
            torch.cuda.reset_peak_memory_stats(device)
        self.initialization_seconds = time.perf_counter() - started

    def embed(self, texts: list[str]) -> tuple[list[list[float]], int]:
        torch = self.torch
        vectors, tokens = [], 0
        t0 = time.perf_counter()
        with torch.inference_mode():
            for start in range(0, len(texts), self.batch):
                part = texts[start:start + self.batch]
                encoded = self.tokenizer(part, padding=True, truncation=False, return_tensors="pt")
                lengths = encoded["attention_mask"].sum(dim=1)
                if int(lengths.max()) > self.max_length:
                    raise ValueError(f"입력 토큰이 {self.max_length} 상한을 초과했다. 자동 자르기는 수행하지 않는다.")
                tokens += int(lengths.sum())
                encoded = encoded.to(self.device)
                output = self.model(**encoded, use_cache=False)
                # left padding: each row's final token is its last real token.
                pooled = torch.nn.functional.normalize(output.last_hidden_state[:, -1], p=2, dim=1)
                vectors.extend(pooled.float().cpu().tolist())
        self.inference_seconds += time.perf_counter() - t0
        self.requests += 1
        self.tokens += tokens
        self.texts += len(texts)
        if self.release_cache and self.device.startswith("cuda"):
            # The VLM shares this GPU: return idle allocator cache after dropping activations.
            del encoded, output, pooled
            torch.cuda.empty_cache()
        return vectors, tokens

    def status(self) -> dict:
        return {"model": self.model_name, "device": self.device, "dimension": self.dimension,
                "initialization_seconds": self.initialization_seconds, "requests": self.requests,
                "input_tokens": self.tokens, "texts": self.texts, "inference_seconds": self.inference_seconds,
                "peak_gpu_allocated_mib": self.torch.cuda.max_memory_allocated(self.device) / 2**20
                if self.device.startswith("cuda") else None,
                "gpu_reserved_mib": self.torch.cuda.memory_reserved(self.device) / 2**20 if self.device.startswith("cuda") else None,
                "release_cache": self.release_cache}


def authorize(authorization: str | None):
    key = os.getenv("LOCAL_API_KEY")
    if key and authorization != f"Bearer {key}":
        raise HTTPException(401, "API key required")


@app.get("/healthz")
def health(authorization: str | None = Header(default=None)):
    authorize(authorization)
    if engine is None:
        raise HTTPException(503, "Model not ready")
    with lock:
        return engine.status()


@app.get("/v1/models")
def models(authorization: str | None = Header(default=None)):
    authorize(authorization)
    return {"object": "list", "data": [{"id": engine.model_name, "object": "model", "owned_by": "local"}]}


@app.post("/v1/embeddings")
def embeddings(request: EmbeddingRequest, authorization: str | None = Header(default=None)):
    authorize(authorization)
    if request.model != engine.model_name:
        raise HTTPException(400, "Embedding model mismatch")
    if request.encoding_format != "float":
        raise HTTPException(400, "Only float encoding supported")
    texts = [request.input] if isinstance(request.input, str) else request.input
    if not texts or not all(text.strip() for text in texts) or len(texts) > 256:
        raise HTTPException(400, "Provide 1..256 nonempty strings")
    try:
        with lock:
            vectors, tokens = engine.embed(texts)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"object": "list", "model": engine.model_name,
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)],
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}


def main():
    global engine
    import uvicorn

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="Qwen/Qwen3-Embedding-0.6B")
    ap.add_argument("--device", default="cuda:1")
    ap.add_argument("--cache", type=Path, default=Path("dataset/model-cache"))
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--max-length", type=int, default=8192)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8200)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--release-cache", action="store_true", help="VLM과 GPU를 공유할 때 요청 후 유휴 CUDA 캐시 반환")
    args = ap.parse_args()
    if args.batch < 1 or args.max_length < 1:
        ap.error("batch와 max-length는 양수여야 한다.")
    args.cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(args.cache.resolve()))
    engine = Engine(args.model, args.device, args.cache, args.batch, args.max_length, args.offline, args.release_cache)
    print(engine.status(), flush=True)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()

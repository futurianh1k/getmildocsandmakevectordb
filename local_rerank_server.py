"""Qwen3 리랭커를 로컬 GPU에서 /v1/rerank 로 제공한다. 질문과 문서 쌍마다 관련도(0~1)를 돌려준다.

.venv-models/bin/python local_rerank_server.py --device cuda:0 --port 8410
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

app = FastAPI(title="Local Qwen3 Reranker")
lock = threading.Lock()
engine = None

# Qwen3-Reranker 모델 카드의 입력 형식. 모델은 마지막 토큰에서 "yes"/"no" 중 하나를 고르도록 학습됐다.
PREFIX = ("<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and the Instruct "
          "provided. Note that the answer can only be \"yes\" or \"no\".<|im_end|>\n<|im_start|>user\n")
SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
INSTRUCTION = "Given a web search query, retrieve relevant passages that answer the query"
MAX_DOCUMENTS = 256


class RerankRequest(BaseModel):
    model: str
    query: str
    documents: list[str]


def format_pair(instruction: str, query: str, document: str) -> str:
    return f"<Instruct>: {instruction}\n<Query>: {query}\n<Document>: {document}"


class Engine:
    def __init__(self, model: str, device: str, cache: Path, batch: int, max_length: int, offline: bool,
                 instruction: str = INSTRUCTION):
        import torch
        if not device.startswith("cuda") or not torch.cuda.is_available():
            raise ValueError("로컬 리랭커는 CUDA GPU가 필요합니다. GPU 없는 장비는 API를 사용하세요.")
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        self.model_name, self.device, self.batch, self.max_length = model, device, batch, max_length
        self.instruction = instruction
        self.requests = self.tokens = self.pairs = self.truncated = 0
        self.inference_seconds = 0.0
        started = time.perf_counter()
        self.tokenizer = AutoTokenizer.from_pretrained(model, padding_side="left", cache_dir=str(cache),
                                                        local_files_only=offline)
        self.model = AutoModelForCausalLM.from_pretrained(model, torch_dtype=torch.bfloat16, attn_implementation="sdpa",
                                                          cache_dir=str(cache), local_files_only=offline).to(device).eval()
        # 필요한 것은 마지막 위치의 "no"/"yes" 두 점수뿐이다. 출력층 전체(어휘 15만 개 × 모든 위치)를 계산하면
        # 묶음 16개에 VRAM 을 수 GB 더 쓰므로, 출력층에서 두 행만 떼어 마지막 은닉 상태에 직접 곱한다.
        pair_ids = [self.tokenizer.convert_tokens_to_ids("no"), self.tokenizer.convert_tokens_to_ids("yes")]
        head = self.model.lm_head
        self.pair_weight = head.weight[pair_ids].detach()
        self.pair_bias = head.bias[pair_ids].detach() if head.bias is not None else None
        self.prefix_ids = self.tokenizer.encode(PREFIX, add_special_tokens=False)
        self.suffix_ids = self.tokenizer.encode(SUFFIX, add_special_tokens=False)
        torch.cuda.synchronize(device)
        torch.cuda.reset_peak_memory_stats(device)
        self.initialization_seconds = time.perf_counter() - started

    def score(self, query: str, documents: list[str]) -> tuple[list[float], int]:
        """문서가 길면 뒤를 자른다(리랭킹은 앞부분으로도 판단할 수 있고, 한 문서 때문에 요청 전체를 실패시키지 않는다)."""
        torch = self.torch
        body_limit = self.max_length - len(self.prefix_ids) - len(self.suffix_ids)
        scores: list[float] = []
        tokens = 0
        t0 = time.perf_counter()
        with torch.inference_mode():
            for start in range(0, len(documents), self.batch):
                texts = [format_pair(self.instruction, query, d) for d in documents[start:start + self.batch]]
                bodies = self.tokenizer(texts, add_special_tokens=False, padding=False)["input_ids"]
                self.truncated += sum(len(ids) > body_limit for ids in bodies)
                rows = [self.prefix_ids + ids[:body_limit] + self.suffix_ids for ids in bodies]
                tokens += sum(map(len, rows))
                encoded = self.tokenizer.pad({"input_ids": rows}, padding=True, return_tensors="pt").to(self.device)
                # left padding: 각 행의 마지막 위치가 실제 마지막 토큰이다.
                last = self.model.base_model(**encoded, use_cache=False).last_hidden_state[:, -1]
                pair = torch.nn.functional.linear(last, self.pair_weight, self.pair_bias).float()
                scores.extend(torch.softmax(pair, dim=1)[:, 1].cpu().tolist())
        self.inference_seconds += time.perf_counter() - t0
        self.requests += 1
        self.tokens += tokens
        self.pairs += len(documents)
        return scores, tokens

    def status(self) -> dict:
        return {"model": self.model_name, "device": self.device, "max_length": self.max_length,
                "initialization_seconds": self.initialization_seconds, "requests": self.requests,
                "input_tokens": self.tokens, "pairs": self.pairs, "truncated_documents": self.truncated,
                "inference_seconds": self.inference_seconds,
                "peak_gpu_allocated_mib": self.torch.cuda.max_memory_allocated(self.device) / 2**20,
                "gpu_reserved_mib": self.torch.cuda.memory_reserved(self.device) / 2**20}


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


@app.post("/v1/rerank")
def rerank(request: RerankRequest, authorization: str | None = Header(default=None)):
    authorize(authorization)
    if request.model != engine.model_name:
        raise HTTPException(400, "Reranker model mismatch")
    if not request.query.strip() or not 1 <= len(request.documents) <= MAX_DOCUMENTS:
        raise HTTPException(400, f"Provide a nonempty query and 1..{MAX_DOCUMENTS} documents")
    with lock:
        scores, tokens = engine.score(request.query, request.documents)
    return {"model": engine.model_name,
            "results": [{"index": i, "relevance_score": s} for i, s in enumerate(scores)],
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}


def main():
    global engine
    import uvicorn

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default=os.getenv("LOCAL_RERANK_MODEL") or "Qwen/Qwen3-Reranker-0.6B")
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--cache", type=Path, default=Path("dataset/model-cache"))
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--max-length", type=int, default=2048)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8410)
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    if args.batch < 1 or args.max_length < 256:
        ap.error("batch는 양수, max-length는 256 이상이어야 한다.")
    args.cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(args.cache.resolve()))
    engine = Engine(args.model, args.device, args.cache, args.batch, args.max_length, args.offline)
    print(engine.status(), flush=True)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()

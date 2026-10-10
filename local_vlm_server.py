"""Qwen3-VL을 Transformers로 로컬 서빙한다. 이미지 입력은 data URI만 허용한다."""
import argparse
import base64
import io
import os
import time
from pathlib import Path

import local_llm_server as server


class VisionEngine(server.Engine):
    supports_images = True

    def __init__(self, model, device, cache, max_context, max_pixels, offline):
        import torch
        if not device.startswith("cuda") or not torch.cuda.is_available():
            raise ValueError("로컬 VLM은 CUDA GPU가 필요합니다. GPU 없는 장비는 API를 사용하세요.")
        from transformers import AutoProcessor, Qwen3VLForConditionalGeneration

        self.torch, self.name, self.device, self.max_context = torch, model, device, max_context
        started = time.perf_counter()
        self.tokenizer = AutoProcessor.from_pretrained(model, cache_dir=str(cache), local_files_only=offline,
                                                       use_fast=False)
        self.tokenizer.image_processor.size = {"longest_edge": max_pixels, "shortest_edge": 65536}
        self.max_pixels = max_pixels
        self.model = Qwen3VLForConditionalGeneration.from_pretrained(model, cache_dir=str(cache), local_files_only=offline,
                       dtype=torch.bfloat16 if device.startswith("cuda") else torch.float32,
                       attn_implementation="sdpa").to(device).eval()
        if device.startswith("cuda"):
            torch.cuda.synchronize(device)
            torch.cuda.reset_peak_memory_stats(device)
        self.initialization_seconds = time.perf_counter() - started
        self.requests = self.prompt_tokens = self.completion_tokens = 0
        self.generation_seconds = 0.0

    def prepare_inputs(self, request):
        from PIL import Image

        messages, images = [], 0
        for message in request.messages:
            content = message.get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if not isinstance(content, list):
                raise ValueError("Invalid multimodal content")
            converted = []
            for item in content:
                if item.get("type") == "text":
                    converted.append({"type": "text", "text": item["text"]})
                elif item.get("type") == "image_url":
                    url = item["image_url"]["url"]
                    if not url.startswith("data:image/") or ";base64," not in url or len(url) > 24 * 1024**2:
                        raise ValueError("Only image data URIs up to 24 MiB are supported")
                    image = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1], validate=True))).convert("RGB")
                    converted.append({"type": "image", "image": image})
                    images += 1
                else:
                    raise ValueError("Only text/image_url content supported")
            messages.append({"role": message["role"], "content": converted})
        if images > 2:
            raise ValueError("Maximum 2 images per request")
        return self.tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True,
                    return_dict=True, return_tensors="pt").to(self.device)

    def status(self):
        return {**super().status(), "max_image_pixels": self.max_pixels}


def main():
    import uvicorn

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="Qwen/Qwen3-VL-8B-Instruct")
    ap.add_argument("--device", default="cuda:1")
    ap.add_argument("--cache", type=Path, default=Path("dataset/model-cache"))
    ap.add_argument("--max-context", type=int, default=8192)
    ap.add_argument("--max-pixels", type=int, default=2508800)
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    if args.max_context < 1 or args.max_pixels < 65536:
        ap.error("Invalid context/image limit")
    args.cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(args.cache.resolve()))
    server.engine = VisionEngine(args.model, args.device, args.cache, args.max_context, args.max_pixels, args.offline)
    print(server.engine.status(), flush=True)
    uvicorn.run(server.app, host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()

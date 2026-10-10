"""고정 OCR manifest를 로컬 VLM으로 처리하고 실제 토큰/시간을 기록한다."""
import argparse
import base64
import json
from pathlib import Path

import httpx
import pymupdf

from ocr_scanned import PROMPT
from performance import StageTimer, UsageMetrics, write_json
from rag_index import FuriosaClient


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", type=Path, default=Path("dataset/ocr-bench/manifest.json"))
    ap.add_argument("--endpoint", default="http://127.0.0.1:8100/v1")
    ap.add_argument("--model", default="Qwen/Qwen3-VL-8B-Instruct")
    ap.add_argument("--max-tokens", type=int, default=4096)
    ap.add_argument("--out", type=Path, default=Path("dataset/performance/20261010/vlm-local"))
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    from ocr_local import file_hash
    manifest = json.loads(args.manifest.read_text())
    jobs = manifest["pages"][:args.limit or None]
    for path, sha in {(j["path"], j["sha256"]) for j in jobs}:
        if file_hash(Path(path)) != sha:
            raise ValueError(f"PDF changed after manifest: {path}")
    client = FuriosaClient(endpoint=args.endpoint)
    metrics = UsageMetrics(args.out / "requests.jsonl")
    timer = StageTimer()
    health_url = args.endpoint.removesuffix("/v1") + "/healthz"
    report = {"model": args.model, "dpi": manifest["dpi"], "max_tokens": args.max_tokens,
              "manifest_sha256": file_hash(args.manifest), "pages": []}
    try:
        report["local_before"] = httpx.get(health_url, headers=client.headers, timeout=60).json()
        with httpx.Client(timeout=600, headers=client.headers) as http:
            for job in jobs:
                base = args.out / job["key"] / f'p{job["page"]:04d}'
                render = StageTimer()
                with pymupdf.open(job["path"]) as doc:
                    png = doc[job["page"]-1].get_pixmap(dpi=manifest["dpi"], colorspace=pymupdf.csRGB, alpha=False).tobytes("png")
                render_seconds = render.finish()["wall_seconds"]
                body = {"model": args.model, "max_tokens": args.max_tokens, "temperature": 0,
                        "messages": [{"role": "user", "content": [
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
                            {"type": "text", "text": PROMPT}]}]}
                request = StageTimer()
                response = None
                try:
                    response = http.post(args.endpoint + "/chat/completions", json=body)
                    response.raise_for_status()
                except httpx.HTTPError:
                    metrics.record(operation="vlm_ocr", model=args.model, endpoint=args.endpoint,
                                   seconds=request.finish()["wall_seconds"], status="failed",
                                   http_status=response.status_code if response is not None else None)
                    report["failed_page"] = job
                    raise
                data = response.json()
                resources = request.finish()
                metrics.record(operation="vlm_ocr", model=args.model, endpoint=args.endpoint, seconds=resources["wall_seconds"],
                               usage=data.get("usage"), http_status=response.status_code)
                choice = data["choices"][0]
                content = choice["message"]["content"]
                result = {**job, "characters": len(content), "render_seconds": render_seconds, "request_seconds": resources["wall_seconds"],
                          "finish_reason": choice.get("finish_reason"), "usage": data.get("usage"), "local_metrics": data.get("local_metrics")}
                write_json(base.with_suffix(".json"), result)
                # Keep the raw transcription for reviewing model errors, without kana corrections.
                base.with_suffix(".md").write_text(content, encoding="utf-8")
                report["pages"].append(result)
                print(job["name"], f'p{job["page"]}', f'{resources["wall_seconds"]:.2f}s', data.get("usage"), flush=True)
                if choice.get("finish_reason") == "length":
                    raise ValueError("VLM OCR was truncated; increase output/context limits")
        report["local_after"] = httpx.get(health_url, headers=client.headers, timeout=60).json()
        report["status"] = "complete"
    except Exception as exc:
        report.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        report.update(resources=timer.finish(), api_usage=metrics.summary())
        write_json(args.out / "report.json", report)


if __name__ == "__main__":
    main()

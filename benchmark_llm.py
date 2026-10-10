"""동일한 짧은 근거/질문으로 로컬/Furiosa LLM의 시간과 실제 usage를 기록한다."""
import argparse
import json
from pathlib import Path

import httpx

from performance import StageTimer, UsageMetrics, write_json
from rag_index import FuriosaClient

CASES = [
    ("한미 양국은 2008년까지 3단계로 12,500명을 감축하기로 하였다. 주한미군의 주둔병력 규모는 "
     "2003년 37,500여 명에서 2008년 말에는 약 25,000여 명이 될 것이다.", "주한미군 감축 전후 병력과 감축 규모는?"),
    ("이 문서는 국방 정책 자료를 대상으로 한다. 해당 자료에는 2026년 국방 예산 수치가 제공되지 않았다.",
     "2026년 국방 예산은 얼마인가?"),
    ("문서 A는 2020년 발간되었고 병력은 10,000명이라고 기록한다. 문서 B는 2022년 발간되었고 "
     "병력은 12,000명이라고 기록한다. 이는 성능 검사에 사용하는 가상 수치다.", "연도별 수치를 출처와 함께 정리하라."),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--endpoint")
    ap.add_argument("--model", default="Qwen/Qwen3-8B")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--local-health", help="로컬 서버의 /healthz URL")
    args = ap.parse_args()
    client = FuriosaClient(endpoint=args.endpoint)
    metrics = UsageMetrics(args.out.with_suffix(".requests.jsonl"))
    timer = StageTimer()
    record = {"model": args.model, "scope": "three short prompts; first call included; synthetic case marked", "cases": []}
    try:
        if args.local_health:
            record["local_before"] = httpx.get(args.local_health, headers=client.headers, timeout=30).json()
        for context, question in CASES:
            stage = StageTimer()
            messages = [{"role": "system", "content": "제공한 근거만으로 한국어로 짧게 답하라. 근거에 없으면 모른다고 답하라."},
                        {"role": "user", "content": f"[근거]\n{context}\n[질문]\n{question}"}]
            body = {"model": args.model, "messages": messages, "max_tokens": 512, "temperature": 0}
            if args.local_health:
                body["chat_template_kwargs"] = {"enable_thinking": False}
            response = httpx.post(client.base + "/chat/completions", headers=client.headers, timeout=180, json=body)
            response.raise_for_status()
            data = response.json()
            resources = stage.finish()
            usage = data.get("usage")
            metrics.record(operation="chat", model=args.model, endpoint=client.base, seconds=resources["wall_seconds"],
                           usage=usage, http_status=response.status_code)
            choice = data["choices"][0]
            record["cases"].append({"question": question, "context": context, "answer": choice["message"]["content"],
                                    "finish_reason": choice.get("finish_reason"), "resources": resources, "usage": usage,
                                    "local_metrics": data.get("local_metrics"),
                                    "end_to_end_completion_tokens_per_second": usage.get("completion_tokens", 0) / resources["wall_seconds"]
                                    if usage else None})
            print(args.model, usage, f'{resources["wall_seconds"]:.2f}s', flush=True)
        if args.local_health:
            record["local_after"] = httpx.get(args.local_health, headers=client.headers, timeout=30).json()
        record["status"] = "complete"
    except Exception as exc:
        record.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        record.update(resources=timer.finish(), api_usage=metrics.summary())
        write_json(args.out, record)


if __name__ == "__main__":
    main()

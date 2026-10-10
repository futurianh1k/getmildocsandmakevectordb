"""재현 가능한 데이터셋/벡터DB 빌드 및 성능 기록. 단계별로 나눠 재개할 수 있다."""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from pathlib import Path

from performance import StageTimer, UsageMetrics, write_json


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stage", choices=["dataset", "index", "verify"], required=True)
    ap.add_argument("--runs", type=Path, default=Path("data/runs"))
    ap.add_argument("--dataset", type=Path, default=Path("dataset/rebuild-20261010"))
    ap.add_argument("--ocr-dir", type=Path, default=Path("dataset/ocr"))
    ap.add_argument("--vlm-dir", type=Path, default=Path("dataset/vlm"))
    ap.add_argument("--db", type=Path, default=Path("vectordb"))
    ap.add_argument("--metrics-dir", type=Path, default=Path("dataset/performance/20261010"))
    ap.add_argument("--answer", action="store_true", help="verify에서 검색 외에 실제 답변 1회 생성")
    ap.add_argument("--embedding-endpoint")
    ap.add_argument("--embedding-model")
    ap.add_argument("--embedding-provider", choices=["openai", "ollama"], default="openai")
    ap.add_argument("--chat-endpoint")
    ap.add_argument("--text-model")
    ap.add_argument("--no-rerank", action="store_true")
    args = ap.parse_args()
    timer = StageTimer()
    metrics = None
    record = {"stage": args.stage, "dataset": str(args.dataset.resolve()), "db": str(args.db.resolve()),
              "host": {"platform": platform.platform(), "python": sys.version.split()[0], "machine": platform.machine()}}
    path = args.metrics_dir / f"{args.stage}-{args.db.name}.json"
    try:
        if args.stage == "dataset":
            from dataset_builder import build
            stats = build(args.runs, args.dataset, ocr_dir=args.ocr_dir, vlm_dir=args.vlm_dir)
            record["stats"] = {k: v for k, v in stats.items() if k != "files"}
            record["pdf_pages"] = sum(f["pages"] for f in stats["files"])
            print(json.dumps(record["stats"], ensure_ascii=False, indent=2), flush=True)
        else:
            from rag_index import COLLECTION, FuriosaClient, Retriever, build_index
            metrics = UsageMetrics(args.metrics_dir / f"requests-{args.stage}-{args.db.name}.jsonl")
            client = FuriosaClient(endpoint=args.chat_endpoint, metrics=metrics, embedding_endpoint=args.embedding_endpoint,
                                   embedding_model=args.embedding_model, embedding_provider=args.embedding_provider)
            if args.no_rerank:
                client.rerank_enabled = False
            if args.embedding_endpoint and args.embedding_endpoint.startswith("http://127.0.0.1:8200"):
                import httpx
                health_url = args.embedding_endpoint.removesuffix("/v1") + "/healthz"
                record["local_server_before"] = httpx.get(health_url, headers=client.embed_headers, timeout=30).json()
            if args.stage == "index":
                record["stats"] = build_index(args.dataset, args.db, client)
            else:
                queries = ["2022년 국방백서 북한 특수작전군 병력 규모", "2006년 국방백서 주한미군 감축 일정",
                           "2018년 국방백서 국방비"]
                retriever = Retriever(args.db, client)
                try:
                    chunks = [json.loads(l) for l in (args.dataset / "chunks.jsonl").read_text().splitlines() if l.strip()]
                    metadata = json.loads((args.db / "index_metadata.json").read_text())
                    count = retriever.qd.count(COLLECTION).count
                    if count != len(chunks) or set(retriever.bm25_ids) != {c["chunk_id"] for c in chunks}:
                        raise ValueError("Vector points/BM25/dataset mismatch")
                    import hashlib
                    if metadata["dataset_sha256"] != hashlib.sha256((args.dataset / "chunks.jsonl").read_bytes()).hexdigest():
                        raise ValueError("Dataset hash differs from indexed manifest")
                    record["checks"] = {"points": count, "bm25_ids": len(retriever.bm25_ids),
                                        "missing_source_paths": sum(not Path(c["source_path"]).exists() for c in chunks),
                                        "missing_image_paths": sum(bool(c.get("image_path")) and not Path(c["image_path"]).exists()
                                                                   for c in chunks)}
                    if record["checks"]["missing_source_paths"] or record["checks"]["missing_image_paths"]:
                        raise ValueError("Indexed source/image paths are missing")
                    record["queries"] = []
                    for query in queries:
                        qtimer = StageTimer()
                        hits = retriever.search(query, k=3, rerank=False)
                        if not hits:
                            raise ValueError(f"No results: {query}")
                        record["queries"].append({"query": query, "seconds": qtimer.finish()["wall_seconds"],
                                                  "hits": [{k: h[k] for k in ("chunk_id", "title", "page_start", "page_end", "score")}
                                                           for h in hits]})
                finally:
                    retriever.close()
                if args.answer:
                    if args.text_model:
                        os.environ["RAG_TEXT_MODEL"] = args.text_model
                        os.environ["RAG_TREND_MODEL"] = args.text_model
                    from rag_answer import AnswerEngine
                    engine = AnswerEngine(args.db, client)
                    try:
                        record["sample_answer"] = engine.answer("2022년 국방백서에서 북한 특수작전군 병력 규모는?", use_vlm=False)
                    finally:
                        engine.close()
            record["api_usage"] = metrics.summary()
            if "local_server_before" in record:
                record["local_server_after"] = httpx.get(health_url, headers=client.embed_headers, timeout=30).json()
        record["status"] = "complete"
    except Exception as exc:
        record.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        if metrics is not None:
            record["api_usage"] = metrics.summary()
        record["resources"] = timer.finish()
        write_json(path, record)
        print(f"성능 기록: {path}", flush=True)


if __name__ == "__main__":
    main()

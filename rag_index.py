"""dataset/chunks.jsonl을 임베딩해 로컬 Qdrant + BM25 색인을 만들고, 하이브리드 검색 + 리랭킹을 제공한다.

- 임베딩: Furiosa Qwen3-Embedding-8B (/v1/embeddings), 바뀐 청크만 다시 계산
- 벡터DB: Qdrant 로컬 모드(별도 서버 없이 vectordb/qdrant 폴더에 저장)
- 키워드: Kiwi 형태소 + BM25
- 검색: 벡터 + BM25 → RRF 결합 → Qwen3-Reranker-8B (/v1/rerank) → 연도 필터/최신판 우선

사용:
  python rag_index.py build [--dataset dataset] [--db vectordb]
  python rag_index.py search "북한 특수작전군 병력 규모는?" [--year 2022] [-k 5]
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from kiwipiepy import Kiwi
from qdrant_client import QdrantClient, models as qm
from rank_bm25 import BM25Okapi

import bm25_store
from models import DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT
from performance import StageTimer, UsageMetrics, public_endpoint, write_json

EMBED_MODEL = "furiosa-ai/Qwen3-Embedding-8B"
RERANK_MODEL = "furiosa-ai/Qwen3-Reranker-8B"
COLLECTION = "mnd_docs"
QUERY_INSTRUCT = "Instruct: 질문에 답하는 데 필요한 국방 정책 문서 구절을 찾는다\nQuery: "
# "2020년 국방백서", "2018 백서", "2022년판"처럼 판(edition)을 지정할 때만 연도 필터로 쓴다.
# "1999년 국방비"의 1999는 내용상의 연도이므로 필터하지 않는다.
EDITION_YEAR_RE = re.compile(r"(19[5-9]\d|20[0-4]\d)\s*년?\s*(?:판|국방백서|백서)")
KEEP_TAGS = ("NN", "NR", "NP", "VV", "VA", "XR", "SL", "SN", "SH", "MAG")


# ---------------------------------------------------------------------------
# Furiosa API
# ---------------------------------------------------------------------------

class FuriosaClient:
    def __init__(self, endpoint: str | None = None, api_key: str | None = None, timeout: float = 120.0,
                 *, embedding_endpoint: str | None = None, embedding_model: str | None = None,
                 metrics: UsageMetrics | None = None, embedding_provider: str | None = None):
        self.base = (endpoint or os.getenv("CHAT_ENDPOINT") or DEFAULT_LLM_ENDPOINT).rstrip("/")
        self.embed_base = (embedding_endpoint or os.getenv("EMBED_ENDPOINT") or self.base).rstrip("/")
        self.rerank_base = (os.getenv("RERANK_ENDPOINT") or self.base).rstrip("/")
        self.embedding_model = embedding_model or os.getenv("EMBED_MODEL") or EMBED_MODEL
        self.embedding_provider = embedding_provider or os.getenv("EMBED_PROVIDER", "openai")
        self.rerank_model = os.getenv("RERANK_MODEL") or RERANK_MODEL
        self.rerank_enabled = os.getenv("RAG_ENABLE_RERANK", "true").lower() not in {"0", "false", "no"}
        def headers(base, env):
            key = (os.getenv(env) if env in os.environ else api_key) if api_key is not None else os.getenv(env)
            if key is None:
                key = DEFAULT_LLM_API_KEY if base == DEFAULT_LLM_ENDPOINT.rstrip("/") else ""
            return {"Authorization": f"Bearer {key}"} if key else {}
        self.headers = headers(self.base, "CHAT_API_KEY")
        self.embed_headers = headers(self.embed_base, "EMBED_API_KEY")
        self.rerank_headers = headers(self.rerank_base, "RERANK_API_KEY")
        self.metrics = metrics or UsageMetrics(Path(os.environ["RAG_METRICS_PATH"]) if os.getenv("RAG_METRICS_PATH") else None)
        self.timeout = timeout

    async def embed(self, texts: list[str], batch: int = 16, concurrency: int = 4) -> list[list[float]]:
        if batch < 1 or concurrency < 1:
            raise ValueError("embedding batch/concurrency must be positive")
        if self.embedding_provider == "offline":     # 오프라인 데모 모드(demo_mode.py)
            import demo_mode
            return await demo_mode.embed(texts)
        out: list[list[float] | None] = [None] * len(texts)
        sem = asyncio.Semaphore(concurrency)
        if self.embedding_provider == "ollama":
            from ai_transport import ensure_ollama_gpu
            await asyncio.to_thread(ensure_ollama_gpu, {"provider": "ollama", "endpoint": self.embed_base,
                                                      "model": self.embedding_model, "context": 8192})
        async with httpx.AsyncClient(timeout=self.timeout, headers=self.embed_headers) as client:
            async def run(start: int) -> None:
                part = texts[start:start + batch]
                async with sem:
                    for attempt in range(4):
                        started = time.perf_counter()
                        try:
                            if self.embedding_provider == "ollama":
                                from ai_transport import ollama_base, ollama_usage
                                r = await client.post(ollama_base(self.embed_base) + "/api/embed",
                                    json={"model": self.embedding_model, "input": part, "truncate": False,
                                          "keep_alive": "15m", "options": {"num_ctx": 8192, "num_gpu": 999}})
                            else:
                                r = await client.post(f"{self.embed_base}/embeddings", json={"model": self.embedding_model, "input": part})
                            r.raise_for_status()
                            data = r.json()
                            if self.embedding_provider == "ollama":
                                data = {"data": [{"index": i, "embedding": v} for i, v in enumerate(data["embeddings"])],
                                        "usage": ollama_usage(data)}
                            items = data["data"]
                            if len(items) != len(part) or {item["index"] for item in items} != set(range(len(part))):
                                raise ValueError("Embedding response has missing/duplicate indexes")
                            for item in items:
                                if not item["embedding"]:
                                    raise ValueError("Empty embedding vector")
                            self.metrics.record(operation="embedding", model=self.embedding_model, endpoint=self.embed_base,
                                                seconds=time.perf_counter() - started, usage=data.get("usage"),
                                                items=len(part), characters=sum(map(len, part)), http_status=r.status_code)
                            break
                        except (httpx.HTTPError, httpx.TimeoutException):
                            self.metrics.record(operation="embedding", model=self.embedding_model, endpoint=self.embed_base,
                                                seconds=time.perf_counter() - started, status="failed",
                                                http_status=r.status_code if 'r' in locals() else None)
                            if attempt == 3:
                                raise
                            await asyncio.sleep(2 * (attempt + 1))
                for item in items:
                    out[start + item["index"]] = item["embedding"]
            await asyncio.gather(*(run(i) for i in range(0, len(texts), batch)))
        return out  # type: ignore[return-value]

    def rerank(self, query: str, documents: list[str], workers: int = 20, route: dict | None = None) -> list[float]:
        """route: 웹 설정에서 고른 리랭커(model_control.rerank_route). 없으면 환경변수 설정을 쓴다.

        - API: 문서 1개씩 병렬 요청한다. 한 요청에 여러 문서를 넣으면 서버가 순차 처리해 문서당 ~0.8초씩 늘어난다.
        - 로컬 서버: 한 요청에 모두 넣는다. 서버가 GPU 에서 묶음으로 처리한다.
        """
        if not documents:
            return []
        if route is not None and route.get("provider") == "offline":    # 오프라인 데모 모드
            import demo_mode
            return demo_mode.rerank(query, documents)
        base, model, headers = self.rerank_base, self.rerank_model, self.rerank_headers
        if route is not None:
            base, model = route["endpoint"].rstrip("/"), route["model"]
            headers = {"Authorization": f"Bearer {route['api_key']}"} if route.get("api_key") else {}
        batched = route is not None and route["provider"] != "api"

        def request(docs: list[str]) -> list[float]:
            for attempt in range(3):
                started = time.perf_counter()
                try:
                    r = httpx.post(f"{base}/rerank", headers=headers, timeout=self.timeout,
                                   json={"model": model, "query": query, "documents": docs})
                    r.raise_for_status()
                    data = r.json()
                    self.metrics.record(operation="rerank", model=model, endpoint=base,
                                        seconds=time.perf_counter() - started, usage=data.get("usage"), items=len(docs),
                                        characters=len(query) * len(docs) + sum(map(len, docs)), http_status=r.status_code)
                    scores = {item["index"]: item["relevance_score"] for item in data["results"]}
                    if set(scores) != set(range(len(docs))):
                        raise ValueError("리랭커 응답에 빠지거나 겹친 문서가 있습니다.")
                    return [scores[i] for i in range(len(docs))]
                except (httpx.HTTPError, httpx.TimeoutException):
                    self.metrics.record(operation="rerank", model=model, endpoint=base,
                                        seconds=time.perf_counter() - started, status="failed",
                                        http_status=r.status_code if 'r' in locals() else None)
                    if attempt == 2:
                        raise
                    time.sleep(1 + attempt)
            return [0.0] * len(docs)

        if batched:
            return request(documents)

        def one(doc: str) -> float:
            return request([doc])[0]

        with ThreadPoolExecutor(min(workers, len(documents))) as ex:
            return list(ex.map(one, documents))


# ---------------------------------------------------------------------------
# 색인
# ---------------------------------------------------------------------------

_kiwi: Kiwi | None = None


def tokenize(text: str) -> list[str]:
    global _kiwi
    if _kiwi is None:
        _kiwi = Kiwi()
    return [t.form.lower() for t in _kiwi.tokenize(text) if t.tag.startswith(KEEP_TAGS)]


def _point_id(chunk_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, chunk_id))


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _embedding_identity(client: FuriosaClient, embed_field: str = "embed_text") -> dict:
    return {"model": client.embedding_model, "endpoint": public_endpoint(client.embed_base),
            **({"provider": provider} if (provider := getattr(client, "embedding_provider", "openai")) in {"ollama", "offline"}
               else {}),
            "embed_field": embed_field, "query_instruction_sha256": hashlib.sha256(QUERY_INSTRUCT.encode()).hexdigest()}


def build_index(dataset_dir: Path, db_dir: Path, client: FuriosaClient | None = None,
                embed_field: str = "embed_text") -> dict:
    """변경 텍스트만 임베딩한다. 출처/이미지 변경은 기존 벡터로 payload를 갱신한다."""
    timer = StageTimer()
    client = client or FuriosaClient()
    source = dataset_dir / "chunks.jsonl"
    chunks = [json.loads(l) for l in source.read_text(encoding="utf-8").splitlines() if l.strip()]
    if not chunks or len({c["chunk_id"] for c in chunks}) != len(chunks):
        raise ValueError("Dataset must contain nonempty, unique chunk IDs")
    if any(not c.get(embed_field, "").strip() for c in chunks):
        raise ValueError(f"Empty embedding input: {embed_field}")
    identity = _embedding_identity(client, embed_field)
    meta_path = db_dir / "index_metadata.json"
    previous = json.loads(meta_path.read_text()) if meta_path.exists() else None
    if previous and previous["embedding"] != identity:
        raise ValueError("Embedding configuration differs from this DB. Build a separate --db; vectors cannot be mixed.")
    db_dir.mkdir(parents=True, exist_ok=True)
    qd = QdrantClient(path=str(db_dir / "qdrant"))
    try:
        if qd.collection_exists(COLLECTION):
            dim = qd.get_collection(COLLECTION).config.params.vectors.size
            if not previous and qd.count(COLLECTION).count and (client.embedding_model != EMBED_MODEL
                    or client.embed_base != DEFAULT_LLM_ENDPOINT.rstrip("/") or embed_field != "embed_text"):
                raise ValueError("Legacy DB has no model metadata. Only its original Furiosa embedding configuration is accepted.")
        else:
            dim = len(asyncio.run(client.embed(["차원 확인"]))[0])
            qd.create_collection(COLLECTION, vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE))
        manifest = {"version": 1, "schema_version": 1, "status": "building", "embedding": identity, "dimension": dim,
                    "dataset_path": str(dataset_dir.resolve()), "created_at": timer.started_utc,
                    "dataset_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "legacy_provenance_inferred": bool(not previous and qd.count(COLLECTION).count)}
        write_json(meta_path, manifest)
        existing = {}
        offset = None
        while True:
            pts, offset = qd.scroll(COLLECTION, limit=1000, offset=offset, with_payload=True, with_vectors=False)
            existing.update({str(p.id): p.payload or {} for p in pts})
            if offset is None:
                break
        def payload(c):
            return {**{k: v for k, v in c.items() if k != "embed_text"}, "text_hash": _text_hash(c[embed_field])}
        wanted = {_point_id(c["chunk_id"]): c for c in chunks}
        todo = [c for pid, c in wanted.items() if existing.get(pid, {}).get("text_hash") != _text_hash(c[embed_field])]
        metadata = [c for pid, c in wanted.items() if existing.get(pid, {}).get("text_hash") == _text_hash(c[embed_field])
                    and existing[pid] != payload(c)]
        stale = [pid for pid in existing if pid not in wanted]
        t0 = time.perf_counter()
        for i in range(0, len(todo), 256):
            part = todo[i:i + 256]
            vecs = asyncio.run(client.embed([c[embed_field] for c in part]))
            if len(vecs) != len(part) or any(len(v) != dim for v in vecs):
                raise ValueError("Embedding vector dimension/count mismatch")
            qd.upsert(COLLECTION, points=[qm.PointStruct(id=_point_id(c["chunk_id"]), vector=v, payload=payload(c))
                                         for c, v in zip(part, vecs)])
            print(f"  임베딩 {min(i + 256, len(todo))}/{len(todo)} ({time.perf_counter() - t0:.0f}s)", flush=True)
        embedding_seconds = time.perf_counter() - t0
        t0 = time.perf_counter()
        for i in range(0, len(metadata), 256):
            part = metadata[i:i + 256]
            vectors = {str(p.id): p.vector for p in qd.retrieve(COLLECTION,
                       ids=[_point_id(c["chunk_id"]) for c in part], with_vectors=True)}
            qd.upsert(COLLECTION, points=[qm.PointStruct(id=_point_id(c["chunk_id"]),
                     vector=vectors[_point_id(c["chunk_id"])], payload=payload(c)) for c in part])
        if stale:
            qd.delete(COLLECTION, points_selector=qm.PointIdsList(points=stale))
        metadata_seconds = time.perf_counter() - t0
        t0 = time.perf_counter()
        corpus = [tokenize(f"{c.get('title', '')} {c.get('section_path', '')} {c['text']}") for c in chunks]
        bm25_store.save(db_dir, [c["chunk_id"] for c in chunks], corpus)
        stats = {"chunks": len(chunks), "embedded": len(todo), "metadata_updated": len(metadata), "deleted": len(stale),
                 "points": qd.count(COLLECTION).count, "dimension": dim, "embedding": identity,
                 "embedding_seconds": embedding_seconds, "metadata_seconds": metadata_seconds,
                 "bm25_seconds": time.perf_counter() - t0, "resources": timer.finish(), "api_usage": client.metrics.summary()}
        stats["seconds"] = round(stats["resources"]["wall_seconds"], 2)
        stats["embedding_chunks_per_second"] = len(todo) / embedding_seconds if todo else None
        manifest.update(status="ready", stats=stats, finished_at=stats["resources"]["finished_utc"])
        write_json(meta_path, manifest)
        write_json(db_dir / "build_stats.json", stats)
        return stats
    finally:
        qd.close()


# ---------------------------------------------------------------------------
# 검색
# ---------------------------------------------------------------------------

class Retriever:
    def __init__(self, db_dir: Path, client: FuriosaClient | None = None):
        self.client = client or FuriosaClient()
        meta_path = db_dir / "index_metadata.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
            identity = _embedding_identity(self.client, meta["embedding"]["embed_field"])
            if meta["status"] != "ready" or meta["embedding"] != identity:
                raise ValueError("DB is incomplete or embedding settings differ; use the matching EMBED_ENDPOINT/EMBED_MODEL.")
        elif self.client.embedding_model != EMBED_MODEL or self.client.embed_base != DEFAULT_LLM_ENDPOINT.rstrip("/"):
            raise ValueError("Legacy DB cannot be queried with a different embedding model.")
        self.qd = QdrantClient(path=str(db_dir / "qdrant"))
        data = bm25_store.load(db_dir)
        self.bm25_ids: list[str] = data["chunk_ids"]
        self.bm25 = BM25Okapi(data["corpus"])

    def close(self) -> None:
        self.qd.close()

    def _payloads(self, chunk_ids: list[str]) -> dict[str, dict]:
        pts = self.qd.retrieve(COLLECTION, ids=[_point_id(c) for c in chunk_ids], with_payload=True)
        return {p.payload["chunk_id"]: p.payload for p in pts}

    def search(self, query: str, k: int = 5, year: int | None = None, lang: str | None = "ko",
               content_types: list[str] | None = None, candidates: int = 40, rerank_top: int = 20,
               rerank: bool | dict | None = None, prefer_recent: bool = True, mode: str = "hybrid") -> list[dict]:
        """mode: hybrid(벡터+BM25) | dense(벡터만) | bm25(키워드만)
        rerank: True/False, 또는 웹 설정에서 고른 리랭커 경로(dict). None 이면 환경변수 설정을 따른다."""
        rerank_route = rerank if isinstance(rerank, dict) else None
        if rerank is None:
            rerank = self.client.rerank_enabled
        if year is None:
            m = EDITION_YEAR_RE.search(query)
            year = int(m.group(1)) if m else None
        must = []
        if year is not None:
            must.append(qm.FieldCondition(key="year", match=qm.MatchValue(value=year)))
        if lang:
            must.append(qm.FieldCondition(key="lang", match=qm.MatchValue(value=lang)))
        if content_types:
            must.append(qm.FieldCondition(key="content_type", match=qm.MatchAny(any=content_types)))
        flt = qm.Filter(must=must) if must else None

        dense = []
        if mode in ("hybrid", "dense"):
            qvec = asyncio.run(self.client.embed([QUERY_INSTRUCT + query]))[0]
            dense = self.qd.query_points(COLLECTION, query=qvec, limit=candidates, query_filter=flt, with_payload=True).points
        dense_ids = [p.payload["chunk_id"] for p in dense]
        payloads = {p.payload["chunk_id"]: p.payload for p in dense}

        sparse_ids: list[str] = []
        need: list[int] = []
        if mode in ("hybrid", "bm25"):
            scores = self.bm25.get_scores(tokenize(query))
            order = sorted(range(len(scores)), key=lambda i: -scores[i])
            need = [i for i in order[: candidates * 4] if scores[i] > 0]
        extra = self._payloads([self.bm25_ids[i] for i in need if self.bm25_ids[i] not in payloads])
        payloads.update(extra)
        for i in need:
            cid = self.bm25_ids[i]
            p = payloads.get(cid)
            if p is None:
                continue
            if (year is not None and p.get("year") != year) or (lang and p.get("lang") != lang) \
                    or (content_types and p.get("content_type") not in content_types):
                continue
            sparse_ids.append(cid)
            if len(sparse_ids) >= candidates:
                break

        # RRF 결합
        fused: dict[str, float] = {}
        for rank_list in (dense_ids, sparse_ids):
            for r, cid in enumerate(rank_list):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (60 + r + 1)
        pool = sorted(fused, key=lambda c: -fused[c])[: rerank_top if rerank else candidates]
        results = [{**payloads[c], "rrf": fused[c], "in_dense": c in dense_ids, "in_bm25": c in sparse_ids} for c in pool]

        if rerank and results:
            docs = [f"[{r.get('title', '')} | {r.get('section_path', '')}]\n{r['text']}" for r in results]
            for r, s in zip(results, self.client.rerank(query, docs, route=rerank_route)):
                r["rerank"] = s
            key = "rerank"
        else:
            key = "rrf"
        for r in results:
            r["score"] = r[key]
        if prefer_recent and year is None:
            years = [r["year"] for r in results if r.get("year")]
            if years:
                newest = max(years)
                for r in results:
                    if r.get("year"):
                        r["score"] -= 0.03 * (newest - r["year"])  # 같은 내용이면 최신판이 앞에 오도록
        results.sort(key=lambda r: -r["score"])
        return results[:k]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--dataset", default="dataset")
    b.add_argument("--db", default="vectordb")
    b.add_argument("--embed-field", default="embed_text", help="평가용: text면 머리글 없이 임베딩")
    b.add_argument("--metrics", type=Path, help="API 요청별 시간/usage JSONL")
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--db", default="vectordb")
    s.add_argument("-k", type=int, default=5)
    s.add_argument("--year", type=int)
    s.add_argument("--no-rerank", action="store_true")
    a = ap.parse_args()
    if a.cmd == "build":
        client = FuriosaClient(metrics=UsageMetrics(a.metrics))
        print(json.dumps(build_index(Path(a.dataset), Path(a.db), client=client, embed_field=a.embed_field), ensure_ascii=False, indent=2))
    else:
        r = Retriever(Path(a.db))
        t0 = time.time()
        hits = r.search(a.query, k=a.k, year=a.year, rerank=False if a.no_rerank else None)
        print(f"({time.time() - t0:.1f}s)")
        for i, h in enumerate(hits, 1):
            src = "D" if h["in_dense"] else "-"
            src += "B" if h["in_bm25"] else "-"
            print(f"{i}. [{h['score']:.3f} {src}] {h['title']} {h.get('edition', '')} p.{h['page_start']}"
                  f" | {h['content_type']} | {h.get('section_path', '')[:60]}")
            print("   " + h["text"][:220].replace("\n", " / "))
        r.close()


if __name__ == "__main__":
    main()

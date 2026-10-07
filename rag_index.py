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
import pickle
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
from kiwipiepy import Kiwi
from qdrant_client import QdrantClient, models as qm
from rank_bm25 import BM25Okapi

from models import DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT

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
    def __init__(self, endpoint: str = DEFAULT_LLM_ENDPOINT, api_key: str = DEFAULT_LLM_API_KEY, timeout: float = 120.0):
        self.base = endpoint.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.timeout = timeout

    async def embed(self, texts: list[str], batch: int = 16, concurrency: int = 4) -> list[list[float]]:
        out: list[list[float] | None] = [None] * len(texts)
        sem = asyncio.Semaphore(concurrency)
        async with httpx.AsyncClient(timeout=self.timeout, headers=self.headers) as client:
            async def run(start: int) -> None:
                part = texts[start:start + batch]
                async with sem:
                    for attempt in range(4):
                        try:
                            r = await client.post(f"{self.base}/embeddings", json={"model": EMBED_MODEL, "input": part})
                            r.raise_for_status()
                            break
                        except (httpx.HTTPError, httpx.TimeoutException):
                            if attempt == 3:
                                raise
                            await asyncio.sleep(2 * (attempt + 1))
                for item in r.json()["data"]:
                    out[start + item["index"]] = item["embedding"]
            await asyncio.gather(*(run(i) for i in range(0, len(texts), batch)))
        return out  # type: ignore[return-value]

    def rerank(self, query: str, documents: list[str], workers: int = 20) -> list[float]:
        """문서 1개씩 병렬 요청한다. 한 요청에 여러 문서를 넣으면 서버가 순차 처리해 문서당 ~0.8초씩 늘어난다."""
        if not documents:
            return []

        def one(doc: str) -> float:
            for attempt in range(3):
                try:
                    r = httpx.post(f"{self.base}/rerank", headers=self.headers, timeout=self.timeout,
                                   json={"model": RERANK_MODEL, "query": query, "documents": [doc]})
                    r.raise_for_status()
                    return r.json()["results"][0]["relevance_score"]
                except (httpx.HTTPError, httpx.TimeoutException):
                    if attempt == 2:
                        raise
                    time.sleep(1 + attempt)
            return 0.0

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


def build_index(dataset_dir: Path, db_dir: Path, client: FuriosaClient | None = None,
                embed_field: str = "embed_text") -> dict:
    """embed_field: 임베딩할 필드. 기본은 머리글이 붙은 embed_text, 평가용으로 text(머리글 없음)도 가능."""
    client = client or FuriosaClient()
    chunks = [json.loads(l) for l in (dataset_dir / "chunks.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    db_dir.mkdir(parents=True, exist_ok=True)
    qd = QdrantClient(path=str(db_dir / "qdrant"))
    if not qd.collection_exists(COLLECTION):
        dim = len(asyncio.run(client.embed(["차원 확인"]))[0])
        qd.create_collection(COLLECTION, vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE))
        for field, schema in (("year", qm.PayloadSchemaType.INTEGER), ("lang", qm.PayloadSchemaType.KEYWORD),
                              ("content_type", qm.PayloadSchemaType.KEYWORD), ("document_id", qm.PayloadSchemaType.KEYWORD)):
            qd.create_payload_index(COLLECTION, field, schema)

    # 이미 같은 내용으로 색인된 청크는 건너뛴다
    existing: dict[str, str] = {}
    offset = None
    while True:
        pts, offset = qd.scroll(COLLECTION, limit=1000, offset=offset, with_payload=["text_hash"], with_vectors=False)
        existing.update({str(p.id): p.payload.get("text_hash", "") for p in pts})
        if offset is None:
            break
    wanted = {_point_id(c["chunk_id"]): c for c in chunks}
    todo = [c for pid, c in wanted.items() if existing.get(pid) != _text_hash(c[embed_field])]
    stale = [pid for pid in existing if pid not in wanted]

    t0 = time.time()
    for i in range(0, len(todo), 256):
        part = todo[i:i + 256]
        vecs = asyncio.run(client.embed([c[embed_field] for c in part]))
        qd.upsert(COLLECTION, points=[
            qm.PointStruct(id=_point_id(c["chunk_id"]), vector=v,
                           payload={**{k: v2 for k, v2 in c.items() if k != "embed_text"}, "text_hash": _text_hash(c[embed_field])})
            for c, v in zip(part, vecs)
        ])
        print(f"  임베딩 {min(i + 256, len(todo))}/{len(todo)} ({time.time() - t0:.0f}s)", flush=True)
    if stale:
        qd.delete(COLLECTION, points_selector=qm.PointIdsList(points=stale))

    # BM25는 전체를 다시 만든다(수만 건 규모에서 수십 초)
    corpus = [tokenize(f"{c.get('title', '')} {c.get('section_path', '')} {c['text']}") for c in chunks]
    with (db_dir / "bm25.pkl").open("wb") as f:
        pickle.dump({"chunk_ids": [c["chunk_id"] for c in chunks], "corpus": corpus}, f)
    stats = {"chunks": len(chunks), "embedded": len(todo), "deleted": len(stale), "seconds": round(time.time() - t0, 1),
             "points": qd.count(COLLECTION).count}
    qd.close()
    return stats


# ---------------------------------------------------------------------------
# 검색
# ---------------------------------------------------------------------------

class Retriever:
    def __init__(self, db_dir: Path, client: FuriosaClient | None = None):
        self.client = client or FuriosaClient()
        self.qd = QdrantClient(path=str(db_dir / "qdrant"))
        with (db_dir / "bm25.pkl").open("rb") as f:
            data = pickle.load(f)
        self.bm25_ids: list[str] = data["chunk_ids"]
        self.bm25 = BM25Okapi(data["corpus"])

    def close(self) -> None:
        self.qd.close()

    def _payloads(self, chunk_ids: list[str]) -> dict[str, dict]:
        pts = self.qd.retrieve(COLLECTION, ids=[_point_id(c) for c in chunk_ids], with_payload=True)
        return {p.payload["chunk_id"]: p.payload for p in pts}

    def search(self, query: str, k: int = 5, year: int | None = None, lang: str | None = "ko",
               content_types: list[str] | None = None, candidates: int = 40, rerank_top: int = 20,
               rerank: bool = True, prefer_recent: bool = True, mode: str = "hybrid") -> list[dict]:
        """mode: hybrid(벡터+BM25) | dense(벡터만) | bm25(키워드만)"""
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
            for r, s in zip(results, self.client.rerank(query, docs)):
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
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--db", default="vectordb")
    s.add_argument("-k", type=int, default=5)
    s.add_argument("--year", type=int)
    s.add_argument("--no-rerank", action="store_true")
    a = ap.parse_args()
    if a.cmd == "build":
        print(json.dumps(build_index(Path(a.dataset), Path(a.db), embed_field=a.embed_field), ensure_ascii=False, indent=2))
    else:
        r = Retriever(Path(a.db))
        t0 = time.time()
        hits = r.search(a.query, k=a.k, year=a.year, rerank=not a.no_rerank)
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

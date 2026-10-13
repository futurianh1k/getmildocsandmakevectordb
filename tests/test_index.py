import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from qdrant_client import QdrantClient

import dataset_builder as dataset
import rag_index as index
from performance import UsageMetrics


def write_chunks(path, rows):
    path.mkdir(exist_ok=True)
    (path / "chunks.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")


class FakeClient:
    embedding_model = "test-embed"
    embed_base = "http://localhost:8200/v1"
    def __init__(self):
        self.calls = []
        self.metrics = UsageMetrics()
    async def embed(self, texts):
        self.calls.append(texts)
        return [[1.0, 0.0, 0.5] for _ in texts]


def test_metadata_refresh_preserves_vectors_and_model_switch_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "tokenize", str.split)
    data, db = tmp_path / "data", tmp_path / "db"
    rows = [{"chunk_id": "one", "title": "백서", "text": "국방 정책", "embed_text": "국방 정책",
             "page_start": 2, "page_end": 2, "source_path": "C:/old.pdf"}]
    write_chunks(data, rows)
    client = FakeClient()
    assert index.build_index(data, db, client)["embedded"] == 1
    client.calls.clear()
    rows[0].update(source_path="/new.pdf", page_end=3, image_path="/figure.png")
    write_chunks(data, rows)
    stats = index.build_index(data, db, client)
    assert stats["embedded"] == 0 and stats["metadata_updated"] == 1 and not client.calls
    qd = QdrantClient(path=str(db / "qdrant"))
    try:
        p = qd.retrieve(index.COLLECTION, [index._point_id("one")], with_vectors=True)[0]
        assert p.payload["page_end"] == 3 and p.payload["source_path"] == "/new.pdf"
        assert p.vector == [1.0, 0.0, 0.5]
    finally:
        qd.close()
    client.embedding_model = "different-same-dimension"
    with pytest.raises(ValueError, match="cannot be mixed"):
        index.build_index(data, db, client)
    with pytest.raises(ValueError, match="settings differ"):
        index.Retriever(db, client)
    client.embedding_model = "test-embed"
    write_chunks(data, [])
    with pytest.raises(ValueError, match="nonempty"):
        index.build_index(data, db, client)


def test_embedding_response_reordering_usage_and_missing_indexes(tmp_path, monkeypatch):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"data": [{"index": 1, "embedding": [2]}, {"index": 0, "embedding": [1]}],
                                        "usage": {"prompt_tokens": 7, "total_tokens": 7}})
    original = httpx.AsyncClient
    monkeypatch.setattr(index.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    metrics = UsageMetrics(tmp_path / "usage.jsonl")
    client = index.FuriosaClient(endpoint="http://localhost:8200/v1", embedding_model="local", metrics=metrics)
    assert asyncio.run(client.embed(["a", "b"])) == [[1], [2]]
    assert "authorization" not in calls[0].headers
    assert metrics.summary()["operations"]["embedding"]["reported_prompt_tokens"] == 7
    monkeypatch.setattr(index.httpx, "AsyncClient", lambda **kw: original(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1]}]})), **kw))
    with pytest.raises(ValueError, match="indexes"):
        asyncio.run(client.embed(["a", "b"]))


def test_editions_keep_identical_text_and_merged_paragraph_page_ranges(tmp_path, monkeypatch):
    docs = [{"title": f"{year}년 국방백서", "source_url": f"https://source/{year}"} for year in (2020, 2022)]
    monkeypatch.setattr(dataset, "load_documents", lambda _: docs)
    monkeypatch.setattr(dataset, "select_files", lambda *_: [{"path": tmp_path / "unused.pdf", "name": "백서.pdf",
                                                             "lang": "ko", "edition": "", "sha256": "abc"}])
    class Doc:
        def __len__(self): return 3
        def close(self): pass
    class Analyzer:
        def __init__(self, _, **__): self.doc, self.body_size = Doc(), 10
        def blocks(self): return [{"type": "para", "page": 2, "page_end": 3, "text": "공통 국방 정책을 확인한다."}]
        def figures(self): return []
    monkeypatch.setattr(dataset, "PdfAnalyzer", Analyzer)
    result = dataset.build(tmp_path, tmp_path / "out", min_len=1, vlm_dir=None)
    rows = [json.loads(l) for l in (tmp_path / "out/chunks.jsonl").read_text().splitlines()]
    assert result["chunks"] == 2 and {r["year"] for r in rows} == {2020, 2022}
    assert all(r["page_start"] == 2 and r["page_end"] == 3 for r in rows)


def test_usage_unreported_is_unknown_and_endpoint_secrets_are_removed(tmp_path):
    metrics = UsageMetrics(tmp_path / "usage.jsonl")
    metrics.record(operation="chat", model="local", endpoint="http://user:secret@localhost/v1?key=hidden",
                   seconds=1, usage=None)
    summary = metrics.summary()["operations"]["chat"]
    assert summary["reported_prompt_tokens"] is None and summary["requests_without_usage"] == 1
    text = (tmp_path / "usage.jsonl").read_text()
    assert "secret" not in text and "hidden" not in text

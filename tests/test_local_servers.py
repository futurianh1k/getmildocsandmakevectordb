from types import SimpleNamespace
import sys
import pytest

from fastapi.testclient import TestClient

import local_embedding_server as embedding
import local_llm_server as llm
import local_vlm_server as vlm


@pytest.mark.parametrize("role", ["embedding", "chat", "vision"])
def test_local_transformers_refuse_missing_gpu_before_loading_weights(monkeypatch, tmp_path, role):
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False)))
    with pytest.raises(ValueError, match="GPU"):
        if role == "embedding":
            embedding.Engine("model", "cuda:0", tmp_path, 8, 4096, True)
        elif role == "vision":
            vlm.VisionEngine("model", "cuda:0", tmp_path, 8192, 100000, True)
        else:
            llm.Engine("model", "cuda:0", tmp_path, 8192, True)


def test_local_embedding_contract_and_auth(monkeypatch):
    engine = SimpleNamespace(model_name="local-embedding", embed=lambda texts: ([[1.0, 0.0] for _ in texts], 7))
    monkeypatch.setattr(embedding, "engine", engine)
    monkeypatch.delenv("LOCAL_API_KEY", raising=False)
    with TestClient(embedding.app) as client:
        result = client.post("/v1/embeddings", json={"model": "local-embedding", "input": ["한글 문서", "정책"]})
        assert result.status_code == 200
        assert [i["index"] for i in result.json()["data"]] == [0, 1]
        assert result.json()["usage"] == {"prompt_tokens": 7, "total_tokens": 7}
        assert client.post("/v1/embeddings", json={"model": "wrong", "input": "x"}).status_code == 400
        assert client.post("/v1/embeddings", json={"model": "local-embedding", "input": []}).status_code == 400
        monkeypatch.setenv("LOCAL_API_KEY", "test-only")
        assert client.post("/v1/embeddings", json={"model": "local-embedding", "input": "x"}).status_code == 401
        assert client.post("/v1/embeddings", headers={"Authorization": "Bearer test-only"},
                           json={"model": "local-embedding", "input": "x"}).status_code == 200


def test_local_llm_rejects_images_streaming_and_bad_token_limits(monkeypatch):
    engine = SimpleNamespace(name="local-llm", max_context=100,
                             chat=lambda r: {"choices": [{"message": {"content": "답변"}}]})
    monkeypatch.setattr(llm, "engine", engine)
    monkeypatch.delenv("LOCAL_API_KEY", raising=False)
    with TestClient(llm.app) as client:
        body = {"model": "local-llm", "messages": [{"role": "user", "content": "질문"}], "max_tokens": 10}
        assert client.post("/v1/chat/completions", json=body).status_code == 200
        assert client.post("/v1/chat/completions", json={**body, "max_tokens": 0}).status_code == 400
        assert client.post("/v1/chat/completions", json={**body, "stream": True}).status_code == 400
        assert client.post("/v1/chat/completions", json={**body, "messages": [{"role": "user", "content": []}]}).status_code == 400

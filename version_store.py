"""Dataset fingerprints and immutable, separately selectable vector index builds."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import uuid
from pathlib import Path

import bm25_store
from performance import public_endpoint, utc_now, write_json


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(part)
    return digest.hexdigest()


def matches(embedding: dict, route: dict) -> bool:
    from rag_index import QUERY_INSTRUCT
    return (embedding.get("model") == route.get("model")
            and embedding.get("endpoint") == public_endpoint(route.get("endpoint", ""))
            and embedding.get("provider", "openai") == ("ollama" if route.get("provider") == "ollama" else "openai")
            and embedding.get("query_instruction_sha256") == hashlib.sha256(QUERY_INSTRUCT.encode()).hexdigest())


class VersionStore:
    def __init__(self, root: Path):
        self.root = root
        self.path = root / "data/vectordb-registry.json"
        self.lock = threading.RLock()
        self.cache = {}

    def _load(self):
        value = read_json(self.path)
        return {"schema_version": 1, "versions": value.get("versions", {}), "active": value.get("active", {})}

    def datasets(self) -> list[dict]:
        sources = {self.root / "dataset/chunks.jsonl", * (self.root / "dataset").glob("*/chunks.jsonl")}
        configured = Path(os.getenv("RAG_DATASET_DIR", str(self.root / "dataset"))).expanduser()
        sources.add((configured if configured.is_absolute() else self.root / configured) / "chunks.jsonl")
        results = []
        with self.lock:
            for source in sorted(sources):
                if not source.is_file():
                    continue
                stamp = (source.stat().st_mtime_ns, source.stat().st_size)
                cached = self.cache.get(str(source))
                if not cached or cached[0] != stamp:
                    digest, count, titles, years = hashlib.sha256(), 0, set(), set()
                    with source.open("rb") as stream:
                        for line in stream:
                            digest.update(line)
                            if not line.strip():
                                continue
                            row = json.loads(line)
                            count += 1
                            titles.add(row.get("title", ""))
                            if row.get("year"):
                                years.add(str(row["year"]))
                    value = {"id": hashlib.sha256(str(source.parent.resolve()).encode()).hexdigest()[:20],
                             "name": source.parent.name, "path": str(source.parent.resolve()),
                             "sha256": digest.hexdigest(), "version": digest.hexdigest()[:12], "chunks": count,
                             "documents": len(titles), "titles": sorted(titles), "years": sorted(years, reverse=True)}
                    self.cache[str(source)] = (stamp, value)
                results.append(dict(self.cache[str(source)][1]))
        return results

    def versions(self) -> list[dict]:
        with self.lock:
            state = self._load()
            datasets = {d["sha256"]: d for d in self.datasets()}
            metadata_paths = set((self.root / "vectordb").glob("*/index_metadata.json"))
            metadata_paths.add(self.root / "vectordb/index_metadata.json")
            configured = Path(os.getenv("RAG_DB_DIR", str(self.root / "vectordb")))
            metadata_paths.add((configured if configured.is_absolute() else self.root / configured) / "index_metadata.json")
            known_paths = {v["path"] for v in state["versions"].values()}
            for path in sorted(metadata_paths):
                metadata = read_json(path)
                if not metadata or str(path.parent.resolve()) in known_paths:
                    continue
                identity = hashlib.sha256(str(path.parent.resolve()).encode()).hexdigest()[:20]
                resources = metadata.get("stats", {}).get("resources", {})
                dataset = datasets.get(metadata.get("dataset_sha256"), {})
                state["versions"][identity] = {
                    "id": identity, "name": path.parent.name, "version": "기존 색인", "notes": "",
                    "path": str(path.parent.resolve()), "created_at": resources.get("started_utc"),
                    "finished_at": resources.get("finished_utc"), "status": metadata.get("status", "unknown"),
                    "embedding": metadata.get("embedding", {}), "dataset": dataset or {
                        "sha256": metadata.get("dataset_sha256"), "name": "원본 데이터셋 경로 미확인"},
                    "imported": True, "model_revision": None,
                }
            write_json(self.path, state)
            results = []
            for entry in state["versions"].values():
                value = dict(entry)
                metadata = read_json(Path(value["path"]) / "index_metadata.json")
                value.update(dimension=metadata.get("dimension"), points=metadata.get("stats", {}).get("points", 0),
                             stats=metadata.get("stats", {}), active=value["id"] in state["active"].values())
                recorded_embedding = metadata.get("embedding", {})
                if value["status"] == "ready" and (not metadata or not bm25_store.exists(Path(value["path"]))
                                                       or not (Path(value["path"]) / "qdrant").is_dir()):
                    value["status"] = "missing"
                if metadata and ({**recorded_embedding, "provider": recorded_embedding.get("provider", "openai")}
                                 != {**value["embedding"], "provider": value["embedding"].get("provider", "openai")}
                                 or metadata.get("dataset_sha256") != value["dataset"].get("sha256")):
                    value["status"] = "invalid"
                # The registry's failed/interrupted state takes precedence over a partial manifest.
                if value.get("imported") and value["status"] not in {"failed", "cancelled", "interrupted", "invalid", "missing"} and metadata.get("status") == "ready":
                    value["status"] = "ready"
                results.append(value)
            return sorted(results, key=lambda v: v.get("created_at") or "", reverse=True)

    @staticmethod
    def route_key(route):
        return hashlib.sha256(json.dumps([route.get("model"), public_endpoint(route.get("endpoint", "")),
            "ollama" if route.get("provider") == "ollama" else "openai"]).encode()).hexdigest()

    def selected(self, route):
        with self.lock:
            selected_id = self._load()["active"].get(self.route_key(route))
            if not selected_id:
                return None
            return next((v for v in self.versions() if v["id"] == selected_id
                         and v["status"] == "ready" and matches(v["embedding"], route)
                         and (not v.get("model_revision") or v["model_revision"] == route.get("digest"))), None)

    def create(self, dataset_id: str, expected_sha: str, route: dict, name: str, notes: str = "") -> dict:
        with self.lock:
            dataset = next((d for d in self.datasets() if d["id"] == dataset_id), None)
            if not dataset:
                raise ValueError("등록된 데이터셋을 선택하세요.")
            if dataset["sha256"] != expected_sha:
                raise ValueError("데이터셋이 변경되었습니다. 목록을 새로고침하고 버전을 다시 확인하세요.")
            snapshot = self.root / "data/dataset-versions" / dataset["sha256"]
            snapshot.mkdir(parents=True, exist_ok=True)
            target = snapshot / "chunks.jsonl"
            if not target.exists():
                temp = snapshot / (uuid.uuid4().hex + ".tmp")
                shutil.copyfile(Path(dataset["path"]) / "chunks.jsonl", temp)
                if sha256(temp) != dataset["sha256"]:
                    temp.unlink()
                    raise ValueError("데이터셋이 저장 도중 변경되었습니다. 다시 시도하세요.")
                temp.replace(target)
                for filename in ("build_stats.json", "figures.jsonl"):
                    source = Path(dataset["path"]) / filename
                    if source.exists():
                        shutil.copyfile(source, snapshot / filename)
                write_json(snapshot / "dataset_manifest.json", dataset)
            elif sha256(target) != dataset["sha256"]:
                raise ValueError("저장된 데이터셋 스냅샷의 해시가 일치하지 않습니다.")
            identifier = uuid.uuid4().hex[:20]
            from rag_index import QUERY_INSTRUCT
            embedding = {"model": route["model"], "endpoint": public_endpoint(route["endpoint"]),
                         "provider": "ollama" if route["provider"] == "ollama" else "openai",
                         "embed_field": "embed_text", "query_instruction_sha256": hashlib.sha256(QUERY_INSTRUCT.encode()).hexdigest()}
            parents = [v for v in self.versions() if matches(v["embedding"], route) and v["status"] == "ready"]
            value = {"id": identifier, "name": name.strip() or f"{route['model']} · {dataset['name']}",
                     "version": identifier, "notes": notes, "path": str(self.root / "vectordb" / f"version-{identifier}"),
                     "created_at": utc_now(), "finished_at": None, "status": "queued", "embedding": embedding,
                     "dataset": {**dataset, "snapshot_path": str(snapshot)}, "parent_id": parents[0]["id"] if parents else None,
                     "model_id": route["id"], "runtime_provider": route["provider"],
                     "model_revision": route.get("digest"), "model_details": route.get("model_details", {})}
            state = self._load()
            state["versions"][identifier] = value
            write_json(self.path, state)
            return value

    def update(self, identifier: str, **changes):
        with self.lock:
            state = self._load()
            if identifier not in state["versions"]:
                raise ValueError("벡터DB 버전을 찾을 수 없습니다.")
            state["versions"][identifier].update(changes)
            write_json(self.path, state)

    def activate(self, identifier: str, route: dict):
        with self.lock:
            version = next((v for v in self.versions() if v["id"] == identifier), None)
            if not version or version["status"] != "ready" or not matches(version["embedding"], route):
                raise ValueError("준비 완료된 DB와 동일한 임베딩 모델·서버를 선택하세요.")
            if version.get("model_revision") and version["model_revision"] != route.get("digest"):
                raise ValueError("임베딩 모델의 리비전이 변경되었습니다. 동일 리비전으로 복원하거나 새 DB를 생성하세요.")
            metadata = read_json(Path(version["path"]) / "index_metadata.json")
            if metadata.get("dataset_sha256") != version["dataset"].get("sha256"):
                raise ValueError("DB와 데이터셋 버전의 해시가 다릅니다.")
            if not bm25_store.exists(Path(version["path"])) or not (Path(version["path"]) / "qdrant").is_dir():
                raise ValueError("DB 색인 파일이 없습니다.")
            state = self._load()
            state["active"][self.route_key(route)] = identifier
            write_json(self.path, state)
            return version


store = VersionStore(Path(__file__).resolve().parent)

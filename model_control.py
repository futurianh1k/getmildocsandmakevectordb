"""Hardware-aware model catalog and durable role selection; no process-wide env mutation."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from hardware import inventory, recommend
from models import DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT
from performance import write_json

ROOT = Path(__file__).resolve().parent
ROLES = ("chat", "vision", "embedding", "ocr")
API_DEFAULTS = {"chat": "api:exaone", "vision": "api:qwen-vl", "embedding": "api:embedding", "ocr": "api:qwen-vl"}
_capability_cache: dict[str, list[str]] = {}


def remote_model(model: dict) -> bool:
    return bool(model.get("remote_model") or model.get("remote_host") or model.get("name", "").removesuffix(":latest").endswith("-cloud"))


def ollama_servers() -> dict:
    return {"text": os.getenv("OLLAMA_TEXT_ENDPOINT", "http://127.0.0.1:11436/v1").rstrip("/"),
            "vision": os.getenv("OLLAMA_VISION_ENDPOINT", "http://127.0.0.1:11437/v1").rstrip("/"),
            "existing": os.getenv("OLLAMA_ENDPOINT", "http://127.0.0.1:11434/v1").rstrip("/")}


def api_key(route: dict) -> str:
    if route["provider"] != "api":
        return os.getenv("LOCAL_API_KEY", "") if route["provider"] != "ollama" else ""
    role = route.get("key_role", "CHAT")
    key = os.getenv(role + "_API_KEY")
    if key is not None:
        return key
    return DEFAULT_LLM_API_KEY if route["endpoint"].rstrip("/") == DEFAULT_LLM_ENDPOINT.rstrip("/") else ""


def base_catalog() -> list[dict]:
    entries = []
    api_models = [("exaone", "EXAONE 4.0 32B", "furiosa-ai/EXAONE-4.0-32B-FP8", ["chat"], "CHAT"),
                  ("gpt-oss", "GPT-OSS 120B", "furiosa-ai/gpt-oss-120b", ["chat"], "CHAT"),
                  ("qwen-vl", "Qwen3-VL 32B", "furiosa-ai/Qwen3-VL-32B-Instruct", ["vision", "ocr"], "VLM"),
                  ("embedding", "Qwen3 Embedding 8B", "furiosa-ai/Qwen3-Embedding-8B", ["embedding"], "EMBED")]
    for slug, label, model, roles, key_role in api_models:
        endpoint = os.getenv(key_role + "_ENDPOINT") or DEFAULT_LLM_ENDPOINT
        entries.append({"id": "api:" + slug, "label": label, "model": model, "roles": roles,
                        "provider": "api", "endpoint": endpoint.rstrip("/"), "key_role": key_role, "min_gpu_mib": 0})
    for server, endpoint in ollama_servers().items():
        models = [("qwen3:4b", ["chat"], 6000), ("qwen3:8b", ["chat"], 10000),
                  ("qwen3:14b", ["chat"], 16000), ("qwen3:32b", ["chat"], 23000),
                  ("qwen3-vl:4b-instruct", ["vision", "ocr", "chat"], 7000),
                  ("qwen3-vl:8b-instruct", ["vision", "ocr", "chat"], 12000),
                  ("qwen3-vl:32b-instruct", ["vision", "ocr", "chat"], 24000),
                  ("qwen3-embedding:4b", ["embedding"], 5000), ("qwen3-embedding:8b", ["embedding"], 8000)]
        for model, roles, minimum in models:
            if server == "text" and "chat" not in roles and "embedding" not in roles:
                continue
            if server == "vision" and "vision" not in roles:
                continue
            entries.append({"id": f"ollama:{server}:{model}", "label": model, "model": model, "roles": roles,
                            "provider": "ollama", "endpoint": endpoint, "server": server, "min_gpu_mib": minimum,
                            "context": 8192, "quantization": "Q4_K_M"})
    if (ROOT / ".venv-ocr/bin/python").exists():
        for lang, label in [("korean", "PaddleOCR 한국어"), ("ch", "PaddleOCR 중국어·한자")]:
            entries.append({"id": "paddle:" + lang, "label": label, "model": lang, "roles": ["ocr"],
                            "provider": "paddle", "endpoint": "", "min_gpu_mib": 2500})
    for role, env, model_env in [("chat", "VLLM_ENDPOINT", "VLLM_MODEL"),
                                 ("vision", "VLLM_VISION_ENDPOINT", "VLLM_VISION_MODEL"),
                                 ("embedding", "VLLM_EMBED_ENDPOINT", "VLLM_EMBED_MODEL")]:
        if os.getenv(env) and os.getenv(model_env):
            entries.append({"id": f"vllm:{role}", "label": os.environ[model_env], "model": os.environ[model_env],
                            "provider": "vllm", "endpoint": os.environ[env].rstrip("/"),
                            "roles": [role, "ocr"] if role == "vision" else [role], "min_gpu_mib": 4000, "context": 8192})
    return entries


def _ollama_status(item: tuple[str, str]) -> dict:
    name, endpoint = item
    base = endpoint.removesuffix("/v1")
    result = {"name": name, "provider": "ollama", "endpoint": endpoint, "online": False, "models": [], "loaded": []}
    try:
        with httpx.Client(timeout=2) as http:
            response = http.get(base + "/api/tags")
            response.raise_for_status()
            result.update(online=True, models=response.json().get("models", []))
            for model in result["models"]:
                if remote_model(model):
                    continue
                digest = model.get("digest")
                if digest and digest not in _capability_cache:
                    try:
                        details = http.post(base + "/api/show", json={"model": model["name"]})
                        details.raise_for_status()
                        _capability_cache[digest] = details.json().get("capabilities", [])
                    except (httpx.HTTPError, ValueError):
                        continue
                model["capabilities"] = _capability_cache.get(digest, [])
            response = http.get(base + "/api/ps")
            response.raise_for_status()
            result["loaded"] = response.json().get("models", [])
            result["version"] = http.get(base + "/api/version").json().get("version")
    except (httpx.HTTPError, ValueError):
        pass
    return result


class ModelControl:
    def __init__(self, settings_path: Path | None = None):
        from version_store import VersionStore, store
        self.versions = store if store.root == ROOT else VersionStore(ROOT)
        self.path = settings_path or ROOT / "data/model-settings.json"
        self.lock = threading.RLock()
        self.cached = None
        self.expires = 0.0

    def catalog(self, refresh=False) -> dict:
        with self.lock:
            if self.cached and not refresh and time.monotonic() < self.expires:
                return self.cached
            with ThreadPoolExecutor(3) as pool:
                servers = list(pool.map(_ollama_status, ollama_servers().items()))
            entries = base_catalog()
            by_id = {e["id"]: e for e in entries}
            for server in servers:
                for model in server["models"]:
                    name = model.get("name", "")
                    if remote_model(model):
                        continue
                    model_id = f"ollama:{server['name']}:{name}"
                    if model_id not in by_id:
                        capabilities = model.get("capabilities", [])
                        families = model.get("details", {}).get("families") or []
                        embed = "embedding" in capabilities or any(x in name for x in ["embed", "bge-"])
                        vision = "vision" in capabilities or "clip" in families or "-vl" in name
                        roles = ["embedding"] if embed else ["chat", "vision", "ocr"] if vision else ["chat"]
                        by_id[model_id] = {"id": model_id, "label": name, "model": name, "roles": roles,
                            "provider": "ollama", "endpoint": server["endpoint"], "server": server["name"],
                            "min_gpu_mib": int(model.get("size", 0) / 2**20 * 1.3) + 1500, "context": 8192}
                    by_id[model_id].update(downloaded=True, model_details=model.get("details", {}),
                                           size_bytes=model.get("size"), digest=model.get("digest"))
            server_map = {s["name"]: s for s in servers}
            for entry in by_id.values():
                entry["fits_hardware"] = True
                if entry["provider"] == "api":
                    entry.update(ready=bool(api_key(entry)), status="configured" if api_key(entry) else "key_required")
                elif entry["provider"] == "ollama":
                    server = server_map[entry["server"]]
                    entry.update(ready=server["online"] and entry.get("downloaded", False),
                                 status="downloaded" if entry.get("downloaded") else "download_required" if server["online"] else "server_offline")
                    entry["loaded"] = next((m for m in server["loaded"] if m.get("name") == entry["model"]), None)
                elif entry["provider"] == "vllm":
                    try:
                        r = httpx.get(entry["endpoint"] + "/models", timeout=2, headers={"Authorization": f"Bearer {os.getenv('LOCAL_API_KEY','')}"})
                        entry["ready"] = r.is_success and any(m.get("id") == entry["model"] for m in r.json().get("data", []))
                    except (httpx.HTTPError, ValueError):
                        entry["ready"] = False
                    entry["status"] = "ready" if entry["ready"] else "server_offline"
                    servers.append({"name": entry["id"], "provider": "vllm", "endpoint": entry["endpoint"],
                                    "online": entry["ready"], "models": [{"name": entry["model"]}], "loaded": []})
                else:
                    entry.update(ready=True, status="installed")
            self.cached = {"entries": list(by_id.values()), "servers": servers}
            self.expires = time.monotonic() + 10
            return self.cached

    def defaults(self, host: dict) -> dict:
        if not host["local_ai_allowed"]:
            choices = dict(API_DEFAULTS)
        else:
            placement = recommend(host["gpu"]["devices"])["placements"]
            choices = {"chat": "ollama:text:" + placement[0]["models"][0],
                       "embedding": "ollama:text:qwen3-embedding:4b",
                       "vision": "ollama:vision:" + placement[1]["models"][0],
                       "ocr": "ollama:vision:" + placement[1]["models"][0]}
            if len(host["gpu"]["devices"]) == 1:
                for role in ("vision", "ocr"):
                    choices[role] = choices[role].replace("ollama:vision:", "ollama:text:")
            known = {e["id"]: e for e in base_catalog()}
            for role, chosen in list(choices.items()):
                assigned = placement[1 if role in {"vision", "ocr"} else 0]["gpu"]
                role_capacity = next(g["memory_total_mib"] or 0 for g in host["gpu"]["devices"] if g["index"] == assigned)
                if role_capacity < known[chosen]["min_gpu_mib"]:
                    choices[role] = API_DEFAULTS[role]
        return {"version": 1, "mode": "auto", "choices": choices, "rerank": False}

    def settings(self, host=None) -> dict:
        host = host or inventory()
        with self.lock:
            if self.path.exists():
                return json.loads(self.path.read_text())
            return self.defaults(host)

    def route(self, role: str, settings=None, host=None, *, require_ready=True) -> dict:
        host, settings = host or inventory(), settings or self.settings(host)
        if settings["mode"] == "local" and not host["local_ai_allowed"]:
            raise ValueError("이 장비에서는 GPU를 사용할 수 없습니다. API 모드를 선택하세요.")
        chosen = settings["choices"].get(role, API_DEFAULTS[role])
        if settings["mode"] == "api" or not host["local_ai_allowed"]:
            candidate = next((e for e in self.catalog()["entries"] if e["id"] == chosen and e["provider"] == "api"), None)
            chosen = candidate["id"] if candidate else API_DEFAULTS[role]
        entry = next((e for e in self.catalog()["entries"] if e["id"] == chosen and role in e["roles"]), None)
        if not entry:
            raise ValueError(f"{role} 모델이 등록되어 있지 않습니다. 모델을 다시 선택하세요.")
        if settings["mode"] == "local" and entry["provider"] == "api":
            raise ValueError("온프레미스 모드에서는 모든 역할에 로컬 모델을 선택하세요.")
        if entry["provider"] != "api":
            capacity = max((g["memory_total_mib"] or 0 for g in host["gpu"]["devices"]), default=0)
            if entry.get("server") in {"text", "vision"}:
                placement = recommend(host["gpu"]["devices"])["placements"][1 if entry["server"] == "vision" else 0]
                capacity = next(g["memory_total_mib"] or 0 for g in host["gpu"]["devices"] if g["index"] == placement["gpu"])
            if capacity < entry["min_gpu_mib"]:
                raise ValueError("선택한 모델의 시작 설정에 필요한 GPU 메모리가 부족합니다.")
        if require_ready and not entry["ready"]:
            raise ValueError("모델 또는 서버 준비가 필요합니다. 장비·모델 탭에서 다운로드 및 서버 상태를 확인하세요.")
        return {**entry, "api_key": api_key(entry)}

    def save(self, mode: str, choices: dict, rerank=False) -> dict:
        if mode not in {"auto", "api", "local"} or set(choices) != set(ROLES):
            raise ValueError("실행 모드와 네 역할의 모델을 모두 선택하세요.")
        host = inventory()
        known = {e["id"]: e for e in self.catalog()["entries"]}
        for role, chosen in choices.items():
            if chosen not in known or role not in known[chosen]["roles"]:
                raise ValueError(f"{role}에 사용할 수 없는 모델입니다.")
            local = known[chosen]["provider"] != "api"
            if local and (not host["local_ai_allowed"] or mode == "api"):
                raise ValueError("GPU 없는 장비 또는 API 모드에서는 로컬 모델을 선택할 수 없습니다.")
            if not local and mode == "local":
                raise ValueError("온프레미스 모드에서는 API 모델을 선택할 수 없습니다.")
        if mode == "local" and rerank:
            raise ValueError("현재 리랭커는 API 전용입니다. 온프레미스 모드에서는 리랭킹을 끄세요.")
        value = {"version": 1, "mode": mode, "choices": choices, "rerank": bool(rerank)}
        for role in ROLES:
            self.route(role, value, host, require_ready=False)
        with self.lock:
            write_json(self.path, value)
        return value

    def database(self, route: dict) -> dict:
        selected = self.versions.selected(route)
        if selected:
            return {"path": selected["path"], "ready": True, "dimension": selected["dimension"],
                    "points": selected["points"], "version_id": selected["id"],
                    "dataset": selected["dataset"], "name": selected["name"]}
        roots = [Path(os.getenv("RAG_DB_DIR", "vectordb"))] + sorted((ROOT / "vectordb").glob("*/index_metadata.json"))
        for source in roots:
            meta = source if source.name == "index_metadata.json" else source / "index_metadata.json"
            if meta.parent.name.startswith("version-"):
                # Managed builds become queryable only after explicit activation.
                continue
            if not meta.exists():
                continue
            try:
                value = json.loads(meta.read_text())
                identity = value["embedding"]
                from rag_index import QUERY_INSTRUCT
                expected_provider = "ollama" if route["provider"] == "ollama" else "openai"
                if (identity["model"] == route["model"] and identity["endpoint"] == route["endpoint"]
                        and identity.get("provider", "openai") == expected_provider
                        and identity.get("query_instruction_sha256") == hashlib.sha256(QUERY_INSTRUCT.encode()).hexdigest()):
                    if value["status"] != "ready":
                        continue
                    return {"path": str(meta.parent.resolve()), "ready": True,
                            "dimension": value["dimension"], "points": value.get("stats", {}).get("points", 0),
                            "dataset_sha256": value.get("dataset_sha256"), "dataset_path": value.get("dataset_path")}
            except (ValueError, KeyError, OSError):
                continue
        slug = route["model"].lower().replace("/", "-").replace(":", "-")
        tag = hashlib.sha256((route["model"] + route["endpoint"]).encode()).hexdigest()[:8]
        return {"path": str(ROOT / "vectordb" / f"local-{slug}-{tag}"), "ready": False, "dimension": None, "points": 0}

    def view(self, refresh=False) -> dict:
        host = inventory(refresh=refresh)
        catalog = self.catalog(refresh=refresh)
        settings = self.settings(host)
        effective = {}
        for entry in catalog["entries"]:
            if entry["provider"] != "api":
                capacity = max((g["memory_total_mib"] or 0 for g in host["gpu"]["devices"]), default=0)
                placements = recommend(host["gpu"]["devices"])["placements"]
                if placements and entry.get("server") in {"text", "vision"}:
                    gpu = placements[1 if entry["server"] == "vision" else 0]["gpu"]
                    capacity = next(g["memory_total_mib"] or 0 for g in host["gpu"]["devices"] if g["index"] == gpu)
                entry["fits_hardware"] = host["local_ai_allowed"] and capacity >= entry["min_gpu_mib"]
        for role in ROLES:
            try:
                route = self.route(role, settings, host, require_ready=False)
                effective[role] = {k: v for k, v in route.items() if k != "api_key"}
            except ValueError as exc:
                effective[role] = {"error": str(exc)}
        db = self.database(effective["embedding"]) if "model" in effective["embedding"] else {"ready": False}
        return {"hardware": host, "recommendation": recommend(host["gpu"]["devices"]), **catalog,
                "settings": settings, "effective": effective, "database": db}


control = ModelControl()

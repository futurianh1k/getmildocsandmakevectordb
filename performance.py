"""단계 시간/자원과 API가 실제 반환한 usage를 기록한다. 본문과 인증키는 기록하지 않는다."""
from __future__ import annotations

import json
import platform
try:
    import resource
except ImportError:  # Windows 개발 환경
    resource = None
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def public_endpoint(value: str) -> str:
    u = urlsplit(value)
    host = u.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = host + (f":{u.port}" if u.port else "")
    return urlunsplit((u.scheme, netloc, u.path, "", ""))


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class UsageMetrics:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.events: list[dict] = []
        self.lock = threading.Lock()

    def record(self, *, operation: str, model: str, endpoint: str, seconds: float,
               usage: dict | None = None, items: int = 1, characters: int = 0,
               status: str = "ok", http_status: int | None = None):
        event = {"utc": utc_now(), "operation": operation, "model": model,
                 "endpoint": public_endpoint(endpoint), "seconds": seconds, "items": items,
                 "input_characters": characters, "status": status, "http_status": http_status,
                 "usage": usage or None, "usage_source": "response" if usage else "unreported"}
        with self.lock:
            self.events.append(event)
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def summary(self) -> dict:
        with self.lock:
            events = list(self.events)
        ok = [e for e in events if e["status"] == "ok"]
        groups = {}
        for op in sorted({e["operation"] for e in events}):
            rows = [e for e in events if e["operation"] == op]
            succeeded = [e for e in rows if e["status"] == "ok"]
            def total(*keys):
                values = [next((e["usage"][k] for k in keys if k in (e["usage"] or {})), None)
                          for e in succeeded]
                known = [v for v in values if isinstance(v, (int, float))]
                return sum(known) if known else None
            groups[op] = {"attempts": len(rows), "successful_requests": len(succeeded),
                          "failed_attempts": len(rows) - len(succeeded),
                          "requests_without_usage": sum(not e["usage"] for e in succeeded),
                          "items": sum(e["items"] for e in succeeded),
                          "input_characters": sum(e["input_characters"] for e in succeeded),
                          "request_seconds_sum": sum(e["seconds"] for e in rows),
                          "reported_prompt_tokens": total("prompt_tokens", "input_tokens"),
                          "reported_completion_tokens": total("completion_tokens", "output_tokens"),
                          "reported_total_tokens": total("total_tokens")}
        return {"attempts": len(events), "successful_requests": len(ok), "operations": groups}


class StageTimer:
    def __init__(self):
        self.started_utc = utc_now()
        self.started = time.perf_counter()
        self.cpu = resource.getrusage(resource.RUSAGE_SELF) if resource else None
        self.process_cpu = time.process_time()

    def finish(self) -> dict:
        end = resource.getrusage(resource.RUSAGE_SELF) if resource else None
        return {"started_utc": self.started_utc, "finished_utc": utc_now(),
                "wall_seconds": time.perf_counter() - self.started,
                "cpu_user_seconds": end.ru_utime - self.cpu.ru_utime if end else time.process_time() - self.process_cpu,
                "cpu_system_seconds": end.ru_stime - self.cpu.ru_stime if end else None,
                "process_peak_rss_mib": end.ru_maxrss / (1024 * 1024 if platform.system() == "Darwin" else 1024) if end else None}

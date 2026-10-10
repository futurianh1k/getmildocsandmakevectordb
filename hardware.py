"""Live host inventory. No model inference is ever routed to a CPU fallback."""
from __future__ import annotations

import csv
import io
import os
import platform
import shutil
import subprocess
import threading
import time
from pathlib import Path

import psutil

_lock = threading.Lock()
_cached: dict = {}
_expires = 0.0


def _number(value: str):
    try:
        return float(value.strip())
    except ValueError:
        return None


def detect_gpus() -> dict:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return {"status": "absent", "devices": [], "message": "NVIDIA GPU를 감지하지 못했습니다. API 모델을 사용합니다."}
    fields = "index,uuid,name,memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw,power.limit,driver_version"
    try:
        result = subprocess.run([executable, f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=5, check=False)
        if result.returncode:
            return {"status": "unavailable", "devices": [], "message": "GPU 드라이버에 접근할 수 없습니다. API 모델을 사용합니다."}
        devices = []
        for row in csv.reader(io.StringIO(result.stdout)):
            if len(row) != 10:
                continue
            devices.append({"index": int(row[0]), "uuid": row[1].strip(), "name": row[2].strip(),
                            **{key: _number(row[n]) for n, key in enumerate(
                                ["memory_total_mib", "memory_used_mib", "utilization_percent", "temperature_c",
                                 "power_watts", "power_limit_watts"], start=3)}, "driver": row[9].strip()})
        return {"status": "ready" if devices else "absent", "devices": devices,
                "message": f"GPU {len(devices)}개 감지" if devices else "GPU가 없습니다. API 모델을 사용합니다."}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"status": "unavailable", "devices": [], "message": "GPU 상태 조회에 실패했습니다. API 모델을 사용합니다."}


def cpu_name() -> str:
    if platform.system() == "Linux":
        try:
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    return platform.processor() or platform.machine()


def inventory(refresh: bool = False) -> dict:
    global _cached, _expires
    with _lock:
        if not refresh and time.monotonic() < _expires:
            return _cached
        memory = psutil.virtual_memory()
        disk = shutil.disk_usage(Path(__file__).resolve().parent)
        gpu = detect_gpus()
        gpu_available = gpu["status"] == "ready"
        _cached = {"sampled_at": time.time(), "hostname": platform.node(), "os": platform.platform(),
                   "cpu": {"name": cpu_name(), "physical_cores": psutil.cpu_count(logical=False),
                           "logical_cores": os.cpu_count(), "utilization_percent": psutil.cpu_percent()},
                   "memory": {"total_gib": memory.total / 2**30, "used_gib": memory.used / 2**30,
                              "available_gib": memory.available / 2**30, "utilization_percent": memory.percent},
                   "disk": {"total_gib": disk.total / 2**30, "free_gib": disk.free / 2**30},
                   "gpu": gpu, "local_ai_allowed": gpu_available,
                   "execution_policy": "gpu_or_api" if gpu_available else "api_only"}
        _expires = time.monotonic() + 3
        return _cached


def recommend(devices: list[dict]) -> dict:
    """VRAM planning is per device, never sum two unrelated GPUs as one memory pool."""
    if not devices:
        return {"runtime": "api", "message": "GPU 없는 장비: OCR·임베딩·LLM·VLM 모두 API만 사용", "placements": []}
    ordered = sorted(devices, key=lambda g: g["memory_total_mib"] or 0, reverse=True)
    biggest = ordered[0]["memory_total_mib"] or 0
    text = "qwen3:14b" if biggest >= 22000 else "qwen3:8b" if biggest >= 12000 else "qwen3:4b"
    vision_memory = (ordered[1] if len(ordered) > 1 else ordered[0])["memory_total_mib"] or 0
    vision = "qwen3-vl:8b-instruct" if vision_memory >= 16000 else "qwen3-vl:4b-instruct"
    embedding = "qwen3-embedding:4b"
    return {"runtime": "ollama", "message": "GPU별로 역할을 나누고 양자화·KV cache·동시성을 조절합니다.",
            "placements": [{"gpu": ordered[0]["index"], "uuid": ordered[0]["uuid"], "roles": ["chat", "embedding"],
                            "models": [text, embedding], "context": 8192, "parallel": 2 if biggest >= 22000 else 1},
                           {"gpu": ordered[1]["index"] if len(ordered) > 1 else ordered[0]["index"],
                            "uuid": ordered[1]["uuid"] if len(ordered) > 1 else ordered[0]["uuid"],
                            "roles": ["vision", "ocr"], "models": [vision], "context": 8192,
                            "parallel": 2 if len(ordered) > 1 and (ordered[1]["memory_total_mib"] or 0) >= 22000 else 1}],
            "shared_gpu": len(ordered) == 1,
            "notes": ["크기가 커지는 것만으로 한국어 OCR/검색 정확도가 보장되지는 않습니다.",
                      "GPU 없는 장비에서는 로컬 모델 선택과 CPU fallback을 막습니다.",
                      "대형 30B/32B 모델은 다른 모델과 메모리를 공유하지 않는 별도 프로필로 실행합니다."]}

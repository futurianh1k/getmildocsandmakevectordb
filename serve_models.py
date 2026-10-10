"""Launch a role on the recommended GPU using Ollama or a configured vLLM install."""
import argparse
import os
import shutil
from pathlib import Path

from hardware import inventory, recommend


def launch_plan(role, runtime, gpu=None):
    host = inventory(refresh=True)
    if not host["local_ai_allowed"]:
        raise ValueError("GPU를 사용할 수 없습니다. 모델 서버를 시작하지 않고 웹 UI의 API 모드를 사용하세요.")
    placements = recommend(host["gpu"]["devices"])["placements"]
    item = placements[1 if role == "vision" else 0]
    device = next((g for g in host["gpu"]["devices"] if g["index"] == (gpu if gpu is not None else item["gpu"])), None)
    if not device:
        raise ValueError("GPU 번호가 없습니다.")
    if role == "vision" and len(host["gpu"]["devices"]) == 1 and runtime == "ollama":
        raise ValueError("GPU가 하나면 text Ollama 서버를 LLM·VLM·임베딩이 함께 사용합니다. --role text를 실행하세요.")
    root = Path(__file__).resolve().parent
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": device["uuid"]}
    if runtime == "ollama":
        if role == "embedding":
            raise ValueError("Ollama 임베딩은 text 서버를 함께 사용합니다.")
        packaged = root / "data/model-runtime/ollama-v0.40.2/bin/ollama"
        executable = str(packaged) if packaged.exists() else shutil.which("ollama")
        if not executable:
            raise ValueError("Ollama GPU 패키지를 먼저 설치하세요. docs/model-control.md 참고.")
        env.update(OLLAMA_HOST=f"127.0.0.1:{11437 if role == 'vision' else 11436}",
                   OLLAMA_MODELS=str(root / "data/ollama-models"), OLLAMA_KEEP_ALIVE="15m",
                   OLLAMA_NUM_PARALLEL="2" if (device["memory_total_mib"] or 0) >= 22000 else "1",
                   OLLAMA_MAX_LOADED_MODELS="1" if role == "vision" or len(host["gpu"]["devices"]) == 1 else "2",
                   OLLAMA_CONTEXT_LENGTH="8192", OLLAMA_FLASH_ATTENTION="1", OLLAMA_KV_CACHE_TYPE="q8_0",
                   OLLAMA_VULKAN="0", OLLAMA_NO_CLOUD="1")
        command = [executable, "serve"]
    else:
        executable = shutil.which("vllm")
        if not executable:
            raise ValueError("vLLM이 설치되어 있지 않습니다. 현재 OS/드라이버와 맞는 vLLM 환경을 준비하세요.")
        model = {"text": "Qwen/Qwen3-14B-AWQ", "vision": "Qwen/Qwen3-VL-8B-Instruct",
                 "embedding": "Qwen/Qwen3-Embedding-4B"}[role]
        port = {"text": 8400, "vision": 8500, "embedding": 8600}[role]
        command = [executable, "serve", model, "--host", "127.0.0.1", "--port", str(port),
                   "--max-model-len", "8192", "--max-num-seqs", "2", "--gpu-memory-utilization",
                   {"text": "0.48", "embedding": "0.32", "vision": "0.85"}[role]]
        if role == "embedding":
            command += ["--runner", "pooling"]
        if role == "vision":
            command += ["--limit-mm-per-prompt", '{"image":1,"video":0}']
    return command, env, {"runtime": runtime, "role": role, "gpu": device["index"], "uuid": device["uuid"]}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--role", choices=["text", "vision", "embedding"], default="text")
    ap.add_argument("--runtime", choices=["ollama", "vllm"], default="ollama")
    ap.add_argument("--gpu", type=int)
    ap.add_argument("--plan", action="store_true")
    args = ap.parse_args()
    try:
        command, env, details = launch_plan(args.role, args.runtime, args.gpu)
    except ValueError as exc:
        ap.error(str(exc))
    print(details, flush=True)
    if args.plan:
        print(command, flush=True)
        return
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    main()

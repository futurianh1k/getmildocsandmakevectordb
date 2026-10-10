#!/usr/bin/env bash
#
# docker compose 래퍼. 인자를 그대로 넘기면서 두 가지를 먼저 해 준다.
#
#   1. APP_UID/APP_GID 를 호스트 사용자로 맞춘다.
#      컨테이너를 고정 uid 로 띄우면 호스트가 소유한 bind mount(data/ dataset/ vectordb/)에 쓸 수 없다.
#   2. 산출물 폴더를 미리 만든다.
#      compose 가 없는 bind mount 경로를 root 소유로 만들어 버리는 것을 막는다.
#
#   ./scripts/docker.sh up -d app
#   ./scripts/docker.sh --profile rocky up -d app-rocky
#   ./scripts/docker.sh run --rm app python rag_index.py build
#   ./scripts/docker.sh down
#
set -euo pipefail
cd "$(dirname "$0")/.."

[[ -f .env ]] || { cp .env.example .env; echo "note: .env 를 만들었다. LLM_API_KEY 를 채운다." >&2; }

mkdir -p data/runs dataset vectordb eval

export APP_UID="$(id -u)" APP_GID="$(id -g)"

if docker compose version >/dev/null 2>&1; then
  exec docker compose "$@"
elif command -v docker-compose >/dev/null 2>&1; then
  exec docker-compose "$@"
else
  echo "docker compose 를 찾을 수 없다." >&2
  exit 1
fi

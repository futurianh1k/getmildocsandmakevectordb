#!/usr/bin/env bash
# Linux x86_64 공식 CUDA 포함 배포본. 시스템 Ollama와 사용자 캐시를 바꾸지 않는다.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $(uname -m) == x86_64 ]] || { echo '이 설치 스크립트는 Linux x86_64용입니다.' >&2; exit 1; }
for dependency in curl zstd tar sha256sum; do
  command -v "$dependency" >/dev/null || { echo "필요한 명령: $dependency" >&2; exit 1; }
done
TASK_VERSION=v0.40.2
TASK_PACKAGE="data/model-runtime/ollama-linux-amd64-${TASK_VERSION}.tar.zst"
TASK_TARGET="data/model-runtime/ollama-${TASK_VERSION}"
mkdir -p data/model-runtime "$TASK_TARGET"
if [[ ! -f "$TASK_PACKAGE" ]]; then
  curl --fail --location --retry 3 "https://github.com/ollama/ollama/releases/download/${TASK_VERSION}/ollama-linux-amd64.tar.zst" -o "$TASK_PACKAGE.part"
  mv "$TASK_PACKAGE.part" "$TASK_PACKAGE"
fi
printf '%s  %s\n' '726bee78706c281b0eeef00746efe51a044d71c592c3f0b195820707f31fdf04' "$TASK_PACKAGE" | sha256sum --check
zstd -dc "$TASK_PACKAGE" | tar -xf - -C "$TASK_TARGET"
echo '설치 완료. .venv/bin/python serve_models.py --role text / --role vision'

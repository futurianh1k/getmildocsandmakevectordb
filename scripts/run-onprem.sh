#!/usr/bin/env bash
# 역할별 선택은 웹 UI와 data/model-settings.json에서 관리한다.
# GPU 모델 서버는 serve_models.py로 별도 실행한다. docs/model-control.md 참고.
set -euo pipefail
cd "$(dirname "$0")/.."
exec bash scripts/run.sh "$@"

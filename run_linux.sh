#!/usr/bin/env bash
# 호환용 래퍼. 실제 내용은 scripts/ 로 옮겼다.
#   환경 구축: scripts/setup-linux.sh   (OS 패키지 + venv + Playwright)
#   실행:      scripts/run.sh           (옵션: --host/--port/--reload)
#
# 이전 버전은 `python3 -m venv`를 썼는데, Rocky Linux 8 의 기본 python3 는 3.6 이라
# 코드의 3.10+ 문법에서 바로 깨진다. setup-linux.sh 가 3.11+ 를 골라 준다.
set -euo pipefail
cd "$(dirname "$0")"

[[ -x .venv/bin/python ]] || ./scripts/setup-linux.sh "$@"
exec ./scripts/run.sh

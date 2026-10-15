#!/usr/bin/env bash
#
# 커밋·배포 전 점검. CI(.github/workflows/ci.yml)와 같은 순서로 돈다.
#
#   ./scripts/check.sh            # 린트 + 단위·API 테스트(커버리지)
#   ./scripts/check.sh --e2e      # 위에 더해 실제 Chromium 브라우저 테스트(tests/e2e_*.py)
#
# 브라우저 테스트는 Chromium 이 필요하다: .venv/bin/python -m playwright install chromium
#
set -euo pipefail
cd "$(dirname "$0")/.."
# 임시 파일도 /home 의 data/tmp 에 둔다. 정하지 않으면 도구들(Playwright 첨부 다운로드, Ollama, 테스트)이
# 루트(/) 의 /tmp 를 쓰는데, 루트 파티션은 작고(70GB) 시스템 영역으로 이미 차 있다. 바꾸려면 MND_TMPDIR.
export TMPDIR="${MND_TMPDIR:-$PWD/data/tmp}"
mkdir -p "$TMPDIR"
PY="${PYTHON:-.venv/bin/python}"
[[ -x "$PY" ]] || PY=python

"$PY" -m ruff check .
"$PY" -m pytest -q --cov --cov-report=term-missing:skip-covered

if [[ "${1:-}" == "--e2e" ]]; then
  for test in tests/e2e_*.py; do
    echo "== $test"
    "$PY" "$test"
  done
fi

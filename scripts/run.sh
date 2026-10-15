#!/usr/bin/env bash
#
# 웹 UI 실행. setup-linux.sh 를 먼저 한 번 돌려야 한다.
#
#   ./scripts/run.sh                 # 127.0.0.1:8000 (기본: 로컬만)
#   ./scripts/run.sh --port 8080
#   ./scripts/run.sh --reload            # 개발용 자동 재시작
#   ./scripts/run.sh --host 0.0.0.0      # 외부 노출. .env 에 APP_API_TOKEN 이 있어야 한다.
#
# 터미널에 붙어서 도는 개발용 실행이다. 백그라운드로 띄우고 관리하려면 ./scripts/server.sh 를 쓴다.
# 기본값은 로컬 접근이다. 127.0.0.1 이외 주소로 열려면 APP_API_TOKEN 을 설정해야 한다.
#
set -euo pipefail
cd "$(dirname "$0")/.."
# 임시 파일도 /home 의 data/tmp 에 둔다. 정하지 않으면 도구들(Playwright 첨부 다운로드, Ollama, 테스트)이
# 루트(/) 의 /tmp 를 쓰는데, 루트 파티션은 작고(70GB) 시스템 영역으로 이미 차 있다. 바꾸려면 MND_TMPDIR.
export TMPDIR="${MND_TMPDIR:-$PWD/data/tmp}"
mkdir -p "$TMPDIR"

[[ -x .venv/bin/python ]] || { echo "venv 가 없다. ./scripts/setup-linux.sh 를 먼저 실행한다." >&2; exit 1; }

HOST="${HOST:-127.0.0.1}" PORT="${PORT:-8000}" RELOAD=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --host)   HOST="$2"; shift 2 ;;
    --port)   PORT="$2"; shift 2 ;;
    --reload) RELOAD="--reload"; shift ;;
    *) echo "알 수 없는 옵션: $1" >&2; exit 2 ;;
  esac
done

if [[ $HOST != 127.0.0.1 && $HOST != localhost && $HOST != ::1 && -z ${APP_API_TOKEN:-} ]] \
   && ! grep -Eq '^(export +)?APP_API_TOKEN=.+' .env 2>/dev/null; then
  echo "오류: $HOST 로 열려면 .env 에 APP_API_TOKEN 을 설정해야 한다. 인증 없이 외부에 노출하지 않는다." >&2
  exit 1
fi

# Qdrant 로컬 모드는 한 프로세스만 vectordb/ 를 열 수 있다. 색인 작업과 동시에 띄우면
# 서버가 색인을 못 읽고 503 을 낸다. 미리 알려 준다.
if [[ -d vectordb/qdrant ]] && pgrep -af 'rag_index\.py|rag_eval\.py' >/dev/null; then
  echo "경고: rag_index.py / rag_eval.py 가 실행 중이다. Qdrant 로컬 모드는 동시 접근이 안 된다." >&2
fi

echo "http://${HOST/0.0.0.0/127.0.0.1}:$PORT"
exec .venv/bin/python -m uvicorn app:app --host "$HOST" --port "$PORT" $RELOAD

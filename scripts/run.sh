#!/usr/bin/env bash
#
# 웹 UI 실행. setup-linux.sh 를 먼저 한 번 돌려야 한다.
#
#   ./scripts/run.sh                 # 127.0.0.1:8000 (기본: 로컬만)
#   ./scripts/run.sh --port 8080
#   ./scripts/run.sh --reload            # 개발용 자동 재시작
#   ./scripts/run.sh --host 0.0.0.0      # 외부 노출. 아래 경고를 읽고 쓴다.
#
# 기본값은 로컬 접근이다. 모델 선택·다운로드·문서 수집 API에는 인증이 없다.
# 외부 접근이 필요하면 인증 프록시 뒤에서 실행한다.
#
set -euo pipefail
cd "$(dirname "$0")/.."

[[ -x .venv/bin/python ]] || { echo "venv 가 없다. ./scripts/setup-linux.sh 를 먼저 실행한다." >&2; exit 1; }

HOST="${HOST:-127.0.0.1}" PORT="${PORT:-8000}" RELOAD=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --host)   HOST="$2"; shift 2
              [[ $HOST == 127.0.0.1 || $HOST == localhost ]] || \
                echo "경고: $HOST 로 연다. 인증 프록시 설정을 확인한다(위 주석 참고)." >&2 ;;
    --port)   PORT="$2"; shift 2 ;;
    --reload) RELOAD="--reload"; shift ;;
    *) echo "알 수 없는 옵션: $1" >&2; exit 2 ;;
  esac
done

# Qdrant 로컬 모드는 한 프로세스만 vectordb/ 를 열 수 있다. 색인 작업과 동시에 띄우면
# 서버가 색인을 못 읽고 503 을 낸다. 미리 알려 준다.
if [[ -d vectordb/qdrant ]] && pgrep -af 'rag_index\.py|rag_eval\.py' >/dev/null; then
  echo "경고: rag_index.py / rag_eval.py 가 실행 중이다. Qdrant 로컬 모드는 동시 접근이 안 된다." >&2
fi

echo "http://${HOST/0.0.0.0/127.0.0.1}:$PORT"
exec .venv/bin/python -m uvicorn app:app --host "$HOST" --port "$PORT" $RELOAD

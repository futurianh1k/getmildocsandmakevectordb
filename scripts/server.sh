#!/usr/bin/env bash
#
# 웹 서버와 로컬 모델 서버를 백그라운드로 띄우고 관리한다. setup-linux.sh 를 먼저 한 번 돌려야 한다.
#
#   ./scripts/server.sh start             # 모델 서버(GPU 가 있으면) + 웹 서버
#   ./scripts/server.sh start web         # 웹 서버만
#   ./scripts/server.sh start models      # 모델 서버만 (text: GPU 0, vision: GPU 1, 로컬 리랭커를 골랐으면 rerank 도)
#   ./scripts/server.sh start rerank      # 로컬 리랭커 서버만 (첫 실행 때 모델을 내려받는다)
#   ./scripts/server.sh stop [web|models|all]
#   ./scripts/server.sh restart [web|models|all]
#   ./scripts/server.sh status
#   ./scripts/server.sh logs [web|text|vision|rerank]    # 로그를 따라가며 본다 (Ctrl+C 로 종료)
#   ./scripts/server.sh run <web|text|vision|rerank>      # 전경 실행 (systemd 가 쓴다)
#
# ./scripts/systemd.sh install 로 systemd 서비스로 설치하면 start/stop/restart 는 systemctl --user 에 맡긴다.
# 그때부터 서버가 죽으면 다시 뜨고, 재부팅하면 저절로 뜬다.
#
# 환경변수: HOST(기본 127.0.0.1), PORT(기본 8000)
# 터미널에 붙여서 개발용으로 띄우려면 ./scripts/run.sh 를 쓴다.
#
set -euo pipefail
# 아래에서 저장소 루트로 옮겨 가므로, 자기 자신은 절대 경로로 부른다(어느 폴더에서 실행해도 된다).
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."
# 임시 파일도 /home 의 data/tmp 에 둔다. 정하지 않으면 도구들(Playwright 첨부 다운로드, Ollama, 테스트)이
# 루트(/) 의 /tmp 를 쓰는데, 루트 파티션은 작고(70GB) 시스템 영역으로 이미 차 있다. 바꾸려면 MND_TMPDIR.
export TMPDIR="${MND_TMPDIR:-$PWD/data/tmp}"
mkdir -p "$TMPDIR"

HOST="${HOST:-127.0.0.1}" PORT="${PORT:-8000}"
PY=.venv/bin/python
LOG_ROTATE_BYTES=$((20 * 1024 * 1024))
MODELS_PY=.venv-models/bin/python
RERANK_PORT="${RERANK_PORT:-8410}"
declare -A PIDFILE=([web]=data/web-server.pid [text]=data/model-text.pid [vision]=data/model-vision.pid [rerank]=data/model-rerank.pid)
declare -A LOGFILE=([web]=data/web-server.log [text]=data/model-text.log [vision]=data/model-vision.log [rerank]=data/model-rerank.log)
declare -A PATTERN=([web]="uvicorn app:app" [text]="ollama|serve_models" [vision]="ollama|serve_models" [rerank]="local_rerank_server")
declare -A LABEL=([web]="웹 서버" [text]="모델 서버(text: LLM·임베딩)" [vision]="모델 서버(vision: VLM·OCR)" [rerank]="모델 서버(rerank: 리랭커)")
declare -A MODEL_PORT=([text]=11436 [vision]=11437 [rerank]=$RERANK_PORT)
# 시작을 기다리는 횟수(0.5초 단위). 리랭커는 첫 실행 때 모델을 내려받고 GPU 에 올린다.
declare -A WAIT_TRIES=([web]=60 [text]=60 [vision]=60 [rerank]=1200)

die() { echo "오류: $*" >&2; exit 1; }

[[ -x $PY ]] || die "venv 가 없다. ./scripts/setup-linux.sh 를 먼저 실행한다."
mkdir -p data

# pid 파일의 프로세스가 살아 있고 우리가 띄운 종류가 맞을 때만 그 pid 를 돌려준다.
# (재부팅 뒤 같은 번호를 다른 프로세스가 쓰고 있을 수 있다.)
running_pid() {
  local pid
  pid=$(cat "${PIDFILE[$1]}" 2>/dev/null) || return 1
  [[ $pid =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -Eq "${PATTERN[$1]}" || return 1
  echo "$pid"
}

port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

health_url() {
  case $1 in
    web) echo "http://127.0.0.1:$PORT/health" ;;
    rerank) echo "http://127.0.0.1:${MODEL_PORT[$1]}/healthz" ;;
    *) echo "http://127.0.0.1:${MODEL_PORT[$1]}/api/version" ;;
  esac
}

service_url() { health_url "$1" | sed -E 's#/(health|healthz|api/version)$##'; }

# 웹 설정(장비·모델 탭)에서 로컬 리랭커를 골랐는가
rerank_selected() { grep -Eq '"rerank": *"local:' data/model-settings.json 2>/dev/null; }

# 리랭커는 VLM 과 같은 GPU(마지막 GPU)를 쓴다. LLM·임베딩이 있는 GPU 0 보다 여유가 크다.
rerank_gpu_uuid() { nvidia-smi --query-gpu=uuid --format=csv,noheader -i "$(( $(gpu_count) - 1 ))"; }

healthy() { "$PY" - "$(health_url "$1")" <<'EOF' 2>/dev/null
import sys, urllib.request
sys.exit(0 if urllib.request.urlopen(sys.argv[1], timeout=3).status == 200 else 1)
EOF
}

gpu_count() {
  if command -v nvidia-smi >/dev/null; then nvidia-smi -L 2>/dev/null | grep -c '^GPU' || true; else echo 0; fi
}

token_set() { [[ -n ${APP_API_TOKEN:-} ]] || grep -Eq '^(export +)?APP_API_TOKEN=.+' .env 2>/dev/null; }
# 계정이 하나라도 있으면 웹은 로그인을 요구한다(accounts.py).
accounts_exist() { "$PY" -c 'import accounts, sys; sys.exit(0 if accounts.store.has_users() else 1)' 2>/dev/null; }
auth_set() { token_set || accounts_exist; }

# systemd 사용자 서비스로 설치·활성화됐는가(./scripts/systemd.sh install)
unit() { echo "mnd-rag-$1.service"; }
managed() { command -v systemctl >/dev/null && systemctl --user is-enabled --quiet "$(unit "$1")" 2>/dev/null; }

# 인증 없이 밖에서 닿는 주소로 여는 것을 막는다.
check_exposure() {
  if [[ $HOST != 127.0.0.1 && $HOST != localhost && $HOST != ::1 ]] && ! auth_set; then
    die "$HOST 로 열려면 관리자 계정(python accounts.py add <이름> --admin)을 만들거나 .env 에 APP_API_TOKEN 을 설정해야 한다. 인증 없이 외부에 노출하지 않는다."
  fi
  # Tailscale Funnel 은 공개 인터넷에 노출한다. 그 대상 포트를 인증 없이 쓰지 않는다.
  if command -v tailscale >/dev/null && ! auth_set \
     && tailscale serve status 2>/dev/null | grep -A5 '(Funnel on)' | grep -q "127\.0\.0\.1:$PORT\b"; then
    die "포트 $PORT 는 Tailscale Funnel 로 공개 인터넷에 열려 있다. 관리자 계정이나 APP_API_TOKEN 을 설정하거나 다른 포트를 쓴다."
  fi
}

rotate_log() {
  local log=${LOGFILE[$1]}
  if [[ -f $log ]] && (( $(stat -c %s "$log") > LOG_ROTATE_BYTES )); then mv -f "$log" "$log.1"; fi
}

# systemd 가 띄운 서버: 서비스가 살아 있고 응답할 때까지 기다린다.
wait_managed() {
  local name=$1 tries=${WAIT_TRIES[$1]}
  for ((i = 0; i < tries; i++)); do
    systemctl --user is-failed --quiet "$(unit "$name")" && return 1
    systemctl --user is-active --quiet "$(unit "$name")" && healthy "$name" && return 0
    sleep 0.5
  done
  return 1
}

# 전경 실행. 로그와 pid 파일은 start 와 같은 곳을 쓴다. exec 하므로 pid 는 그대로 서버의 pid 가 된다.
run_one() {
  local name=$1
  [[ -n ${PIDFILE[$name]:-} ]] || die "run 대상: web | text | vision | rerank"
  [[ $name == web ]] && check_exposure
  rotate_log "$name"
  echo "--- $(date '+%F %T') ${LABEL[$name]} 시작 ---" >>"${LOGFILE[$name]}"
  echo $$ >"${PIDFILE[$name]}"
  exec >>"${LOGFILE[$name]}" 2>&1 </dev/null
  case $name in
    web) exec "$PY" -m uvicorn app:app --host "$HOST" --port "$PORT" ;;
    rerank)
      [[ -x $MODELS_PY ]] || die "로컬 리랭커에는 .venv-models 가 필요하다."
      CUDA_VISIBLE_DEVICES="$(rerank_gpu_uuid)"
      export CUDA_VISIBLE_DEVICES
      exec "$MODELS_PY" local_rerank_server.py --device cuda:0 --port "$RERANK_PORT" ;;
    *) exec "$PY" serve_models.py --role "$name" ;;
  esac
}

wait_healthy() {
  local name=$1 tries=${WAIT_TRIES[$1]} pid
  pid=$(cat "${PIDFILE[$name]}")
  for ((i = 0; i < tries; i++)); do
    # 살아 있는지만 본다. 시작 직후에는 명령줄이 아직 바뀌지 않아 running_pid 의 종류 확인이 틀릴 수 있다.
    kill -0 "$pid" 2>/dev/null || return 1
    healthy "$name" && return 0
    sleep 0.5
  done
  return 1
}

start_one() {
  local name=$1 pid port
  if pid=$(running_pid "$name"); then
    echo "${LABEL[$name]}: 이미 실행 중 (pid $pid)"
    return 0
  fi
  if [[ $name == web ]]; then port=$PORT; else port=${MODEL_PORT[$name]}; fi
  port_open "$port" && die "${LABEL[$name]}: 포트 $port 를 다른 프로세스가 쓰고 있다. (ss -ltnp | grep :$port 로 확인)"
  [[ $name == web ]] && check_exposure
  if [[ $name == rerank ]]; then
    [[ -x $MODELS_PY ]] || die "로컬 리랭커에는 .venv-models 가 필요하다. docs/on-premise.md 의 설치 절차를 따른다."
    (( $(gpu_count) >= 1 )) || die "로컬 리랭커에는 GPU 가 필요하다. 웹 UI 에서 API 리랭커를 고른다."
    echo "${LABEL[$name]}: 시작 중… 첫 실행은 모델 다운로드로 몇 분 걸릴 수 있다."
  fi
  if managed "$name"; then
    systemctl --user start "$(unit "$name")"
    if wait_managed "$name"; then
      echo "${LABEL[$name]}: 시작됨 (systemd $(unit "$name"), pid $(cat "${PIDFILE[$name]}"), $(service_url "$name"))"
      return 0
    fi
    echo "${LABEL[$name]}: 시작 실패. systemctl --user status $(unit "$name") 와 로그 마지막 부분:" >&2
    tail -n 15 "${LOGFILE[$name]}" >&2
    return 1
  fi
  # setsid: 이 스크립트나 터미널이 끝나도 서버는 계속 돈다. run 이 exec 하므로 pid 는 서버의 pid 다.
  setsid nohup "$SELF" run "$name" >/dev/null 2>&1 </dev/null &
  echo $! >"${PIDFILE[$name]}"
  if wait_healthy "$name"; then
    echo "${LABEL[$name]}: 시작됨 (pid $(cat "${PIDFILE[$name]}"), $(service_url "$name"))"
  else
    echo "${LABEL[$name]}: 시작 실패. 로그 마지막 부분:" >&2
    tail -n 15 "${LOGFILE[$name]}" >&2
    return 1
  fi
}

stop_one() {
  local name=$1 pid
  if managed "$name"; then
    # systemd 가 관리하는 서버를 직접 죽이면 Restart 정책에 따라 다시 뜰 수 있다. systemctl 로 내린다.
    systemctl --user stop "$(unit "$name")"
    rm -f "${PIDFILE[$name]}"
    echo "${LABEL[$name]}: 중지됨 (systemd $(unit "$name"))"
    return 0
  fi
  if ! pid=$(running_pid "$name"); then
    echo "${LABEL[$name]}: 실행 중이 아님"
    rm -f "${PIDFILE[$name]}"
    return 0
  fi
  kill "$pid"
  for ((i = 0; i < 40; i++)); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
  if kill -0 "$pid" 2>/dev/null; then
    echo "${LABEL[$name]}: 20초 안에 끝나지 않아 강제 종료한다 (pid $pid)" >&2
    kill -9 "$pid"
  fi
  rm -f "${PIDFILE[$name]}"
  echo "${LABEL[$name]}: 중지됨 (pid $pid)"
}

# 대상 이름을 서비스 목록으로 푼다. GPU 수에 따라 모델 서버를 정한다.
services() {
  local gpus models=()
  gpus=$(gpu_count)
  (( gpus >= 1 )) && models+=(text)
  (( gpus >= 2 )) && models+=(vision)   # GPU 가 한 장이면 text 서버가 VLM 도 함께 맡는다
  (( gpus >= 1 )) && rerank_selected && models+=(rerank)
  case "${1:-all}" in
    web) echo web ;;
    text | vision | rerank) echo "$1" ;;
    models) echo "${models[*]:-}" ;;
    all) echo "${models[*]:-} web" ;;
    *) die "알 수 없는 대상: $1 (web | models | text | vision | rerank | all)" ;;
  esac
}

status() {
  local name pid state
  for name in text vision rerank web; do
    if pid=$(running_pid "$name"); then
      if healthy "$name"; then state="실행 중"; else state="프로세스는 있으나 응답 없음"; fi
      printf '%-34s %s (pid %s, %s)%s\n' "${LABEL[$name]}" "$state" "$pid" "$(service_url "$name")" "$(managed "$name" && echo ' · systemd')"
    else
      printf '%-34s 꺼짐%s\n' "${LABEL[$name]}" "$(managed "$name" && echo ' · systemd')"
    fi
  done
  if accounts_exist; then echo "인증: 계정 로그인 (accounts.py)$(token_set && echo ' · 스크립트용 APP_API_TOKEN 설정됨')"
  elif token_set; then echo "인증: APP_API_TOKEN"
  else echo "인증: 없음 (이 기기에서만 열린다)"; fi
}

command=${1:-status} target=${2:-all}
case "$command" in
  start)
    list=$(services "$target")
    [[ $target == all || $target == models ]] && (( $(gpu_count) == 0 )) && echo "GPU 가 없어 모델 서버는 띄우지 않는다. 웹 UI 의 API 모드를 쓴다."
    for name in $list; do start_one "$name"; done
    ;;
  stop)
    # 웹 서버를 먼저 내려 진행 중인 요청이 모델 서버를 잃지 않게 한다.
    list=$(services "$target")
    # 설정에서 리랭커를 껐더라도 떠 있는 리랭커 서버는 함께 내린다.
    if [[ $target == all || $target == models ]] && [[ " $list " != *" rerank "* ]] && running_pid rerank >/dev/null; then
      list="rerank $list"
    fi
    for name in $(echo "$list" | tr ' ' '\n' | tac); do stop_one "$name"; done
    ;;
  restart)
    "$SELF" stop "$target"
    "$SELF" start "$target"
    ;;
  status) status ;;
  run) run_one "$target" ;;
  services) services "$target" ;;   # systemd.sh 가 설치할 대상을 묻는다
  logs)
    name=${2:-web}
    [[ -n ${LOGFILE[$name]:-} ]] || die "logs 대상: web | text | vision | rerank"
    exec tail -n 50 -F "${LOGFILE[$name]}"
    ;;
  *) sed -n '3,19p' "$SELF" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

#!/usr/bin/env bash
#
# 웹·모델 서버와 백업을 systemd 사용자 서비스로 설치한다(root 권한 없이). 외부 서비스는 쓰지 않는다.
#
#   ./scripts/systemd.sh install     # 서비스·타이머를 만들고 켠다(시작은 ./scripts/server.sh start)
#   ./scripts/systemd.sh uninstall   # 끄고 지운다(서버는 멈춘다). 이후 server.sh 는 예전처럼 직접 띄운다
#   ./scripts/systemd.sh status      # 서비스·타이머 상태
#
# - 서버가 죽으면 5초 뒤 다시 띄운다(Restart=on-failure). 재부팅하면 저절로 뜬다.
#   재부팅 뒤에도 뜨려면 linger 가 켜져 있어야 한다: loginctl enable-linger $USER
# - 리랭커 서비스는 장비·모델 탭에서 로컬 리랭커를 골랐을 때만 켠다. 고른 것을 바꿨으면 install 을 다시 실행한다.
# - 백업: 매일 03:00 작은 상태(계정·대화 기록·설정), 매주 일요일 03:30 원본 문서·데이터셋·벡터DB(scripts/backup.py).
# - 운영 감시: 5분마다 점검해 경보를 남긴다(monitoring.py). 관리자 화면의 '운영 상태' 탭에 보인다.
#
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# 서비스·타이머의 임시 파일도 /home 에 둔다(루트 파티션을 쓰지 않는다).
TMP="${MND_TMPDIR:-$ROOT/data/tmp}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVER="$ROOT/scripts/server.sh"
PY="$ROOT/.venv/bin/python"
declare -A LABEL=([web]="웹 서버" [text]="모델 서버(text: LLM·임베딩)" [vision]="모델 서버(vision: VLM·OCR)" [rerank]="모델 서버(rerank: 리랭커)")

die() { echo "오류: $*" >&2; exit 1; }

server_unit() {   # $1 이름, $2 의존(웹만)
  local name=$1 after=${2:-}
  cat <<EOF
[Unit]
Description=MND RAG ${LABEL[$name]}
${after:+Wants=$after
After=$after}

[Service]
Type=simple
WorkingDirectory=$ROOT
Environment=TMPDIR=$TMP
ExecStart=$SERVER run $name
Restart=on-failure
RestartSec=5
# 모델을 GPU 에서 내리는 데 시간이 걸린다
TimeoutStopSec=60
KillMode=mixed

[Install]
WantedBy=default.target
EOF
}

backup_units() {   # $1 종류(state|archive), $2 OnCalendar
  cat >"$UNIT_DIR/mnd-rag-backup-$1.service" <<EOF
[Unit]
Description=MND RAG 백업 ($1)

[Service]
Type=oneshot
WorkingDirectory=$ROOT
Environment=TMPDIR=$TMP
ExecStart=$PY $ROOT/scripts/backup.py $1
Nice=10
IOSchedulingClass=idle
EOF
  cat >"$UNIT_DIR/mnd-rag-backup-$1.timer" <<EOF
[Unit]
Description=MND RAG 백업 ($1) 일정

[Timer]
OnCalendar=$2
# 그 시각에 꺼져 있었으면 켜진 뒤 바로 한다
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
EOF
}

monitor_units() {
  cat >"$UNIT_DIR/mnd-rag-monitor.service" <<EOF
[Unit]
Description=MND RAG 운영 점검

[Service]
Type=oneshot
WorkingDirectory=$ROOT
Environment=TMPDIR=$TMP
ExecStart=$PY $ROOT/monitoring.py check
Nice=10
TimeoutStartSec=120
EOF
  cat >"$UNIT_DIR/mnd-rag-monitor.timer" <<EOF
[Unit]
Description=MND RAG 운영 점검 일정 (5분마다)

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF
}

install() {
  command -v systemctl >/dev/null || die "systemctl 이 없다."
  systemctl --user show-environment >/dev/null 2>&1 || die "systemd 사용자 세션에 닿지 않는다. 로그인 셸에서 실행한다."
  mkdir -p "$UNIT_DIR" "$TMP"
  local models names name
  read -r -a names <<<"$("$SERVER" services all)"
  models=$(printf 'mnd-rag-%s.service ' "${names[@]}" | sed 's/mnd-rag-web.service //')
  for name in text vision rerank; do server_unit "$name" >"$UNIT_DIR/mnd-rag-$name.service"; done
  server_unit web "${models% }" >"$UNIT_DIR/mnd-rag-web.service"
  backup_units state "*-*-* 03:00:00"
  backup_units archive "Sun *-*-* 03:30:00"
  monitor_units
  systemctl --user daemon-reload
  for name in text vision rerank web; do
    if [[ " ${names[*]} " == *" $name "* ]]; then
      systemctl --user enable --quiet "mnd-rag-$name.service"
      echo "켬: mnd-rag-$name.service"
    else
      systemctl --user disable --quiet "mnd-rag-$name.service" 2>/dev/null || true
      echo "끔: mnd-rag-$name.service (이 장비·설정에서는 쓰지 않는다)"
    fi
  done
  systemctl --user enable --quiet --now mnd-rag-backup-state.timer mnd-rag-backup-archive.timer
  echo "켬: 백업 타이머 (매일 03:00 상태, 매주 일 03:30 원본·데이터셋·벡터DB)"
  systemctl --user enable --quiet --now mnd-rag-monitor.timer
  echo "켬: 운영 점검 타이머 (5분마다)"
  [[ $(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null) == yes ]] \
    || echo "주의: linger 가 꺼져 있어 재부팅 뒤에는 로그인해야 뜬다. 관리자에게 'loginctl enable-linger $(id -un)' 를 요청한다."
  echo
  echo "이미 직접 띄운 서버가 있으면 ./scripts/server.sh stop 으로 내린 뒤 ./scripts/server.sh start 로 다시 띄운다."
}

uninstall() {
  local name
  for name in web rerank vision text; do
    systemctl --user disable --now --quiet "mnd-rag-$name.service" 2>/dev/null || true
  done
  systemctl --user disable --now --quiet mnd-rag-backup-state.timer mnd-rag-backup-archive.timer mnd-rag-monitor.timer 2>/dev/null || true
  rm -f "$UNIT_DIR"/mnd-rag-*.service "$UNIT_DIR"/mnd-rag-*.timer
  systemctl --user daemon-reload
  echo "systemd 서비스를 지웠다. 서버는 ./scripts/server.sh start 로 직접 띄운다. 백업 파일은 그대로 있다."
}

status() {
  systemctl --user list-units --all --no-pager 'mnd-rag-*' || true
  echo
  systemctl --user list-timers --all --no-pager 'mnd-rag-*' || true
}

case "${1:-status}" in
  install) install ;;
  uninstall) uninstall ;;
  status) status ;;
  *) sed -n '3,13p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

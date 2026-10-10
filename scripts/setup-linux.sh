#!/usr/bin/env bash
#
# Rocky Linux 8/9 와 Ubuntu 24.04/26.04 (및 Debian)에서 개발·실행 환경을 만든다.
#
#   ./scripts/setup-linux.sh                 # OS 패키지 + venv + Playwright Chromium
#   ./scripts/setup-linux.sh --no-os         # OS 패키지 건너뛰기 (sudo 불가 환경)
#   ./scripts/setup-linux.sh --no-browser    # 수집을 안 할 때 (Chromium 약 400MB 생략)
#   ./scripts/setup-linux.sh --libreoffice   # HWP/Office → PDF 변환까지 (약 1GB)
#   ./scripts/setup-linux.sh --no-dev        # 운영용. pytest/reportlab 제외
#
# 끝나면: source .venv/bin/activate && python app.py
#
set -euo pipefail

cd "$(dirname "$0")/.."
PROJECT_DIR="$PWD"
VENV="$PROJECT_DIR/.venv"

WITH_OS=1 WITH_BROWSER=1 WITH_LIBREOFFICE=0 WITH_DEV=1
for arg in "$@"; do
  case "$arg" in
    --no-os)        WITH_OS=0 ;;
    --no-browser)   WITH_BROWSER=0 ;;
    --libreoffice)  WITH_LIBREOFFICE=1 ;;
    --no-dev)       WITH_DEV=0 ;;
    # 파일 맨 위 주석 블록(shebang 제외)을 그대로 사용법으로 쓴다.
    -h|--help)      awk 'NR>1 && /^#/ {sub(/^# ?/,""); print; next} NR>1 {exit}' "$0"; exit 0 ;;
    *)              echo "알 수 없는 옵션: $arg (--help 참고)" >&2; exit 2 ;;
  esac
done

say()  { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[1;31mXX %s\033[0m\n' "$*" >&2; exit 1; }

# sudo 가 필요 없으면(root) 그대로, 있으면 sudo, 없으면 실패시킨다.
if [[ $EUID -eq 0 ]]; then SUDO=""
elif command -v sudo >/dev/null; then SUDO="sudo"
else SUDO=""; [[ $WITH_OS -eq 1 ]] && die "root도 sudo도 없다. --no-os 로 다시 실행한다."
fi

# ---------------------------------------------------------------------------
# 1. 배포판 판별
# ---------------------------------------------------------------------------
. /etc/os-release
FAMILY="" ; VER_MAJOR="${VERSION_ID%%.*}"
case "$ID $ID_LIKE" in
  *rhel*|*fedora*|*centos*|*rocky*) FAMILY=rhel ;;
  *debian*|*ubuntu*)                FAMILY=debian ;;
esac
[[ -n $FAMILY ]] || die "지원하지 않는 배포판: $PRETTY_NAME (rhel/debian 계열만)"
say "$PRETTY_NAME ($FAMILY 계열, major=$VER_MAJOR)"

# ---------------------------------------------------------------------------
# 2. Python 고르기 — 코드가 3.10+ 문법(X | None, dict |, removeprefix)을 쓴다.
#    Rocky 8의 기본 python3 는 3.6 이므로 반드시 3.11/3.12 를 따로 쓴다.
# ---------------------------------------------------------------------------
pick_python() {
  local c
  for c in python3.14 python3.13 python3.12 python3.11 python3; do
    command -v "$c" >/dev/null || continue
    "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null && { echo "$c"; return; }
  done
}

# ---------------------------------------------------------------------------
# 3. OS 패키지
# ---------------------------------------------------------------------------
# Chromium 이 실제로 링크하는 라이브러리를 ldd 로 뽑아 역산한 목록이다.
# Playwright 의 `install --with-deps` 는 rhel 계열을 지원하지 않으므로 직접 깐다.
RHEL_CHROMIUM_PKGS=(
  alsa-lib atk at-spi2-atk at-spi2-core cairo cups-libs dbus-libs expat
  fontconfig freetype fribidi glib2 gtk3 libdrm libX11 libXau libxcb
  libXcomposite libXdamage libXext libXfixes libxkbcommon libXrandr libXrender
  mesa-libgbm nspr nss nss-util pango pixman libxslt
  liberation-fonts google-noto-sans-cjk-ttc-fonts google-noto-serif-cjk-ttc-fonts
)
# Ubuntu 24.04+ 는 time_t 64bit 전환으로 일부 패키지 이름에 t64 가 붙는다.
DEBIAN_CHROMIUM_PKGS=(
  libasound2t64 libatk1.0-0t64 libatk-bridge2.0-0t64 libatspi2.0-0t64
  libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64
  libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1
  libxext6 libxfixes3 libxkbcommon0 libxrandr2 libexpat1 libxslt1.1
  fonts-liberation fonts-noto-cjk
)

install_os_rhel() {
  local pkgs=(gcc gcc-c++ make git unzip)
  # Rocky 8: python3.12 는 appstream 에 있다. Rocky 9: 동일.
  if ! command -v python3.12 >/dev/null && ! command -v python3.13 >/dev/null; then
    pkgs+=(python3.12 python3.12-devel python3.12-pip)
  fi
  [[ $WITH_BROWSER -eq 1 ]] && pkgs+=("${RHEL_CHROMIUM_PKGS[@]}")
  if [[ $WITH_LIBREOFFICE -eq 1 ]]; then
    pkgs+=(libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress libreoffice-filters)
  fi
  # EPEL 없이도 되는 목록이지만, 일부 폰트는 appstream 에만 있어 활성화해 둔다.
  $SUDO dnf -y install dnf-plugins-core >/dev/null 2>&1 || true
  $SUDO dnf config-manager --set-enabled appstream >/dev/null 2>&1 \
    || $SUDO dnf config-manager --set-enabled AppStream >/dev/null 2>&1 || true
  # 저장소에 없는 패키지 하나 때문에 전체가 멈추지 않게 --skip-broken 을 쓴다.
  $SUDO dnf -y --setopt=install_weak_deps=False --skip-broken install "${pkgs[@]}"
}

install_os_debian() {
  local pkgs=(build-essential git unzip ca-certificates)
  pkgs+=(python3 python3-venv python3-dev)
  [[ $WITH_BROWSER -eq 1 ]] && pkgs+=("${DEBIAN_CHROMIUM_PKGS[@]}")
  if [[ $WITH_LIBREOFFICE -eq 1 ]]; then
    pkgs+=(libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress)
  fi
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get update
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${pkgs[@]}"
}

if [[ $WITH_OS -eq 1 ]]; then
  say "OS 패키지 설치"
  if [[ $FAMILY == rhel ]]; then install_os_rhel; else install_os_debian; fi
else
  warn "OS 패키지를 건너뛴다 (--no-os). Chromium 실행에 필요한 라이브러리가 없으면 수집이 실패한다."
fi

PY="$(pick_python)"
[[ -n $PY ]] || die "Python 3.11 이상을 찾을 수 없다. rhel: 'dnf install python3.12' / debian: 'apt install python3'"
say "Python: $PY ($("$PY" -V 2>&1))"

# ---------------------------------------------------------------------------
# 4. venv
# ---------------------------------------------------------------------------
if [[ -x "$VENV/bin/python" ]] && ! "$VENV/bin/python" -V >/dev/null 2>&1; then
  warn "기존 .venv 가 깨져 있다. 다시 만든다."
  rm -rf "$VENV"
fi
[[ -d $VENV ]] || { say "venv 생성: $VENV"; "$PY" -m venv "$VENV"; }

say "의존성 설치"
"$VENV/bin/python" -m pip install -q --upgrade pip wheel
if [[ $WITH_DEV -eq 1 ]]; then
  "$VENV/bin/python" -m pip install -r requirements-dev.txt
else
  "$VENV/bin/python" -m pip install -r requirements.txt
fi

# ---------------------------------------------------------------------------
# 5. Playwright Chromium (수집 전용)
# ---------------------------------------------------------------------------
if [[ $WITH_BROWSER -eq 1 ]]; then
  say "Playwright Chromium 설치"
  # rhel 계열에서는 'your OS is not officially supported' 경고와 함께
  # ubuntu24.04 대체 빌드를 내려받는다. 위 RHEL_CHROMIUM_PKGS 가 깔려 있으면 정상 동작한다.
  "$VENV/bin/python" -m playwright install chromium
  if "$VENV/bin/python" - <<'EOF' 2>/dev/null
import asyncio
from playwright.async_api import async_playwright
async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(); await b.close()
asyncio.run(main())
EOF
  then echo "  Chromium 실행 확인"
  else warn "Chromium 실행에 실패했다. 공유 라이브러리가 빠졌을 수 있다:
       ldd \$(ls ~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome | head -1) | grep 'not found'"
  fi
fi

# ---------------------------------------------------------------------------
# 6. .env 와 선택 도구 확인
# ---------------------------------------------------------------------------
if [[ ! -f .env ]]; then
  cp .env.example .env
  warn ".env 를 만들었다. LLM_API_KEY 를 채워야 데이터셋/색인/질의응답이 동작한다."
fi

say "선택 도구"
if command -v soffice >/dev/null || command -v libreoffice >/dev/null; then
  echo "  LibreOffice: 있음 (HWP/Office → PDF 변환 가능)"
else
  echo "  LibreOffice: 없음 → --libreoffice 로 다시 실행하면 설치한다. 없어도 원본 다운로드는 된다."
fi
command -v hwp5txt >/dev/null \
  && echo "  hwp5txt: 있음" \
  || echo "  hwp5txt: 없음 → 구형 .hwp 직접 추출 불가. 필요하면 '$VENV/bin/pip install pyhwp' (3.12+ 호환 미보장)"

# ---------------------------------------------------------------------------
# 7. 검증
# ---------------------------------------------------------------------------
say "검증"
"$VENV/bin/python" -c "
import app, crawler, dataset_builder, figure_enricher, llm, models
import ocr_scanned, rag, rag_answer, rag_eval, rag_index, storage
from rag_index import tokenize
assert tokenize('국방백서 병력 규모'), 'Kiwi 형태소 분석기 동작 실패'
print('  모듈 import + Kiwi 정상')
"
[[ $WITH_DEV -eq 1 ]] && "$VENV/bin/python" -m pytest tests/test_core.py -q

say "완료"
cat <<EOF
  source .venv/bin/activate
  python app.py            # http://127.0.0.1:8000

파이프라인 순서는 docs/handoff-gpu.md 를 본다.
EOF

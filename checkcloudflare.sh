#!/usr/bin/env bash
# precheck.sh — Cloudflare Tunnel 사전점검
DOMAIN="noblesse.pe.kr"
SUB="milaxrag"
PORT="8000"
FQDN="${SUB}.${DOMAIN}"

echo "[1] cloudflared 설치"
cloudflared --version && echo "OK" || echo "FAIL: cloudflared 미설치"

echo "[2] 기존 터널 서비스 존재 여부"
if systemctl list-unit-files | grep -q '^cloudflared'; then
  echo "주의: 이미 cloudflared 서비스가 있다 → A안 3단계(라우트 추가)만 수행"
  systemctl is-active cloudflared
else
  echo "OK: 신규 설치 대상"
fi

echo "[3] 로컬 서비스 응답"
curl -s -o /dev/null -w "HTTP %{http_code}\n" "http://localhost:${PORT}" \
  || echo "FAIL: 서비스 미기동 또는 포트 불일치"

echo "[4] 네임서버가 Cloudflare인지"
dig +short NS "${DOMAIN}" | grep -qi 'cloudflare' && echo "OK" \
  || echo "FAIL: 네임서버가 Cloudflare가 아니다"

echo "[5] 서브도메인 기존 레코드 충돌"
if [ -z "$(dig +short "${FQDN}")" ]; then
  echo "OK: ${FQDN} 레코드 없음"
else
  echo "FAIL: ${FQDN}에 기존 레코드가 있다 → DNS에서 삭제 후 진행"
fi

echo "[6] 터널 아웃바운드 7844"
timeout 5 bash -c "</dev/tcp/region1.v2.argotunnel.com/7844" \
  && echo "OK" || echo "FAIL: 방화벽이 7844를 막는다"

echo "[7] 시간 동기화"
timedatectl show -p NTPSynchronized --value | grep -q yes && echo "OK" \
  || echo "주의: NTP 미동기화 시 TLS 오류 가능"

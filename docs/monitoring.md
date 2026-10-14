# 운영 감시

5분마다 이 서버 안에서 점검하고, 문제가 있으면 관리자 화면에 알린다. 외부(메신저, 메일, 클라우드 대시보드)로는 보내지 않는다.

## 보는 곳

- **경보 띠**: 관리자가 화면을 열면 맨 위에 가장 심한 경보가 뜬다(1분마다 다시 본다). 일반 유저에게는 보이지 않는다.
- **운영 상태** 탭에 다음이 나온다.
  - 현재 경보
  - 지표: 24시간 질문 수, 실패, 자료 없음, 근거 없는 답 보류, 아쉬운 답, 응답 p95, 디스크, GPU, 백업
  - 서비스 상태와 재시작 횟수
  - 최근 7일 날짜별 추세(한국 시간)
  - 경보가 생기고 풀린 기록
  - **지금 점검** 단추로 타이머를 기다리지 않고 점검할 수 있다.
- 상태는 색만으로 알리지 않는다: `■ 위험`, `▲ 주의`, `● 정상`처럼 기호와 글자가 함께 나온다.

## 경보

| 경보 | 수준 | 조건 |
|---|---|---|
| 디스크 | 주의 / 위험 | 루트(/) 또는 데이터 폴더 사용률 85% / 95% 이상 |
| 서비스 | 위험 | systemd로 켠 서비스가 꺼졌거나 응답하지 않음(웹 `/health`, 모델 서버, 리랭커) |
| 재시작 | 주의 | 지난 점검 뒤 서비스가 죽었다가 다시 떴음(`NRestarts` 증가) |
| 백업 | 위험 / 주의 | 백업 실패 / 상태 백업이 26시간, 원본 백업이 8일 넘게 없음 / 백업 기록 없음 |
| GPU | 주의 | 온도 85℃ 이상 |
| 실패 | 위험 / 주의 | 최근 1시간 질문 5건 이상 중 20% 이상 실패 / 최근 24시간 10건 이상 중 10% 이상 실패 |
| 응답 시간 | 주의 | 최근 24시간 10건 이상에서 p95가 90초 이상 |
| 근거 없는 답 보류 | 주의 | 최근 24시간 10건 이상 중 20% 이상을 근거 번호 없는 답이라 보류함([responsible-ai.md](responsible-ai.md)) |
| 점검 멈춤 | 위험 | 마지막 점검이 15분보다 오래됨(타이머가 돌지 않음) |

- 비율 경보는 질문이 적으면 내지 않는다. 한두 건에 흔들리지 않게 하기 위해서다.
- 문턱은 환경변수로 바꾼다: `MONITOR_DISK_WARN`, `MONITOR_DISK_CRIT`, `MONITOR_GPU_TEMP_WARN`, `MONITOR_ERROR_RATE_CRIT`, `MONITOR_ERROR_RATE_WARN`, `MONITOR_P95_WARN`, `MONITOR_WITHHELD_WARN`.
- 경보는 같은 수준으로 이어지는 동안 처음 생긴 시각(`since`)을 지킨다.
- 생길 때와 풀릴 때만 기록에 한 줄씩 남는다.

## 점검과 기록

```bash
.venv/bin/python monitoring.py check            # 한 번 점검(타이머가 5분마다 부른다)
.venv/bin/python monitoring.py status           # 지금 경보
systemctl --user list-timers mnd-rag-monitor.timer
```

| 파일 (`data/monitoring/`) | 내용 |
|---|---|
| `status.json` | 마지막 점검 시각, 현재 경보, 그때의 지표 |
| `metrics.jsonl` | 점검마다 지표 한 줄(30일 보관) |
| `alerts.jsonl` | 경보가 생기고(opened) 풀린(resolved) 기록 |

- 점검 타이머는 `./scripts/systemd.sh install`이 켠다(`mnd-rag-monitor.timer`). 부팅 2분 뒤 시작해 5분마다 돈다.
- 질문 지표는 대화 기록(`data/chat-history.db`)에서 계산한다. 대화 기록을 껐으면(`CHAT_HISTORY=off`) 0으로 나온다.

## API (관리자)

| 요청 | 내용 |
|---|---|
| `GET /api/monitoring` | 마지막 점검 결과와 현재 경보(점검이 멈췄으면 그 경보를 앞에 붙인다) |
| `POST /api/monitoring/check` | 지금 점검 |
| `GET /api/monitoring/daily?days=7` | 날짜별 지표 |
| `GET /api/monitoring/alerts?limit=100` | 경보 기록, 최신순 |

## 처음 켰을 때 (2026-10-14)

첫 점검의 경보는 하나였다: **루트(/) 디스크 사용률 85.8%(주의, 남은 공간 9.9GB)**. 서비스 4개, 백업, GPU는 정상이었다.

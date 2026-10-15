# 운영: 자동 재시작, 백업, 복원

이 서버 안에서만 운영한다. 외부 서비스(클라우드 백업, 메신저 경보, 외부 대시보드)는 쓰지 않는다.

## 현재 구성 (2026-10-14)

| 항목 | 상태 |
|---|---|
| 웹·모델 서버 | systemd 사용자 서비스: `mnd-rag-web`, `mnd-rag-text`, `mnd-rag-vision`, `mnd-rag-rerank`. 죽으면 5초 뒤 다시 뜨고, 재부팅하면 저절로 뜬다 |
| linger | 켜짐(`loginctl show-user lukus -p Linger`). 꺼져 있으면 재부팅 뒤 로그인해야 서비스가 뜬다 |
| Cloudflare 터널 | 시스템 서비스 `cloudflared`(root 관리). `127.0.0.1:8000`으로 보낸다 |
| 백업 | `~/backups/mnd-rag`. 매일 03:00 상태, 매주 일요일 03:30 원본·데이터셋·벡터DB |
| 운영 감시 | `mnd-rag-monitor.timer`가 5분마다 점검한다. 경보는 관리자 화면의 띠와 '운영 상태' 탭([monitoring.md](monitoring.md)) |
| 디스크 | `/` 사용률 86%(남은 공간 10GB), `/home` 53%. 데이터와 백업은 모두 `/home`(같은 디스크) |

## 루트(/) 파티션

루트 파티션(70GB)은 사용률 86%(남은 공간 약 10GB)다. **이 시스템 때문에 늘고 있는 것은 아니다.**
2026-10-14에 운영 점검이 3시간 동안 34번 잰 남은 공간은 처음부터 끝까지 9.9GB로 같았다.

루트를 채운 것은 대부분 시스템 영역이다.

| 위치 | 크기 | 내용 | 줄이는 방법(root 권한 필요) |
|---|---|---|---|
| `/usr` | 32GB | `/usr/lib64` 15GB, `/usr/local` 11GB(CUDA 12.4 4.9GB, gcc 1.1GB 등) | 쓰지 않는 CUDA·컴파일러 판 정리 |
| Docker(`/var/lib/docker`) | 약 6GB | `mndrag:ubuntu-dev`·`ubuntu`·`rocky` 등 이미지 | `/etc/docker/daemon.json`의 `data-root`를 `/home` 아래로 옮기거나, 쓰지 않는 이미지 삭제 |
| 시스템 저널 | 4.0GB | systemd 로그 | `journalctl --vacuum-size=500M`, `/etc/systemd/journald.conf`의 `SystemMaxUse` |
| `/opt` | 3.0GB | NVIDIA 등 | |
| `/var/cache`, `/var/log` | 1.5GB | 패키지 캐시, 로그 | `dnf clean all` |

이 시스템의 코드·데이터·모델·Playwright 브라우저·캐시·백업은 모두 `/home`에 있다.
루트에 쓰던 것은 임시 파일뿐이었다. 2026-10-14부터는 임시 파일도 `/home`의 `data/tmp`에 둔다.
- `scripts/server.sh`, `scripts/run.sh`, `scripts/check.sh`가 `TMPDIR`을 정한다.
- systemd 서비스·타이머에는 `Environment=TMPDIR=`가 들어간다.
- 다른 곳을 쓰려면 `MND_TMPDIR`를 정한다.

Playwright의 첨부 다운로드, Ollama, 테스트의 임시 파일이 여기에 생긴다.
`data/tmp`는 git과 백업에서 빠진다.

## 서비스

```bash
./scripts/server.sh status              # 상태 (systemd 가 관리하는 것은 '· systemd')
./scripts/server.sh restart web         # 코드·.env 를 바꾼 뒤
./scripts/systemd.sh status             # 서비스·백업 타이머 상태
systemctl --user status mnd-rag-web     # 자세한 상태, 재시작 횟수(NRestarts)
```

- 서비스는 `./scripts/server.sh run <이름>`을 전경으로 실행한다. 로그와 pid 파일은 예전 그대로(`data/*.log`, `data/*.pid`)다.
- **장비·모델 탭에서 로컬 리랭커를 켜거나 껐으면** `./scripts/systemd.sh install`을 다시 실행한다. 리랭커 서비스는 골랐을 때만 켜기 때문이다.
- systemd를 쓰지 않으려면 `./scripts/systemd.sh uninstall`을 실행한다. 이후 `server.sh`는 예전처럼 직접 띄운다.
- 서버가 계속 죽었다 뜨면 `systemctl --user status mnd-rag-<이름>`과 `./scripts/server.sh logs <이름>`을 본다.

## 백업

| 종류 | 대상 | 주기·보관 | 방식 |
|---|---|---|---|
| 상태 `state` | 계정(`users.db`), 대화 기록·평가셋(`chat-history.db`), RAG·모델 설정, 벡터DB 등록부, 수집·모델 작업 기록, 매니페스트, `config/`, `.env` | 매일 03:00, 14개 | SQLite 온라인 백업(서버가 쓰는 중에도 일관된 사본) + 무결성 검사, 파일별 SHA-256 |
| 원본 `archive` | `data/runs*`(원본 수집 문서), `data/dataset-versions`, `dataset/`, `vectordb/` | 매주 일요일 03:30, 8개 | rsync. 직전 백업과 같은 파일은 하드링크라 바뀐 파일만 자리를 쓴다 |

- **원본 수집 문서는 다시 받을 수 없다.** 국방부 robots.txt가 새 수집을 막기 때문이다([crawl-foundation-20261011.md](crawl-foundation-20261011.md)).
- 다시 내려받을 수 있는 모델 캐시(`dataset/model-cache` 34GB, `dataset/ocr-models`, `data/ollama-models`, `data/model-runtime`)는 넣지 않는다.
- 첫 백업(2026-10-14): 상태 940KB, 원본 12GB, 24초.
- 백업 폴더는 권한 700이다(비밀번호 해시와 API 키가 들어 있다).
- 끝까지 성공한 백업만 정식 이름을 얻는다. 진행 중이거나 실패한 것은 `.partial`로 남고 다음 정리 때 지운다.
- 결과는 `data/backup-status.json`에 남는다(`ok`, 경로, 문제, 시각). 실패하면 systemd 서비스가 failed가 된다.

```bash
.venv/bin/python scripts/backup.py state      # 지금 바로 상태 백업
.venv/bin/python scripts/backup.py archive    # 지금 바로 원본 백업
.venv/bin/python scripts/backup.py list
.venv/bin/python scripts/backup.py verify     # 가장 최근 상태 백업 확인 (폴더를 주면 그것)
```

### 다른 디스크

**같은 디스크에 있으므로 디스크 고장에는 대비가 안 된다.** 장비에 마운트되지 않은 디스크 `sdb`(7.3TB)가 있다.

포맷·마운트는 root 권한이 필요하고, 기존 데이터가 있는지 먼저 확인해야 해서 손대지 않았다. 관리자가 마운트하면 그 경로를 백업 위치로 쓴다.
- 백업 서비스에 `Environment=BACKUP_DIR=/mnt/backup/mnd-rag`를 더한다(`systemctl --user edit mnd-rag-backup-state` 등).
- 그 뒤 첫 백업을 한 번 실행한다.

## 복원

### 상태(계정·대화 기록·설정)

```bash
# 1. 먼저 별도 폴더로 꺼내 확인한다. 지금 데이터는 그대로다.
.venv/bin/python scripts/backup.py restore ~/backups/mnd-rag/state/<시각>
#    → ~/backups/mnd-rag/restore-<시각>/ 에 풀린다

# 2. 제자리로 되돌린다. 웹 서버가 돌고 있으면 거부한다. 되돌리기 전 상태를 먼저 백업한다.
./scripts/server.sh stop web
.venv/bin/python scripts/backup.py restore ~/backups/mnd-rag/state/<시각> --in-place
./scripts/server.sh start web
```

- 백업이 온전하지 않으면(해시 불일치, DB 무결성 실패) 되돌리지 않는다.
- 제자리 복원 때 예전 DB의 `-wal`/`-shm` 파일을 지운다. 남아 있으면 되돌린 DB에 섞이기 때문이다.
- 복원 연습(2026-10-14): 첫 상태 백업을 별도 폴더로 꺼내 계정 2개, 대화 기록 6건, 스키마 5단계를 확인했다.

### 원본 문서·데이터셋·벡터DB

필요한 폴더만 rsync로 되돌린다. 벡터DB는 웹 서버를 멈춘 뒤 되돌린다(Qdrant 로컬 모드는 한 프로세스만 연다).

```bash
rsync -a ~/backups/mnd-rag/archive/<시각>/data/runs/<작업>/ data/runs/<작업>/
```

## 확인한 것 (2026-10-14)

- 웹 서버 프로세스를 `kill -9`로 죽이자 약 8초 뒤 systemd가 다시 띄웠다(`NRestarts=1`).
- 직접 띄운 서버에서 systemd로 옮기는 데 질의응답이 14초 멈췄다.
- 리랭커는 예전처럼 마지막 GPU(GPU 1)에 올라간다.

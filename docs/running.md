# 서버 실행 방법

웹 서버 하나와 로컬 모델 서버 두 개로 구성된다. `scripts/server.sh`가 셋을 백그라운드로 띄우고 관리한다.

## 빠른 시작

```bash
./scripts/setup-linux.sh        # 처음 한 번: Python 환경(.venv) 구성
./scripts/setup-ollama.sh       # 처음 한 번: 로컬 모델을 쓸 때만 (GPU 필요)

./scripts/server.sh start       # 모델 서버 + 웹 서버 시작
./scripts/server.sh status      # 상태 확인
```

브라우저에서 `http://127.0.0.1:8000`을 연다.

## 명령

| 명령 | 동작 |
|---|---|
| `./scripts/server.sh start` | 모델 서버(GPU가 있으면)와 웹 서버를 시작. 이미 떠 있는 것은 건너뜀 |
| `./scripts/server.sh start web` | 웹 서버만 |
| `./scripts/server.sh start models` | 모델 서버만. 웹 설정에서 로컬 리랭커를 골랐으면 리랭커 서버도 함께 |
| `./scripts/server.sh start rerank` | 로컬 리랭커 서버만. 첫 실행 때 모델(1.2GB)을 내려받는다 |
| `./scripts/server.sh stop [web\|models\|all]` | 중지. 대상을 생략하면 전부 |
| `./scripts/server.sh restart [web\|models\|all]` | 재시작. **코드나 `.env`를 바꾼 뒤에는 `restart web`** |
| `./scripts/server.sh status` | 서비스별 실행 여부, pid, 주소, 인증 설정 여부 |
| `./scripts/server.sh logs [web\|text\|vision\|rerank]` | 로그를 따라가며 보기(Ctrl+C로 종료) |

**systemd 서비스로 설치되어 있다**(2026-10-14, `./scripts/systemd.sh install`). 위 명령은 그대로 쓰면 되고, 안에서 `systemctl --user`에 맡긴다.
- 서버가 죽으면 5초 뒤 다시 뜨고, 장비를 재부팅하면 저절로 뜬다(linger 켜짐).
- `status`에 `· systemd`가 붙은 서비스가 systemd가 관리하는 것이다.
- 설치·백업·복원·장애 대응은 [operations.md](operations.md)를 본다.

## 무엇이 어디서 도는가

| 서비스 | 주소 | 역할 | 로그 | pid 파일 |
|---|---|---|---|---|
| 웹 서버 | `127.0.0.1:8000` | 웹 UI와 API | `data/web-server.log` | `data/web-server.pid` |
| 모델 서버 text | `127.0.0.1:11436` | LLM, 임베딩 (GPU 0) | `data/model-text.log` | `data/model-text.pid` |
| 모델 서버 vision | `127.0.0.1:11437` | VLM, OCR (GPU 1) | `data/model-vision.log` | `data/model-vision.pid` |
| 모델 서버 rerank | `127.0.0.1:8410` | 로컬 리랭커 (GPU 1, 선택) | `data/model-rerank.log` | `data/model-rerank.pid` |

- 모델 서버는 프로젝트에 설치한 Ollama(`data/model-runtime/`)다. 시스템 Ollama(`11434`)와는 별개다.
- 모델은 첫 요청 때 GPU에 올라가고 15분간 쓰지 않으면 내려간다. 첫 질문은 그만큼 더 걸린다.
- GPU가 한 장이면 text 서버만 띄우고 VLM도 그 서버가 맡는다. GPU가 없으면 모델 서버를 띄우지 않으며,
  웹 UI의 **장비·모델** 탭에서 API 모드를 쓴다(`.env`의 `LLM_API_KEY` 필요).
- 리랭커 서버는 **장비·모델** 탭에서 로컬 리랭커를 골랐을 때만 `start`가 함께 띄운다.
  API 리랭커나 "사용 안 함"을 쓰면 필요 없다. 자세한 내용은 [model-control.md](model-control.md#리랭킹).
- 어떤 모델을 쓸지는 웹 UI의 **장비·모델** 탭에서 고른다. 자세한 내용은 [model-control.md](model-control.md).
- 로그가 20MB를 넘으면 다음 시작 때 `.1` 파일로 넘긴다.

## 설정

`.env`(없으면 `.env.example`을 복사)에 적는다. 바꾼 뒤에는 `./scripts/server.sh restart web`.

| 항목 | 의미 |
|---|---|
| `LLM_API_KEY` | API 모드에서 쓰는 Furiosa 키. 로컬 모델만 쓰면 없어도 된다 |
| `APP_API_TOKEN` | 설정하면 웹 UI와 API가 토큰을 요구한다. 다른 기기에서 접속하게 둘 때 설정한다 |
| `HOST`, `PORT` | 셸 환경변수로 준다. 예: `PORT=8080 ./scripts/server.sh start web` |

나머지 항목은 `.env.example`의 주석과 [security-hardening-20261011.md](security-hardening-20261011.md#설정)를 본다.

## 다른 기기에서 접속

이 장비(2026-10-11 확인)에는 Tailscale 전달 규칙이 두 개 있다.

| 경로 | 대상 | 범위 |
|---|---|---|
| `http://100.98.199.102:8000` | `127.0.0.1:8000` | **같은 tailnet의 기기만** |
| `https://xeon500ram2x4090.tail635662.ts.net` (Funnel) | `127.0.0.1:8001` | **공개 인터넷** |

- 웹 서버는 8000번에서 돌므로 tailnet 안의 기기에서 접속된다. 서버는 이 접속을 로컬 접속과 구분하지 못한다.
  **`APP_API_TOKEN`이 없으면 tailnet의 모든 기기가 인증 없이 모델 설정·색인·OCR API를 쓸 수 있다.**
  tailnet을 혼자 쓰지 않는다면 토큰을 설정한다.
- **8001번 포트는 Funnel로 공개 인터넷에 연결돼 있다.** 지금은 8001번에 떠 있는 것이 없다.
  이 앱을 8001번으로 띄우면(예: `docker-compose.yml`의 `app-rocky` 프로필) 인터넷 전체에 공개된다.
  `scripts/server.sh`는 토큰 없이 Funnel 대상 포트로 시작하는 것을 거부하지만, Docker나 `uvicorn` 직접 실행은 막지 못한다.
- 현재 규칙은 `tailscale serve status`로 확인한다.

토큰을 설정하는 방법:

```bash
echo "APP_API_TOKEN=$(openssl rand -hex 24)" >> .env
./scripts/server.sh restart web
```

브라우저가 토큰을 한 번 물어본 뒤 7일간 기억한다.

## 개발용 실행

```bash
./scripts/server.sh stop web
./scripts/run.sh --reload       # 터미널에 붙어서 돌고, 코드를 고치면 자동 재시작
```

Docker로 띄우는 방법은 [environment-linux.md](environment-linux.md)를 본다.

### 점검(테스트)

```bash
.venv/bin/pip install -r requirements-dev.txt   # 처음 한 번
./scripts/check.sh            # 린트(ruff) + 단위·API 테스트와 커버리지
./scripts/check.sh --e2e      # 위에 더해 실제 Chromium 브라우저 테스트(tests/e2e_*.py)
```

GitHub에 푸시하면 같은 점검이 CI(`.github/workflows/ci.yml`)에서 돈다. 커버리지 하한은 `pyproject.toml`의 `fail_under`다.
지금은 단위 테스트만으로 62%이고, 수집기(`crawler.py`)는 브라우저 테스트(`e2e_mock.py`)로 검증해 수치에 잡히지 않는다. 목표는 80%다.
브라우저 테스트는 계정·대화 기록을 임시 폴더로 바꿔 돌기 때문에 실제 `data/`의 계정이 있어도 영향이 없다.

## 문제 해결

| 증상 | 원인과 조치 |
|---|---|
| `포트 8000 를 다른 프로세스가 쓰고 있다` | 이 스크립트가 띄우지 않은 서버가 있다. `ss -ltnp \| grep :8000`으로 찾아 끈다 |
| `시작 실패`와 함께 로그가 출력됨 | 출력된 로그의 오류를 본다. 전체는 `./scripts/server.sh logs web` |
| 질문하면 "벡터DB가 없습니다" | **장비·모델** 탭에서 선택한 임베딩 모델의 벡터DB를 만든다 |
| CLI 색인(`rag_index.py`, `rag_eval.py`)이 DB를 못 연다 | Qdrant 로컬 모드는 한 프로세스만 DB를 연다. `./scripts/server.sh stop web` 후 실행한다 |
| 질문하면 "리랭커(…)를 쓸 수 없습니다" | 로컬 리랭커를 골랐는데 서버가 꺼져 있다. `./scripts/server.sh start rerank`, 또는 **장비·모델**에서 리랭킹을 끈다 |
| 답변이 "GPU를 사용할 수 없습니다" | 모델 서버가 꺼져 있다. `./scripts/server.sh start models` |
| 모델이 CPU로 올라갔다는 오류 | `nvidia-smi`로 다른 프로세스가 VRAM을 쓰는지 확인한다. [model-control.md](model-control.md) 참고 |
| 수집 시작 시 "수집 정책 차단" | 대상 사이트의 robots.txt가 금지한다. [crawl-foundation-20261011.md](crawl-foundation-20261011.md) 참고 |

## 2026-10-11 실행 확인

`./scripts/server.sh restart all`로 세 서비스를 띄운 뒤 확인했다.

- `/health` 200, tailnet 주소(`100.98.199.102:8000`)에서도 200
- 장비·모델의 네 역할(chat, vision, embedding, ocr) 모두 준비됨
- 질문 "2022 국방백서에서 북한 특수작전군 병력 규모는?" → `qwen3:14b`가 "20만여 명"으로 답하고 출처 [1] 인용.
  검색 3.6초, 생성 3.2초(모델을 처음 올리는 시간 포함)
- 로컬 리랭커 서버(`start rerank`)도 띄워 리랭킹 세 선택(사용 안 함, 로컬, API)으로 같은 질문에 답하는 것을 확인했다.
  저장된 설정은 원래대로 "사용 안 함"이다.

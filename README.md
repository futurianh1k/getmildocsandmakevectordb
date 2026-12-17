# 국방부 정책자료 수집·RAG 질의응답 시스템

국방부 정책자료집(국방백서 등)을 수집해 본문·부록·표·도표·스캔본까지 검색 가능한 데이터셋과 벡터DB를 만들고,
그 근거로만 질문에 답하는 온프레미스 RAG 시스템이다. **근거가 있으면 문장마다 근거 번호를 달아 답하고,
근거가 없거나 확실하지 않으면 "제공된 자료에서 확인할 수 없습니다"라고 답한다.**

![질의응답 화면: 근거 번호가 달린 보고서형 답변](docs/images/ask-report.png)

> 위 화면은 실제 웹 UI이고 답변 내용은 모의 추론(fixture)으로 재현한 시연용이다. 재현 방법은 [실행 결과 화면](#8-실행-결과-화면)에 있다.

| 발표 자료 | 링크 |
|---|---|
| PPTX (10장) | [docs/presentation/mnd-rag-presentation.pptx](docs/presentation/mnd-rag-presentation.pptx) |
| PDF | [docs/presentation/mnd-rag-presentation.pdf](docs/presentation/mnd-rag-presentation.pdf) |

## 목차

1. [프로젝트 개요](#1-프로젝트-개요)
2. [주요 기능](#2-주요-기능)
3. [시스템 구조](#3-시스템-구조)
4. [실행 환경 설정](#4-실행-환경-설정)
5. [구동 명령어](#5-구동-명령어)
6. [개발 과정의 핵심 프롬프트](#6-개발-과정의-핵심-프롬프트)
7. [문제 해결 과정](#7-문제-해결-과정)
8. [실행 결과 화면](#8-실행-결과-화면)
9. [검증 결과와 한계](#9-검증-결과와-한계)
10. [운영 권고와 문서 안내](#10-운영-권고와-문서-안내)

---

## 1. 프로젝트 개요

### 기획 의도

| 문제 | 이 시스템의 접근 |
|---|---|
| 국방백서 등 수십 년치 PDF·HWP, 1967~2006년 백서는 글자층 없는 스캔본(4,978쪽)이다 | Playwright 수집기, HWP·Office → PDF 변환, VLM OCR |
| 병력·예산·전력 수치가 표와 도표 안에 있어 본문 검색으로는 찾기 어렵다 | PDF 레이아웃 분석으로 표·도표를 분리하고 VLM이 설명·Markdown 표로 옮긴다 |
| 같은 질문에도 연도별 판의 값이 다르다 | 최신판 우선 검색, 출처(문서·판·쪽) 표시, 추이 질문 전용 처리 |
| 일반 LLM은 근거 없이 그럴듯하게 답하고, 자료를 외부 API로 보내기 어렵다 | 2×RTX 4090 로컬 모델, 관련도 문턱·문맥 맞추기·인용 확인으로 근거 없는 답 차단 |

### 현재 상태 (2026-10-14 운영 기록 기준)

| 항목 | 값 |
|---|---|
| 수집 | 국방부 정책자료집 77건(6.0GB), 최근 5개년 23건, 업무분야별 자료(경로 단위 예외 수집) |
| 데이터 | 운영 벡터DB 청크 18,738개(글자가 깨진 쪽을 OCR로 다시 읽은 데이터셋) |
| 모델 | 답변 `qwen3:14b`, 임베딩 `qwen3-embedding:4b`(GPU 0) / VLM·OCR `qwen3-vl:8b-instruct`, 리랭커 `Qwen3-Reranker-0.6B`(GPU 1) |
| 웹 | 탭 11개. 일반 계정은 질의응답·내 기록만, 관리자는 수집·모델·VectorDB·평가·설정·회원·운영 |
| 운영 | systemd 자동 재시작, 매일·매주 백업, 5분 운영 점검과 관리자 화면 경보 |
| 점검 | 2026-12-15 재실행: 단위·API 473 passed·1 skipped(rsync 없음), 커버리지 64.57%, 브라우저 E2E 4종 통과 |

상세 이력은 [docs/README.md](docs/README.md)와 [2026-10-14 작업 내역](docs/work-log-20261014.md)에 있다.

## 2. 주요 기능

### 수집
- Playwright Chromium으로 목록 → 상세 → 다음 목록을 순회하고, 목록은 점진적으로 스크롤한 뒤 링크를 찾는다.
- PDF·HWP·HWPX·DOC(X)·XLS(X)·PPT(X)·TXT·ZIP 첨부를 원본 그대로 보존하고, 게시물 제목별 폴더에 저장한다.
- 기관 레지스트리(`config/agencies.json`)의 호스트만 수집한다. robots.txt(RFC 9309)를 해석하고, 요청 간격과 고정 User-Agent(`MndPolicyArchiveBot/1.0`)를 지킨다.
- 발간일 기준 연도 필터(웹 기본값: 최근 5개년), 이전 작업에서 받은 문서는 건너뛴다.
- HWP·HWPX는 pyhwp → Chromium 인쇄로 PDF를 만들고, 안 되면 추출한 글을 인쇄한다. 데이터셋 생성은 PDF만 받는다.

### 데이터셋
- 글자 크기·폰트로 장 > 절 > 항 제목을 찾아 목차 기반 청크(기본 700자, 최대 1,000자)를 만든다.
- '전체' 파일이 있으면 그것만 쓰고(중복 43% 제거), 합본 안의 부록은 글자 크기가 달라 구간을 따로 분석한다.
- 표는 영역만 찾고 셀 값은 PDF 글자를 행 단위로 묶는다. 조각난 표는 다시 합친다.
- 스캔 문서와 글자가 깨진 쪽(깨진 글자 5% 이상)은 VLM OCR 글로 대체한다.

### 도표·표 VLM
- 도표·복잡한 표 영역을 잘라 Qwen3-VL이 설명과 Markdown 표를 만든다. 영역의 PDF 원본 글자를 함께 넣어 수치·명칭 오독을 줄인다.
- 결과는 캐시하고, 같은 도표는 파일이 바뀌어도 이전 결과를 재사용한다.

### 색인·검색
- 임베딩 → Qdrant(로컬 모드), Kiwi 형태소 → BM25. 바뀐 청크만 다시 임베딩한다.
- 벡터 40 + BM25 40 → RRF 결합 → 리랭커 상위 20 → 최신판 우선. "2020년 국방백서"처럼 판을 지정할 때만 판 필터를 건다.
- 데이터셋 SHA256별 VectorDB 버전을 만들고 웹에서 사용 버전을 고른다. 이전 버전으로 되돌릴 수 있다.

### 답변
- 보고서형(제목·핵심 요약·소제목·표·참고 및 한계)과 간결형 두 형식. Server-Sent Events로 실시간 출력한다.
- 근거 1위가 도표면 VLM이 원본 이미지를 다시 보고 답한다.
- 생성 전: 관련도 문턱(리랭커 최고점 0.3 미만이면 모델 호출 없이 거절), 문맥 맞추기(지시문·질문·답변 상한을 먼저 확보).
- 생성 후: 근거 번호 없는 답은 보류, 원문에 없는 수치·짐작 표현·약한 인용은 "확인 필요"로 표시한다.

### 웹·운영
- 계정·역할(관리자/일반), scrypt 비밀번호 해시, 로그인 실패 제한, 접속·변경 감사 기록.
- 대화 기록, 질문자 평가와 관리자 검수 분리, 평가셋(로컬 모델이 후보를 만들고 사람이 승인).
- 장비·모델 탭(CPU·RAM·GPU 상태, 역할별 모델 선택, API/온프레미스 자동 전환), OCR 실험, 관리자 RAG 설정.
- systemd 사용자 서비스, 매일·매주 백업과 복원, 5분마다 운영 점검.

## 3. 시스템 구조

```mermaid
flowchart LR
    subgraph Build["데이터 구축 (배치)"]
        A[수집<br/>crawler.py] --> B[변환·OCR<br/>office_convert.py · ocr_scanned.py]
        B --> C[데이터셋<br/>dataset_builder.py]
        C --> D[도표·표 VLM<br/>figure_enricher.py]
        D --> C
        C --> E[색인·버전<br/>rag_index.py · version_store.py]
    end
    subgraph Ask["질의응답 (질문 1건)"]
        Q[질문] --> R[하이브리드 검색<br/>벡터+BM25 → RRF → 리랭커]
        R --> T{관련도 ≥ 0.3?}
        T -- 아니오 --> N[확인할 수 없습니다]
        T -- 예 --> F[문맥 맞추기<br/>fit_to_context]
        F --> G[답변 생성<br/>qwen3:14b · 스트리밍]
        G --> V[인용 확인·수치 검증<br/>보류 / 확인 필요]
        V --> H[대화 기록<br/>chat_history.py]
    end
    E --> R
```

| 모듈 | 역할 |
|---|---|
| `crawler.py`, `crawl_pages.py`, `crawl_attachments.py`, `crawl_policy.py`, `agency_registry.py` | 목록·상세 순회, 첨부 저장, robots·속도·호스트 정책 |
| `office_convert.py`, `ocr_scanned.py`, `text_quality.py` | HWP·Office → PDF, 스캔·깨진 쪽 OCR, 깨진 글자 판정 |
| `dataset_builder.py`, `pdf_layout.py`, `ocr_docs.py` | 문서 선별, 레이아웃 분석, 목차 기반 청킹, VLM 결과 병합 |
| `figure_enricher.py` | 도표·표 영역 자르기, VLM 프롬프트, 명칭 교정, 수치 검증 |
| `rag_index.py`, `bm25_store.py`, `version_store.py`, `build_vectordb.py` | 임베딩·색인, 하이브리드 검색, VectorDB 버전 |
| `rag_answer.py`, `rag_settings.py` | 지시문, 문맥 맞추기, 관련도 문턱, 인용 확인, 관리자 설정값 |
| `app.py`, `ask_api.py`, `auth_api.py`, `history_api.py`, `eval_api.py`, `model_api.py`, `monitoring_api.py`, `static/` | 웹 UI와 API |
| `hardware.py`, `model_control.py`, `ai_transport.py`, `serve_models.py` | 장비 감지, 역할별 모델 선택, OpenAI 호환/Ollama 호출 |
| `accounts.py`, `security.py`, `chat_history.py`, `eval_cases.py`, `eval_candidates.py`, `monitoring.py` | 계정·권한, 대화 기록, 평가셋, 운영 감시 |

설계 결정과 근거는 [docs/architecture.md](docs/architecture.md)에 있다.

## 4. 실행 환경 설정

### 요구 사항

| 구분 | 내용 |
|---|---|
| OS | Rocky Linux 8/9, Ubuntu(검증: 26.04), Windows(개발용) |
| Python | 3.11 이상(검증: 3.12, 3.13, 3.14). Rocky 8 기본 3.6은 동작하지 않는다 |
| 브라우저 | Playwright Chromium(수집·HWP 인쇄·E2E 테스트) |
| GPU(선택) | 로컬 모델 운영 시 NVIDIA GPU. 검증 구성은 2×RTX 4090(24GB). GPU가 없으면 OpenAI 호환 API 모드 |
| 선택 도구 | LibreOffice(Office → PDF), `hwp5txt`(HWP 원문 추출), `rsync`(백업) |

### 설치 (Linux)

```bash
./scripts/setup-linux.sh                 # OS 패키지 + .venv(Python 3.11+) + Playwright Chromium
./scripts/setup-linux.sh --libreoffice   # LibreOffice PDF 변환이 필요할 때
./scripts/setup-ollama.sh                # 로컬 모델을 쓸 때만 (GPU 필요)
```

### 설치 (Windows)

`run_windows.bat`을 실행하거나 수동으로 설치한다.

```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
python app.py
```

### Windows 오프라인 데모 실행 파일 (exe 1개)

GPU·모델 서버·API 키·인터넷·Python 설치 없이 Windows PC에서 질의응답을 시연하는 실행 파일이다. 시연용 합성데이터(`demo/`)와 웹 서버, 검색 엔진이 `MND-RAG-Demo.exe` 하나에 들어 있다.

| 항목 | 내용 |
|---|---|
| 실행 | `MND-RAG-Demo.exe`를 더블클릭한다. 콘솔 창이 뜨고 브라우저가 `http://127.0.0.1:8000/`을 연다(8000번이 쓰이고 있으면 다음 빈 번호). 끝낼 때는 콘솔 창을 닫는다. |
| 대상 | Windows 10/11 64비트. 첫 실행은 파일을 풀기 때문에 10~30초 걸리고, 이후에는 수 초 안에 뜬다. |
| 설치 위치 | `%LOCALAPPDATA%\MND-RAG-Demo\app`. 대화 기록과 설정은 그 아래 `data\`에 남는다. `--reset`은 처음 상태로 되돌린다. |
| 옵션 | `--port 8080`, `--no-browser`, `--reset` |
| 합성데이터 | `[합성]` 문서 6종(2022·2024·2026 국방백서, 2025 장병 복지 안내서, 2026 국방 AI 전환 추진계획, 2023 예비전력 운영 지침), 청크 57개(표 13개). 모든 수치는 지어낸 값이며 실제 정책·통계와 무관하다. |
| 대체 모델 | 임베딩은 글자 n-gram 해시 벡터(512차원), 리랭커는 질문 내용어가 근거에 나오는 비율, 답변은 근거 문장·표 행을 발췌해 [n]을 붙이는 방식이다. 생성 모델이 아니므로 요약·추론 품질은 실제 구성보다 낮다. |
| 그대로 동작하는 것 | Dense+BM25 하이브리드 검색, RRF, 최신판 우선·발간 연도 필터, 관련도 문턱에 의한 자료 밖 질문 거절, 근거 번호·수치 검증, 실시간 출력, 대화 기록·평가·관리자 설정 화면 |
| 빠진 것 | 문서 수집(Chromium 드라이버 제외), OCR·VLM, GPU 모델 관리. 이 기능은 Linux 서버 구성으로 실행한다. |

![Windows 데모 실행 화면](docs/images/windows-demo-exe.png)

시연 질문 예: "병장 월 봉급은 얼마인가?"(연도별 수치와 표 행 인용), 발간 연도 2022 선택 후 같은 질문(구판 수치), "오늘 서울 날씨는?"(자료 밖 질문 거절).

**직접 빌드하기** (Windows, Python 3.11, 저장소 루트에서):

```powershell
py -3.11 -m pip install -r requirements.txt pyinstaller==6.16.0
py -3.11 scripts\make_synthetic_data.py
py -3.11 -m PyInstaller --noconfirm packaging\windows\mnd_rag_demo.spec
```

결과는 `dist\MND-RAG-Demo.exe`(약 150MB, 대부분 Kiwi 형태소 사전)다. 소스에서 바로 데모를 띄우려면 `MND_DEMO=1`을 설정하고 `python app.py`를 실행한다. 관련 파일: `demo_mode.py`(오프라인 모드), `scripts/make_synthetic_data.py`(합성데이터 생성), `windows_launcher.py`(exe 진입점), `packaging/windows/mnd_rag_demo.spec`(빌드 설정).

### 설정 파일 `.env`

`.env.example`을 `.env`로 복사해 필요한 값만 채운다. `.env`는 git에 올리지 않는다.

| 항목 | 의미 |
|---|---|
| `LLM_API_KEY` | API 모드(Furiosa 등 OpenAI 호환 엔드포인트) 키. 로컬 모델만 쓰면 필요 없다 |
| `APP_API_TOKEN` | 설정하면 `/api/*`에 토큰이 필요하다. `127.0.0.1` 밖으로 바인딩할 때 반드시 설정한다 |
| `TRUSTED_PROXIES` | 믿을 리버스 프록시 주소. 이 주소와 이 기기가 보낸 `X-Forwarded-For`만 접속 주소로 인정한다 |
| `CRAWL_CONTACT` | 수집기 User-Agent에 붙일 연락처 |
| `OLLAMA_TEXT_ENDPOINT`, `OLLAMA_VISION_ENDPOINT` | 역할별 Ollama 서버 주소 |
| `SESSION_HOURS`, `AUDIT_DAYS`, `CHAT_HISTORY` | 로그인 유지 시간, 감사 기록 보존 일수, 대화 기록 보존 여부 |

모델은 웹의 **장비·모델** 탭 선택이 우선하며 `data/model-settings.json`에 저장된다.
답변 길이·근거 수·관련도 문턱은 **관리자 설정** 탭에서 바꾸며 `data/rag-settings.json`에 저장된다.

## 5. 구동 명령어

### 서버

```bash
./scripts/server.sh start         # 모델 서버(GPU가 있으면) + 웹 서버. http://127.0.0.1:8000
./scripts/server.sh status        # 서비스별 실행 여부, pid, 주소
./scripts/server.sh restart web   # 코드나 .env 를 바꾼 뒤
./scripts/server.sh logs web      # 로그 보기
./scripts/run.sh                  # 개발용: 웹 서버만 터미널에 붙여 실행
```

| 서비스 | 주소 | 역할 |
|---|---|---|
| 웹 서버 | `127.0.0.1:8000` | 웹 UI와 API |
| 모델 text | `127.0.0.1:11436` | LLM, 임베딩 (GPU 0) |
| 모델 vision | `127.0.0.1:11437` | VLM, OCR (GPU 1) |
| 모델 rerank | `127.0.0.1:8410` | 로컬 리랭커 (선택) |

첫 관리자 계정은 회원 관리 탭에서 만들거나 명령줄로 만든다.

```bash
.venv/bin/python accounts.py add admin --admin
```

상시 운영은 systemd 사용자 서비스로 설치한다(자동 재시작, 부팅 시 시작, 백업 타이머).

```bash
./scripts/systemd.sh install
```

Docker로 실행할 수도 있다.

```bash
./scripts/docker.sh up -d app                        # Ubuntu 이미지, :8000
./scripts/docker.sh --profile rocky up -d app-rocky  # Rocky Linux 9 이미지, :8001
```

### 데이터 파이프라인 (CLI)

웹의 문서 수집·VectorDB 관리 탭으로도 같은 작업을 할 수 있다. Qdrant 로컬 모드는 한 프로세스만 DB 폴더를 열 수 있으므로,
CLI로 사용 중인 DB를 갱신할 때는 웹 서버를 먼저 멈춘다(웹의 새 버전 생성은 별도 폴더에 색인하므로 상관없다).

```bash
# 1) 스캔 문서·깨진 쪽 OCR (끝난 쪽은 건너뛴다)
python ocr_scanned.py --kind garbled --endpoint http://127.0.0.1:11437/v1 --model qwen3-vl:8b-instruct --concurrency 2 --dpi 200
# 2) 데이터셋: 문서 선별 → 레이아웃 분석 → 목차 기반 청킹 → 표·도표 추출
python dataset_builder.py --title "2022년 국방백서"        # --title 생략 시 전체 문서
# 3) 도표·표를 VLM으로 설명 (결과는 dataset/vlm/ 에 캐시)
python figure_enricher.py --concurrency 8
# 4) VLM 결과를 청크에 합치고 색인
python dataset_builder.py --title "2022년 국방백서"
python rag_index.py build
# 또는 단계별 실측을 남기는 CLI
python build_vectordb.py --stage dataset --dataset dataset/rebuild-20261012
python build_vectordb.py --stage index --dataset dataset/rebuild-20261012 --embedding-provider ollama
python build_vectordb.py --stage verify --answer
```

### 점검

```bash
./scripts/check.sh          # ruff 린트 + 단위·API 테스트 + 커버리지 하한 60%
./scripts/check.sh --e2e    # 위에 더해 실제 Chromium 브라우저 테스트(tests/e2e_*.py)
```

GitHub Actions(`.github/workflows/ci.yml`)도 같은 순서로 돈다. 테스트의 모델 호출은 fixture로 대체한다.

### 출력 구조

```text
data/runs/<job-id>/                 # 수집 작업
├─ documents.csv, documents.jsonl   # 제목·발간부서·발간일·카테고리·목차·URL·원문
├─ rag_chunks.jsonl, run.log
├─ job_config.json                  # API key는 저장하지 않는다
└─ documents/<게시물 제목>/          # 원본 첨부, converted_pdf/, original_text.txt, metadata.json
dataset/<이름>/chunks.jsonl         # 최종 청크(본문·표·도표, section_path, 쪽 범위, ocr 표시)
dataset/vlm/, dataset/figures/      # 도표·표 VLM 결과와 이미지
vectordb/version-<id>/              # Qdrant + BM25 (데이터셋 해시별 버전)
data/users.db, data/chat-history.db # 계정·감사 기록 / 대화 기록·평가셋
```

생성물(`data/`, `dataset/`, `vectordb/`, `eval/`)과 `.env`는 git에 올리지 않는다.

## 6. 개발 과정의 핵심 프롬프트

이 프로젝트는 코딩 에이전트(Codex, Claude)에 작업 지시 프롬프트를 주어 구현·리뷰했다. 커밋 24개와 작업 문서 31개(`docs/`)에
과정과 실측을 남겼다. 프롬프트는 모두 **모델이 할 일보다 하지 말아야 할 일을 먼저** 적는 방식으로 썼다.

### 6.1 시스템에 들어간 프롬프트

| 프롬프트 | 위치 | 핵심 문장 | 설계 이유 |
|---|---|---|---|
| 답변 지시문 | `rag_answer.py` `SYSTEM_PROMPT` | "틀린 답보다 모른다는 답이 낫다. [근거]에 있는 내용만 사용한다… 사실을 말하는 문장마다 근거 번호를 붙인다." | 근거 규칙(1~5, 7, 8)은 고정하고 6번 형식 규칙만 간결·보고서로 교체한다 |
| 도표 VLM | `figure_enricher.py` `PROMPT` | "같은 영역에서 PDF로 추출한 글자(숫자·명칭은 이것이 정확하다)… 막대 높이·눈금으로 값을 추정하지 않는다." | 이미지 글씨 오독('스커드→스키드', '11군단→1군단')과 막대 높이 추정을 막는다 |
| 표 VLM | `figure_enricher.py` `TABLE_PROMPT` | "머리행이 2단 이상이면 열 이름을 '상위열-하위열'로 합친다… TITLE/DESCRIPTION/TABLE 형식으로만 출력한다." | 긴 표가 JSON 문자열 안에서 잘리거나 이스케이프가 깨지는 문제를 피한다 |
| 스캔 OCR | `ocr_scanned.py` `PROMPT` | "글자를 빠짐없이 그대로 옮긴다… 한국어 문서이므로 조사·어미는 한글로 쓴다. 추측해서 고치지 않는다." | 국한문 혼용 문서의 일본어 조사 혼입(の→의)을 줄이고, 남은 것은 후처리로 고친다 |
| 평가 후보 | `eval_candidates.py` `PROMPT` | "위 발췌만으로 답할 수 있는 질문 하나와 그 답을 만든다… 좋은 질문을 만들 수 없으면 question을 빈 값으로 둔다." | 답의 수치가 원문에 없으면 버리고, 사람이 근거와 대조해 승인한다 |

답변 지시문의 원칙은 다음과 같다(전문은 `rag_answer.py`).

```text
1. [근거]에 있는 내용만 사용한다. 근거가 있어도 확실히 답할 수 없으면(다른 대상·연도·조건, 같은 시점 근거끼리 상충,
   글이 깨짐) "제공된 자료에서 확인할 수 없습니다."라고 답한다. 짐작으로 채우지 않는다.
2. 사실을 말하는 문장마다 근거 번호를 [1], [2]처럼 붙인다.
3. 수치·날짜·고유명사는 근거 그대로 쓴다. 근거에 없는 수치(증감률·합계·앞으로의 값)를 계산하거나 추정하지 않는다.
   예: '전차와 장갑차 6,900여 대'를 '전차 6,900여 대'로 바꾸지 않는다.
4. 여러 연도의 자료는 최신 자료부터, 출처별로 나눠 제시한다. 질문의 전제가 근거와 다르면 바로잡는다.
5. 도표 이미지가 있으면 수치·명칭은 PDF 원본 글자를, 관계·배치는 이미지를 따른다.
```

### 6.2 개발에 쓴 작업 지시 프롬프트

| 프롬프트 | 핵심 지시 | 결과 |
|---|---|---|
| 기관 레지스트리 조사 ([docs/prompts/phase1-agency-registry.md](docs/prompts/phase1-agency-registry.md)) | "직접 열어서 본 주소만 적는다… 이 작업에서는 빈칸이 틀린 값보다 훨씬 낫다." 범위(P0~P2), 조사하지 않는 대상, robots.txt 기록, `agency_registry.py validate`로 검증되는 형식 | `config/agencies.json`. 수집기는 레지스트리의 호스트만 허용한다 |
| 결함 수정 지시 | "재현 테스트를 먼저 쓰고 고친다. 재현한 결함만 기록한다." | 작업 내역의 결함 표, 회귀 테스트(`tests/test_grounding.py`, `tests/test_security.py` 등) |
| 측정·기록 지시 | "측정한 값만 문서에 적는다. 측정이 없으면 추정하지 않는다." | 성능 기록에 "Codex 자체 토큰은 계측값이 없어 기록하지 않는다"처럼 빈 값을 명시 |
| 평가 후보 1차 검토 | 로컬 모델 후보 70개를 근거와 대조해 승인·버림 권장과 이유를 남긴다(사람이 확정) | 승인 권장 61, 버림 권장 9, 근거와 맞지 않는 답 6개 수정 |

## 7. 문제 해결 과정

결함은 대부분 **재현 → 원인 → 수정 → 실제 모델·문서로 재확인** 순서로 고쳤다.

### 7.1 대표 사례: "모른다고 답하라"는 지시가 모델에 닿지 않았다

| 단계 | 내용 |
|---|---|
| 증상 | 모르는 질문("2030년 병장 봉급은?")에 모델이 "추측이 가능합니다"라며 추정치를 썼다 |
| 원인 | 보고서 설정(근거 20개 × 2,000자)의 입력이 약 24,000토큰으로 로컬 문맥 8,192토큰을 넘었다. Ollama는 넘친 입력의 앞부분, 곧 지시문부터 버린다. 재현 실험에서 모델은 4,098토큰만 읽고 지시를 따르지 않았다 |
| 수정 | `fit_to_context`: 지시문·질문·답변 상한·이미지를 먼저 확보하고 남는 자리에 근거를 줄여 넣는다. 토큰 어림을 글자당 0.55에서 0.75로 고쳤다(실측 본문 0.64, 표 0.74, 섞인 근거 0.76). 최소 근거도 들어가지 않으면 호출 전에 거부한다 |
| 결과 | 운영 설정 그대로 입력 3,763~6,531토큰으로 문맥 안에 들어갔다. 같은 질문에 모델 스스로 "확인할 수 없습니다"라고 답했다. 관리자 설정이 문맥을 넘으면 화면과 운영 경보로 알린다 |

![관리자 설정의 문맥 예산 경고](docs/images/admin-context-budget.png)

### 7.2 그 밖의 결함

| 증상 | 원인 | 수정 | 확인 |
|---|---|---|---|
| "국방혁신 4.0" 질문의 근거 8개 중 6개가 깨진 글자 | PDF 글꼴에 문자 대응표가 없음 | 깨진 글자 5% 이상인 쪽만 VLM OCR(6개 파일 316쪽) | 깨진 청크 299 → 0 |
| 추이 질문에 1993년판부터 답함 | 추이 질문은 최신판 가산을 끄고 오래된 판부터 번호를 매김 | 추이 질문도 최신판 우선, 최신판부터 [1] | [1]=2026년 자료, 2026→2018 순 |
| 범위 밖 질문에도 근거를 엮어 답할 수 있음 | 검색은 언제나 근거를 채운다 | 리랭커 최고점 0.3 미만이면 모델 호출 없이 거절 | 범위 밖 6문항 0.000~0.010, 답 있는 8문항 0.991 이상 |
| 근거 번호 없는 추정 답이 정상으로 나감 | 지시문이 짐작을 막지 않았고 사후 확인이 없었다 | 번호 없는 답 보류(원문은 관리자만 조회), 짐작 표현 표시 | "2030년 봉급" 보고서형 답 보류 |
| VLM이 도표 명칭·수치를 오독 | 이미지의 작은 글씨를 추정 | 영역의 PDF 글자를 프롬프트에 함께 넣고, 이름처럼 생긴 단어만 교정 | 일반 낱말 오교정('양국의→미국의') 방지 |
| "전차와 장갑차 6,900여 대"를 전차 수로 답함 | 답변 모델(EXAONE)의 대상 혼동 | 지시문에 수치 대상 규칙 추가, 추이 질문은 gpt-oss로 | 북한 전차 보유 추이 질문 정답 |
| 합본 백서 청크 43% 중복, 부록 글 10% 누락 | 전체·본문·부록 파일을 함께 넣고, 작은 부록 글자를 도표 라벨로 분류 | '전체' 파일만 사용, 부록 구간 글자 크기 별도 분석 | 2022 백서 중복 제거, 부록 본문 복구 |
| 로그인 실패 제한 우회 | `X-Forwarded-For`를 누구에게서나 믿음 | 이 기기와 `TRUSTED_PROXIES`가 보낸 머리글만 인정 | 주소를 바꿔 40번 틀리는 시나리오 차단 |
| 서버 시작 직후 `database is locked` | 첫 연결의 WAL 전환이 여러 스레드에서 겹침 | `sqlite_init.py`: 준비는 한 번, 한 스레드, 재시도 | 회귀 테스트 |
| HTML 형태의 HWP가 iframe으로 서버 파일을 PDF에 포함 | 파일 URL 탐색 허용 | 가상 출처·CSP로 같은 작업 폴더의 정적 자원만 허용 | 비밀 표식 파일·심볼릭 링크 이탈 차단 |

전체 목록은 [2026-10-14 작업 내역](docs/work-log-20261014.md#발견한-결함과-수정), [2026-10-15 리뷰 반영](docs/review-fixes-20261015.md),
[책임 있는 답변](docs/responsible-ai.md)에 있다.

## 8. 실행 결과 화면

| 질의응답: 범위 밖 질문 거절 | 평가 후보 검토 |
|---|---|
| ![범위 밖 질문 거절](docs/images/ask-refusal.png) | ![평가 후보 검토](docs/images/eval-candidates.png) |
| **운영 상태(5분 점검)** | **회원 관리·감사 기록** |
| ![운영 상태](docs/images/ops-status.png) | ![회원 관리와 감사 기록](docs/images/members-audit.png) |

화면은 실제 웹 UI(`app.py` + `static/`)를 실제 Chromium으로 연 것이며, 모델 추론과 벡터DB는 fixture로 대체했다.
같은 화면은 아래 명령으로 다시 만들 수 있다.

```bash
.venv/bin/python scripts/capture_screens.py docs/images        # 질의응답 화면 2장
.venv/bin/python tests/e2e_settings.py <폴더>                   # 관리자 설정·문맥 예산
.venv/bin/python tests/e2e_eval_candidates.py <폴더>            # 평가 후보
.venv/bin/python tests/e2e_monitoring.py <폴더>                 # 운영 상태
.venv/bin/python tests/e2e_accounts.py <폴더>                   # 로그인·회원 관리
```

## 9. 검증 결과와 한계

### 검색 성능 (2022 국방백서, 질문 150개, 초기 API 구성)

| 설정 | R@1 | R@5 | MRR |
|---|---|---|---|
| 벡터만 | 0.687 | 0.927 | 0.794 |
| BM25만 | 0.720 | 0.933 | 0.819 |
| 하이브리드(RRF) | 0.747 | 0.953 | 0.837 |
| **하이브리드 + 리랭커** | **0.873** | **0.987** | **0.928** |

- VLM 도표 설명을 넣자 도표 질문 R@1이 0.333에서 0.762로 올랐다. 열 구분이 필요한 표 질문은 7/8에서 8/8이 됐다.
- 청크 크기 400/700/1,000자의 페이지 기준 R@1은 0.847/0.867/0.793이었다.
- 이 점수는 한 권의 자동 생성 질문 평가다. 현재 데이터셋의 점수는 사람이 확정한 평가셋으로 다시 재야 한다.

### 테스트

| 실행 | 결과 |
|---|---|
| 2026-10-15 서버 (`./scripts/check.sh --e2e`) | 474 passed, 커버리지 65.09%, Chromium E2E 7종 통과 |
| 2026-12-15 클라우드 재실행 | 473 passed·1 skipped(rsync 없음), 커버리지 64.57%, E2E 4종(설정·운영 감시·평가 후보·계정) 통과 |
| 2026-12-17 오프라인 데모 추가 | 480 passed·1 skipped(데모 모드 7건 추가). Windows exe는 Wine 9.0(Windows 환경)에서 기동·상태·질의응답·거절·스트리밍을 확인했다. 실제 Windows PC 실행은 확인이 필요하다. |

### 한계와 다음 단계

| 항목 | 내용 |
|---|---|
| 평가 기준 점수 | 평가 후보 70개(답하지 말아야 할 질문 15개 포함)를 사람이 확정한 뒤 첫 평가를 돌린다 |
| 문장 단위 사실 검증 | 근거 번호가 붙은 문장이 실제로 근거와 맞는지는 표현 겹침으로 어림한다. 최종 정확도는 사람 검수 평가셋으로 확인한다 |
| 로컬 14B 지시 준수 | 계산 금지를 어기고 증가율을 계산하는 경우가 있다. "확인 필요"로 표시만 된다 |
| 토큰 어림 | 글자 수 기반 어림이다. 실제 tokenizer 기반 검증은 확인이 필요하다 |
| 수집 범위 | 국방부 robots.txt가 신규 수집을 막는다. EBOOK 전용 26건, 스캔 OCR 남은 쪽은 미처리다 |
| 커버리지 | 64%(목표 80%). 수집기는 브라우저 테스트로만 검증된다 |

## 10. 운영 권고와 문서 안내

### 운영 권고
- 요청 간격은 기본 1.2초 이상을 유지하고, 처음에는 `max_pages=1`, `max_items=3`으로 selector와 다운로드를 확인한다.
- robots.txt와 사이트 이용 조건을 따른다. 경로 단위 예외는 운영자가 결정하고 기록한 경우에만 쓴다([업무분야별 자료 수집](docs/crawl-mnd74-20261014.md)).
- 특수전·정보 조직 자료는 수집 범위에서 제외한다.
- API Key는 메모리에서만 쓰며 `job_config.json`에 저장하지 않는다. 외부에 노출할 때는 `APP_API_TOKEN`과 계정 로그인을 함께 쓴다.

### 문서 안내

| 문서 | 내용 |
|---|---|
| [docs/README.md](docs/README.md) | 작업 문서 전체 목록과 현재 상태 |
| [docs/manual-user.md](docs/manual-user.md), [docs/manual-admin.md](docs/manual-admin.md) | 일반 사용자·관리자 매뉴얼 |
| [docs/architecture.md](docs/architecture.md) | 구조, 파일별 역할, 설계 결정과 근거 |
| [docs/running.md](docs/running.md), [docs/operations.md](docs/operations.md) | 서버 실행, systemd·백업·복원 |
| [docs/model-control.md](docs/model-control.md), [docs/on-premise.md](docs/on-premise.md) | 장비별 모델 운영, 온프레미스 구성 |
| [docs/responsible-ai.md](docs/responsible-ai.md) | 근거 없는 답을 막는 장치와 실측 |
| [docs/evaluation.md](docs/evaluation.md) | 평가셋 만들기 |
| [docs/environment-linux.md](docs/environment-linux.md) | Rocky Linux·Ubuntu·Docker 환경 구축 |

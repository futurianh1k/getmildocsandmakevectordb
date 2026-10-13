# 국방부 정책자료집 수집·RAG 구축기

웹의 **장비·모델** 탭에서 CPU·RAM·GPU 사용률, VRAM·온도·전력과 모델 서버 상태를 확인하고
LLM·VLM·임베딩·OCR 모델을 선택한다. GPU 없는 장비는 API만 사용하며, 현재 2×4090에서는
Ollama Qwen3-14B / Qwen3-VL-8B-Instruct / Qwen3-Embedding-4B를 실행한다.
**OCR 실험** 탭에서 수집한 PDF 페이지를 VLM 또는 PaddleOCR GPU로 인식한다.
설치·실행·DB 전환과 측정 기록은 [장비별 모델 운영](docs/model-control.md)을 참고한다.
문서 수집 탭은 **최근 5개년**을 기본 범위로 제공하며, 올해 포함 시작·종료 연도와
제외 건수를 표시한다. [최근 연도 수집 방법](docs/crawl-recent-years.md)을 참고한다.
**VectorDB 관리** 탭에서 모델·데이터셋·해시·버전을 함께 관리하고 사용 버전을 선택한다.
OCR 원문 비교와 작업·수집 기록의 검색·메모·복원은 [웹 기록 관리](docs/ui-history-and-versions.md)를 참고한다.
현재까지의 작업, 장비·모델·데이터셋·DB 상태, 실측과 남은 작업은
[통합 작업 내역 (2026-10-11)](docs/work-log-20261011.md)에 정리했다.
코드 리뷰, 개발 계획, 보안 설정(`APP_API_TOKEN` 등)은 [보안 하드닝](docs/security-hardening-20261011.md)을 참고한다.

## v1.1 목록 탐색 개선

국방부 정책자료집 목록에서 게시물이 첫 화면 DOM에 바로 잡히지 않는 경우를 대비해, **게시물 탐색 전에 목록 페이지를 점진적으로 아래로 스크롤한 뒤 링크를 수집**하도록 변경했다.

동작 순서는 다음과 같다.

```text
목록 페이지 접속
→ 페이지 상단으로 이동
→ viewport의 약 80%씩 단계적으로 Scroll Down
→ 각 단계에서 약 220ms 대기
→ 페이지 하단/DOM 높이 안정화 확인
→ 게시물 상세 링크 탐색
→ 0건이면 700ms 대기 후 재스크롤·재탐색
→ 게시물 처리
```

다음 목록 페이지로 이동한 뒤에도 동일하게 스크롤을 먼저 수행한다. 실행 로그에는 `게시물 탐색 전 스크롤 다운 시작` 메시지가 표시된다.


대상 기본 URL: `https://www.mnd.go.kr/mnd/173/subview.do`

## 핵심 기능

- Playwright Chromium으로 목록 페이지 → 상세 페이지 → 다음 목록 페이지 순회
- 상세 페이지 하단 자동 스크롤
- PDF, HWP, HWPX, DOC/DOCX, XLS/XLSX, PPT/PPTX, TXT, ZIP 등 첨부 후보 다운로드
- 게시물 제목별 폴더 생성, 첨부 표시 제목/원래 파일명 기반의 안전한 로컬 파일명 부여
- 원본 파일 항상 보존
- LibreOffice가 있으면 HWP/HWPX/Office 문서를 PDF로 변환 시도
- PDF(pypdf), HWPX(XML), DOCX, TXT 원문 추출; HWP는 `hwp5txt`가 설치되어 있으면 추출
- `PDF/문서 원문 + 제목 + 발간부서 + 발간일 + 카테고리 + 목차 + URL`을 `documents.csv`, `documents.jsonl`로 저장
- 원문은 문서 폴더의 `original_text.txt`에도 별도 저장
- RAG용 `rag_chunks.jsonl` 자동 생성: 문서/페이지/메타데이터/URL 포함
- Furiosa AI 등 OpenAI-compatible LLM endpoint, API key, model 입력 지원
- LLM은 수집에 필수 아님. 누락된 발간부서/발간일/카테고리/목차 보강에만 선택적으로 사용
- 웹 UI에서 시작/중지, 처리 건수, 첨부 수, 청크 수, 실시간 로그, 결과 표 확인
- CSV/JSONL/RAG JSONL/log/전체 ZIP 다운로드

## Windows 실행

1. Python 3.11 이상 설치
2. `run_windows.bat` 더블클릭
3. 브라우저에서 `http://127.0.0.1:8000`

첫 실행은 Playwright Chromium 설치 때문에 시간이 걸릴 수 있다.

수동 실행:

```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
python app.py
```

## Linux 실행 (Rocky Linux / Ubuntu)

```bash
./scripts/setup-linux.sh     # OS 패키지 + venv(Python 3.11+) + Playwright Chromium
./scripts/server.sh start    # 모델 서버 + 웹 서버를 백그라운드로. http://127.0.0.1:8000  (docs/running.md)
./scripts/run.sh             # 터미널에 붙여 웹 서버만 실행(개발용)
```

Docker로 실행하려면:

```bash
./scripts/docker.sh up -d app                        # Ubuntu 26.04 이미지, :8000
./scripts/docker.sh --profile rocky up -d app-rocky  # Rocky Linux 9 이미지, :8001
```

Rocky Linux 8의 기본 `python3`는 3.6이라 코드가 동작하지 않는다. `setup-linux.sh`가
3.11 이상을 골라(없으면 `python3.12`를 설치해) `.venv`를 만든다.

LibreOffice PDF 변환이 필요하면 `./scripts/setup-linux.sh --libreoffice`로 설치한다.
구형 `.hwp` 직접 텍스트 추출은 `hwp5txt`가 있을 때 동작한다. 없더라도 원본 다운로드는 정상
수행하며, LibreOffice가 해당 HWP를 열 수 있으면 변환된 PDF에서 텍스트를 추출한다.

자세한 내용(검증 조합, 빌드 인자, 알려진 제약)은 [docs/environment-linux.md](docs/environment-linux.md)를 본다.

## 출력 구조

```text
data/runs/<job-id>/
├─ documents.csv
├─ documents.jsonl
├─ rag_chunks.jsonl
├─ run.log
├─ job_config.json          # API key는 저장하지 않고 ******** 처리
└─ documents/
   └─ <게시물 제목>/
      ├─ <첨부제목>.pdf
      ├─ <첨부제목>.hwp
      ├─ converted_pdf/
      │  └─ <첨부제목>.pdf
      ├─ original_text.txt
      ├─ rag_chunks.jsonl
      └─ metadata.json
```

## Furiosa AI 설정

웹 UI에서 다음 값을 입력한다.

- Endpoint: OpenAI compatible base endpoint. 예: `https://HOST/v1`
- Model: 배포된 모델 ID
- API Key: Bearer token

API Key는 실행 중 메모리에서만 사용하며 `job_config.json`에는 저장하지 않는다.

## 운영 권고

- 기본 `delay_sec=1.2` 이상을 유지해 대상 서버에 과도한 부하를 주지 않는다.
- 처음에는 `max_pages=1`, `max_items=3`으로 selector와 다운로드 동작을 확인한다.
- 사이트 DOM이 개편되면 `crawler.py`의 목록/첨부 selector 휴리스틱을 조정한다.
- JavaScript 전용 다운로드 버튼은 Playwright `expect_download()` fallback으로 처리한다.
- 실제 공개/재배포 범위와 이용조건은 원문 사이트의 정책을 따른다.

## RAG 데이터셋·질의응답 (v2)

수집(`data/runs/`)과 데이터셋 생성을 분리했다. 모든 작업 폴더의 문서를 모아 하나의 데이터셋·색인을 만들고, 웹 UI의 **질의응답** 탭에서 질문한다.

현재 2×RTX 4090 머신의 Furiosa/온프레미스 분리 구성과 실행 명령은
[온프레미스 가이드](docs/on-premise.md)에 있다. 실제 19,048개 청크 구축 시간, 토큰 사용량,
VLM OCR 및 앱 답변 검증은 [성능 기록](docs/performance-20261010.md)을 본다.
아래 명령은 기본 `dataset/`·`vectordb/` 경로를 쓰는 기존 파이프라인이다.

```bat
:: 1) 데이터셋: 문서 선별('전체' 파일이 있으면 그것만, 없으면 본문+부록. 영문본 제외) → 목차 기반 청킹 → 표·도표 추출
python dataset_builder.py --title "2022년 국방백서"      :: --title 생략 시 전체 문서
:: 2) 도표를 Qwen3-VL로 설명(결과는 dataset/vlm/에 캐시, 다시 실행하면 새 도표만 처리)
python figure_enricher.py --concurrency 8
:: 3) VLM 결과를 청크에 합치기
python dataset_builder.py --title "2022년 국방백서"
:: 4) 임베딩 + 색인 (Qdrant 로컬 + BM25). 바뀐 청크만 다시 임베딩
python rag_index.py build
:: 5) 웹 UI 실행 → 질의응답 탭
python app.py
```

| 파일 | 역할 |
|---|---|
| `dataset_builder.py` | PDF 레이아웃(글자 크기·폰트)으로 장/절/항 제목, 본문, 각주, 표, 도표 캡션을 구분해 청크 생성 |
| `figure_enricher.py` | 도표 영역을 잘라 Qwen3-VL로 설명·Markdown 표 생성. 영역의 PDF 글자를 함께 넣어 수치·명칭 오독을 줄임 |
| `rag_index.py` | Qwen3-Embedding-8B 임베딩, Qdrant 로컬 모드, Kiwi+BM25, RRF 결합, Qwen3-Reranker-8B 재정렬 |
| `rag_answer.py` | 근거로 답변 생성(EXAONE-4.0-32B). 상위 근거에 도표가 있으면 Qwen3-VL이 원본 이미지를 다시 확인. 근거에 없는 수치는 `unverified`로 표시 |
| `rag_eval.py` | 질문·정답 세트 생성과 설정별 recall@k/MRR 비교 (`eval/report.md`) |

생성물(`dataset/`, `vectordb/`, `eval/`)은 git에 올리지 않는다.

주의
- Qdrant 로컬 모드는 한 프로세스만 `vectordb/`를 열 수 있다. 웹 서버 실행 중에는 `rag_index.py build/search`를 함께 실행할 수 없으니 서버를 끄고 실행한다.
- 질문 1건에 약 8~15초가 걸린다(검색·리랭킹 6~9초 + 생성 1~6초).
- VLM이 만든 도표 설명에는 오류가 있을 수 있다. 답변 아래 근거 자료(도표 썸네일, 원문)로 확인한다.

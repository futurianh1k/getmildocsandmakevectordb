# 구조와 설계

2026-10-11 현재 운영 상태·실측은 [통합 작업 내역](work-log-20261011.md)에 있다.
아래 기존 파이프라인은 유지하면서 장비별 모델 선택과 웹 버전 관리를 추가했다.

## 현재 모델 선택과 웹 관리 구조

```text
hardware.py → CPU / RAM / 개별 GPU 상태
    ↓
model_control.py → API / 자동 / 온프레미스 정책, 역할별 모델·서버 선택
    ├─ GPU 없음 → Furiosa 등 API
    └─ 2×4090 → GPU 0: Ollama 14B LLM + 4B 임베딩
                 GPU 1: Ollama 8B Instruct VLM / OCR
    ↓
ai_transport.py → OpenAI 호환 API / Ollama native 요청·GPU 로딩 검사
    ↓
model_api.py → 연결 검사 / 모델 다운로드 / OCR / 색인 작업 API
    ├─ data/model-jobs/ → 작업 입력·상태·시각·로그·메모·성능
    └─ version_store.py → 모델·데이터셋별 VectorDB 버전·사용 버전 선택
           ├─ data/dataset-versions/<sha256>/ → 고정 청크·통계·도표 manifest
           ├─ vectordb/version-<id>/ → 별도 Qdrant + BM25
           └─ data/vectordb-registry.json → 버전 목록·모델별 선택 상태
```

`app.py`와 `static/`은 탭 11개를 제공한다(2026-10-14).
- 모든 계정: 질의응답, 내 기록
- 관리자: 대화 기록, 평가, 문서 수집, 장비·모델, OCR 실험, VectorDB 관리, 관리자 설정, 회원 관리, 운영 상태

화면에서 탭을 숨기는 것은 편의이고, 권한은 `security.auth_middleware`가 API마다 판정한다([accounts.md](accounts.md)).
수집 API의 연도 필터는 발간일을 우선하며 웹 기본값은 최근 5개년이다.
수집 기록은 작업 폴더의 `job_status.json`과 `data/crawl-jobs/`에서 복원한다.
OCR 원문 API는 등록된 PDF ID로 원본·페이지 이미지를 반환한다.

새 웹 색인은 별도 프로세스와 새 DB 경로를 사용한다. 데이터셋 SHA256을 확인해 스냅샷을 만들고,
완료 후 사용자가 호환되는 버전을 선택해야 질의응답에 반영한다.
검색은 현재 선택한 임베딩 구성과 일치하는 DB를 사용한다.
스냅샷이 참조하는 원본 PDF·도표 이미지 경로는 따로 보존한다.
자세한 API·저장·복원 동작은 [웹 이력과 버전 관리](ui-history-and-versions.md)를 따른다.

## 질의응답 한 건의 흐름 (2026-10-14)

```text
브라우저 ─ POST /api/ask/stream ─→ security.auth_middleware (로그인·역할·출처 확인, 세션 확인은 스레드에서)
    ↓
ask_api._ask_runtime → 장비·모델 탭의 모델·리랭커, 관리자 설정(근거 수·글자 수·답변 상한)
    ↓
rag_answer.AnswerEngine._prepare
    ├─ rag_index.Retriever.search: 벡터 + BM25 → RRF → 리랭커 → 최신판 가산
    │    (추이 질문도 최신판 우선, 문서당 근거 수 제한, 최신판부터 번호)
    ├─ 관련도 문턱: 리랭커 최고 점수 < 0.3 → 모델에 묻지 않음 (refusal=low_relevance)
    ├─ 깨진 근거 제외
    └─ fit_to_context: 지시문·질문·답변 상한·이미지를 먼저 확보하고 근거를 줄여 넣음 (context_trimmed)
         최소 근거도 들어가지 않는 예산은 오류로 거부
    ↓
모델 (로컬 Ollama / API), 실시간 출력
    ↓
_finish: 실제 전송한 context_text 기준으로 검증, 근거 번호가 없으면 보류(refusal=uncited, withheld), 확인 필요 표시
         (uncited · unverified · weak_citations · speculative)
    ↓
chat_history.record → data/chat-history.db (질문자 계정, 실행 조건, 보류한 원래 답)
```

2026-10-15부터 스트리밍 초안은 첫 유효한 근거 번호 전까지 보류한다.
`withheld`는 질의응답 API 응답에서 제외하고 관리자 대화 기록에서만 조회한다.
전체 원문 `text`와 전송 범위 `context_text`를 함께 보존한다.
변경·회귀 검증은 [리뷰 반영 기록](review-fixes-20261015.md)을 따른다.

## 기존 파이프라인 데이터 흐름 (초기 API 구성)

```
국방부 정책자료집 웹사이트
  │  crawler.py  (Playwright: 분류 선택 → 목록 스크롤 → 문서 카드 클릭 → 첨부 PDF 저장)
  ▼
data/runs/<작업ID>/documents/<분류>/<문서>/*.pdf, metadata.json, documents.jsonl
  │
  ├─ ocr_scanned.py      스캔 PDF(텍스트 층 없음) → Qwen3-VL OCR → dataset/ocr/<파일해시>/p0001.md …
  │
  │  dataset_builder.py  (1차) 문서 선별 → PDF 레이아웃/OCR 분석 → 목차 기반 청크 + 도표·표 레코드
  ▼
dataset/chunks.jsonl, dataset/figures.jsonl
  │  figure_enricher.py  도표·복잡한 표 영역을 잘라 Qwen3-VL로 설명·Markdown 표 → dataset/vlm/*.json, dataset/figures/*.png
  │  dataset_builder.py  (2차) VLM 결과를 청크에 합침
  ▼
dataset/chunks.jsonl (최종)
  │  rag_index.py build  Qwen3-Embedding-8B → Qdrant(로컬) / Kiwi 형태소 → BM25
  ▼
vectordb/qdrant, vectordb/bm25.json (기존 bm25.pkl은 데이터 전용 로더로 읽는다)
  │  rag_answer.py       하이브리드 검색 → Qwen3-Reranker → 답변 생성(EXAONE / gpt-oss / Qwen3-VL)
  ▼
ask_api.py  /api/ask, /api/figures/<id>, /api/rag/status  →  static/ (질의응답 탭)
```

수집(`data/runs`)과 데이터셋 생성은 분리돼 있다. 데이터셋은 모든 작업 폴더를 모아 만들기 때문에 청킹 방식을 바꿔도 다시 수집할 필요가 없다.

## 파일별 역할

| 파일 | 역할 |
|---|---|
| `crawler.py` | 분류별 수집. 목록 카드가 `javascript:jf_artclView(...)` 폼 제출 방식이라 클릭으로 들어가고 뒤로가기로 복귀. 이전 작업에서 받은 문서는 건너뜀. 페이지 탐색은 `crawl_pages.py`, 첨부 찾기·저장은 `crawl_attachments.py` |
| `storage.py` | 문서 저장, `documents.csv/jsonl`, 완료 이력(`load_completed_urls_in_runs`) |
| `dataset_builder.py` | 문서 선별, 목차 기반 청킹, VLM 결과 병합. PDF 레이아웃 분석(`PdfAnalyzer`)은 `pdf_layout.py`, OCR Markdown 분석(`OcrDoc`·`HybridDoc`)은 `ocr_docs.py` |
| `ocr_scanned.py` | 스캔 페이지 OCR. 페이지별 캐시라 중단 후 이어서 실행 가능 |
| `figure_enricher.py` | 도표·표 VLM 처리(영역 자르기, 프롬프트, 명칭 오독 교정, 수치 검증, 표 누락률) |
| `rag_index.py` | 임베딩·색인 생성(바뀐 청크만 재계산), `Retriever`(하이브리드 검색 + 리랭킹) |
| `rag_answer.py` | `AnswerEngine`: 근거 구성, 지시문, 문맥 맞추기, 관련도 문턱, 답변 생성, 보류와 확인 필요 표시([responsible-ai.md](responsible-ai.md)) |
| `rag_eval.py` | 질문 세트 생성, 설정별 recall@k/MRR 비교 |
| `hardware.py` | CPU·RAM·디스크·NVIDIA GPU 상태와 로컬 AI 사용 가능 여부 |
| `model_control.py`, `ai_transport.py` | 역할별 모델 정책·선택 저장, API/Ollama 요청과 GPU offload 검사 |
| `model_api.py` | 모델·OCR·색인 작업 API와 지속 작업 기록, OCR 원문 제공 |
| `version_store.py` | 데이터셋 catalog·스냅샷, DB 버전 registry·선택·호환성 검사 |
| `performance.py` | 단계 경과 시간·프로세스 CPU/RSS와 요청 usage 기록 |
| `ocr_local.py` | Paddle GPU / Tesseract CPU의 고정 페이지 비교와 결과 캐시 |
| `serve_models.py` | GPU별 Ollama 실행과 vLLM 실행 계획 |
| `build_vectordb.py` | 데이터셋·색인 생성, 검증과 성능 기록 CLI |
| `app.py`, `static/` | 웹 UI, 수집 작업 API, 서버 시작·종료(lifespan). 질의응답·RAG 설정·도표·색인 상태는 `ask_api.py`, 계정은 `auth_api.py`, 대화 기록·내 기록은 `history_api.py`, 평가셋·후보는 `eval_api.py`, 장비·모델·VectorDB는 `model_api.py`, 운영 감시는 `monitoring_api.py` |
| `security.py` | 요청한 주체(`principal`), 로그인·역할·출처 판정 미들웨어, 믿을 수 있는 접속 주소(`client_address`), 쓰기 경로·크롤 URL·LLM 엔드포인트 검증 |
| `accounts.py` | 계정·세션·감사 기록 저장소(`data/users.db`), 비밀번호 해시, 로그인 실패 제한, 명령줄 |
| `chat_history.py`, `eval_cases.py`, `eval_candidates.py` | 대화 기록(질문자 평가와 관리자 검수 분리), 평가 항목·실행·채점, 평가 후보(로컬 모델 생성·1차 검토·사람 확정). 모두 `data/chat-history.db` |
| `sqlite_init.py` | SQLite 저장소의 첫 연결 준비(한 번, 한 스레드, WAL 전환이 잠금에 걸리면 재시도) |
| `monitoring.py` | 5분 점검(질문 지표·디스크·GPU·서비스·백업·설정 예산), 경보와 기록(`data/monitoring/`) |
| `scripts/backup.py`, `scripts/systemd.sh`, `scripts/check.sh` | 백업·검증·복원, systemd 사용자 서비스·타이머 설치, 린트·테스트·브라우저 테스트 점검 |
| `models.py` | 설정 기본값, `.env`의 `LLM_API_KEY` 읽기 |

생성물 폴더(`data/`, `dataset/`, `vectordb/`, `eval/`)와 `.env`는 git에 올리지 않는다.

## API 구성의 사용 모델 (Furiosa 엔드포인트, OpenAI 호환 API)

현재 로컬 기본 구성은 Qwen3-14B / Qwen3-VL-8B-Instruct / Qwen3-Embedding-4B다.
아래는 API 구성의 모델 목록이며 웹 선택이 각 역할에 우선 적용된다.

| 역할 | 모델 | 비고 |
|---|---|---|
| 임베딩 | `furiosa-ai/Qwen3-Embedding-8B` | 4,096차원. 질문에는 instruction 접두어를 붙인다 |
| 리랭커 | `furiosa-ai/Qwen3-Reranker-8B` (API) 또는 `Qwen/Qwen3-Reranker-0.6B` (로컬), 끌 수 있음 | `/v1/rerank`. API는 한 요청에 여러 문서를 넣으면 서버가 순차 처리하므로 문서 1개씩 병렬 요청, 로컬은 한 요청에 묶어 보냄. 선택은 [model-control.md](model-control.md#리랭킹) |
| 답변(기본) | `furiosa-ai/EXAONE-4.0-32B-FP8` | 생성 약 1초 |
| 답변(추이 질문) | `furiosa-ai/gpt-oss-120b` | "변화·추이·역대" 질문. 생성 약 10초 |
| VLM(도표·표·OCR·도표 근거 답변) | `furiosa-ai/Qwen3-VL-32B-Instruct` | |

## 주요 설계 결정과 근거

### 문서 선별·청킹 (`dataset_builder.py`)
- **'전체' 파일이 있으면 그것만 쓰고 본문·부록 파일은 제외, 영문본 제외.** 전체/본문/부록으로 나뉜 백서(2014~2022)는 '전체'가 본문과 부록을 모두 담는다. 함께 넣으면 중복이므로(세 파일을 다 넣던 방식은 2022 백서에서 청크의 43%가 중복) 하나만 쓴다. '전체'가 없는 문서는 본문·부록 파일을 각각 넣는다.
- **합본 안의 부록은 따로 분석.** 부록은 본문보다 작은 글자(2022 백서: 본문 10.2pt, 부록 7.4pt)로 짜여 있어, 파일 하나의 본문 글자 크기로 보면 부록 글이 도표 라벨로 잘못 분류된다(2022 백서에서 글 10% 누락). '전체' 파일은 글자 크기가 바뀌는 쪽을 찾아(`appendix_start`) 앞뒤 구간의 글자 크기·폰트·머리말을 따로 잡는다.
- **조각난 표 병합.** 괘선 없는 행('동결' 등)에서 표 영역이 끊기면 조각마다 첫 열(연도)을 놓친다(2022 백서 부록 병사 봉급표가 8조각). 가로로 겹치고 사이에 표 글자 크기의 행만 있는 위아래 영역은 한 표로 합쳐 행을 다시 읽는다(`merge_table_boxes`). 사이에 제목·캡션이 있으면 합치지 않는다.
- **VLM 결과 재사용.** `figure_id`에는 파일 이름과 쪽이 들어가 파일을 바꾸면 id가 달라진다. 같은 문서의 같은 도표(종류·캡션·글자가 같음)는 이전 설명과 이미지를 새 id로 복사해 쓴다(`vlm_reused`).
- **목차 기반 청킹.** 백서 PDF에는 책갈피가 없어 글자 크기·폰트로 장 > 절 > 항 제목을 찾는다(본문 크기 대비 +1.4pt 이상, 장은 `제N장`·`第N章`, 절은 `제N절`, 항은 `1.`). 각 청크에 `section_path`와 페이지 범위를 둔다.
- **청크 700자(최대 1,000).** 400/700/1,000자 비교에서 700이 페이지 기준 R@1이 가장 높았고 1,000은 확실히 나빴다.
- **임베딩 텍스트 앞 머리글** `[문서 판 | 장 > 절 > 항]`. 단일 문서 평가에선 차이가 없었으나 여러 판이 섞이면 출처 구분에 쓰이므로 유지(전체 데이터 재평가 필요).
- **줄바꿈 띄어쓰기**: PDF는 단어 중간에서 줄이 바뀐다. Kiwi 띄어쓰기 교정은 과분할해서 쓰지 않고, 앞줄 끝 글자(조사·어미)로 판단한다.
- **표**: `find_tables`로 영역만 찾고 셀 값은 PDF 글자를 행 단위로 묶어 쓴다. 표 추출기의 병합 셀 처리가 값을 잘못 복사했기 때문.
- **캡션 판별**: `[도표 1-5]와 같다`처럼 뒤에 조사가 오면 본문 속 참조로 본다.

### 도표·표 VLM (`figure_enricher.py`)
- 잘라낸 영역의 **PDF 글자 전체를 프롬프트에 넣는다.** 넣기 전에는 '스커드'→'스키드', '11군단'→'1군단' 같은 오독과 막대 높이 추정값이 있었다.
- **명칭 교정은 이름처럼 생긴 단어만**(하이픈·영문·숫자 포함, 또는 5자 이상 고유명사). 일반 낱말까지 고치면 '양국의→미국의' 같은 부작용이 생겼다.
- **표 전용 프롬프트**: 2단 머리행은 `상위열-하위열`로 합치고, 출력은 JSON 대신 `TITLE/DESCRIPTION/TABLE` 구분자(긴 표가 JSON에서 잘리는 문제).
- **복잡한 표만 처리**: 숫자 칸 35% 이상 + 4열 이상(`is_complex_table`). 2022 백서에서 VLM이 도움된 표 21개 중 17개를 고르면서 처리량은 17%.
- **도표는 캡션 있는 것만**(`--captioned-figures`). 캡션 없는 사진·장식 그림은 검색 가치가 낮다.
- 병합 단계에서 빈 행 반복 제거, 캡션 없는 표는 VLM 제목 대신 문서 장절 제목 사용(VLM이 병사 봉급 표 조각을 '국방비 동결 기준금액'으로 부른 사례).

### OCR (`ocr_scanned.py`, `OcrDoc`)
- 대상: 글자 30자 미만 페이지가 절반 이상인 파일(1967~2006 백서 등 19개, 4,978쪽).
- Markdown 출력(`#` 장, `##` 절, `###` 소제목, 표, `[그림: …]`)을 PDF와 같은 블록 구조로 바꾼다.
- 후처리: 국한문 혼용 문서의 일본어 조사 오류(`の→의`, `が→가`), 목차 점선·단어 반복 루프·상자 그림 문자 제거, 여러 쪽 반복 제목(머리말) 제거, 목차 줄 제목 처리 방지.
- OCR 청크에는 `"ocr": true` 표시.

### 검색 (`rag_index.py`)
- 벡터 40 + BM25 40 → RRF 결합 → 상위 20개 리랭킹. 리랭커가 R@1을 0.747 → 0.873으로 가장 크게 올렸다.
- **판(연도) 필터**는 "2020년 국방백서"처럼 판을 지정할 때만 적용한다. "1999년 국방비"의 1999는 내용 연도라 필터하지 않는다.
- 연도 지정이 없으면 같은 점수대에서 최신판 우선(연도 차이 × 0.03 감점). 리랭커를 켠 지금은 관련도(0~1)가 먼저이고 연도는 같은 점수대에서 순서를 정한다.
  - 리랭커를 쓰지 않으면 RRF 점수(약 0.016~0.033) 폭보다 1년 감점(0.03)이 커서, 사실상 후보 안에서 연도순이 된다.
- '변화·추이·역대' 같은 추이 질문도 최신판 우선으로 고른다(문서당 근거 수 제한). 근거는 최신판부터 번호를 매기고([1]이 가장 최근 판), 지시문도 여러 연도의 자료는 최신 자료부터 제시하게 한다. 근거 수가 모자라면 오래된 판부터 빠진다.
- Qdrant 로컬 모드는 한 프로세스만 같은 DB 폴더를 열 수 있다.
  CLI로 사용 중인 DB를 갱신하려면 웹 서버를 먼저 중지한다.
  웹의 새 버전 생성은 별도 폴더에 색인하므로 현재 사용 DB를 보존한다.

### 답변 (`rag_answer.py`)
- 근거 1위가 도표이거나 상위 3개 안에 리랭커 0.95 이상 도표가 있으면 **Qwen3-VL이 원본 도표 이미지를 다시 보고** 답한다(미리 만든 설명의 관계 오류 보정). 무관한 도표도 0.8대 점수를 받아 0.95 기준을 둔다.
- 수치·명칭은 '(원본 글자)'(PDF 추출 글자)를, 관계·배치는 이미지를 따르도록 지시.
- **추이 질문**("변해왔나·추이·역대·연도별…")은 후보 20개에서 문서당 최대 2개씩 골라 여러 판을 근거로 쓰고, gpt-oss가 답한다. EXAONE은 '전차와 장갑차 6,900여 대'를 전차 수로 옮기는 오류가 있었다.
- **근거에 없는 수치 표시**: 답변의 '숫자+단위'를 근거 원문(제목·장절 포함)과 대조해 없는 것을 `unverified`로 돌려주고 UI에 "확인 필요"로 표시. '1군단'이 '11군단'에 포함되지 않도록 숫자 경계를 지키고, 표 셀의 단위 없는 숫자(3자리 이상)는 숫자만으로 인정.

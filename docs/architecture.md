# 구조와 설계

## 데이터 흐름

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
vectordb/qdrant, vectordb/bm25.pkl
  │  rag_answer.py       하이브리드 검색 → Qwen3-Reranker → 답변 생성(EXAONE / gpt-oss / Qwen3-VL)
  ▼
app.py  /api/ask, /api/figures/<id>, /api/rag/status  →  static/ (질의응답 탭)
```

수집(`data/runs`)과 데이터셋 생성은 분리돼 있다. 데이터셋은 모든 작업 폴더를 모아 만들기 때문에 청킹 방식을 바꿔도 다시 수집할 필요가 없다.

## 파일별 역할

| 파일 | 역할 |
|---|---|
| `crawler.py` | 분류별 수집. 목록 카드가 `javascript:jf_artclView(...)` 폼 제출 방식이라 클릭으로 들어가고 뒤로가기로 복귀. 이전 작업에서 받은 문서는 건너뜀 |
| `storage.py` | 문서 저장, `documents.csv/jsonl`, 완료 이력(`load_completed_urls_in_runs`) |
| `dataset_builder.py` | 문서 선별, PDF 레이아웃 분석(`PdfAnalyzer`), OCR Markdown 분석(`OcrDoc`), 목차 기반 청킹, VLM 결과 병합 |
| `ocr_scanned.py` | 스캔 페이지 OCR. 페이지별 캐시라 중단 후 이어서 실행 가능 |
| `figure_enricher.py` | 도표·표 VLM 처리(영역 자르기, 프롬프트, 명칭 오독 교정, 수치 검증, 표 누락률) |
| `rag_index.py` | 임베딩·색인 생성(바뀐 청크만 재계산), `Retriever`(하이브리드 검색 + 리랭킹) |
| `rag_answer.py` | `AnswerEngine`: 근거 구성, 모델 선택, 답변 생성, 근거에 없는 수치 표시 |
| `rag_eval.py` | 질문 세트 생성, 설정별 recall@k/MRR 비교 |
| `app.py`, `static/` | 웹 UI(문서 수집 탭, 질의응답 탭)와 API |
| `models.py` | 설정 기본값, `.env`의 `LLM_API_KEY` 읽기 |

생성물 폴더(`data/`, `dataset/`, `vectordb/`, `eval/`)와 `.env`는 git에 올리지 않는다.

## 사용 모델 (Furiosa 엔드포인트, OpenAI 호환 API)

| 역할 | 모델 | 비고 |
|---|---|---|
| 임베딩 | `furiosa-ai/Qwen3-Embedding-8B` | 4,096차원. 질문에는 instruction 접두어를 붙인다 |
| 리랭커 | `furiosa-ai/Qwen3-Reranker-8B` | `/v1/rerank`. 한 요청에 여러 문서를 넣으면 서버가 순차 처리하므로 문서 1개씩 병렬 요청 |
| 답변(기본) | `furiosa-ai/EXAONE-4.0-32B-FP8` | 생성 약 1초 |
| 답변(추이 질문) | `furiosa-ai/gpt-oss-120b` | "변화·추이·역대" 질문. 생성 약 10초 |
| VLM(도표·표·OCR·도표 근거 답변) | `furiosa-ai/Qwen3-VL-32B-Instruct` | |

## 주요 설계 결정과 근거

### 문서 선별·청킹 (`dataset_builder.py`)
- **본문/부록이 있으면 '전체' 파일 제외, 영문본 제외.** 기존 방식은 2022 백서에서 청크의 43%가 중복이었다.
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
- 연도 지정이 없으면 같은 점수대에서 최신판 우선(연도 차이 × 0.03 감점).
- Qdrant 로컬 모드는 한 프로세스만 폴더를 열 수 있다. 웹 서버 실행 중에는 `rag_index.py`를 함께 실행할 수 없다.

### 답변 (`rag_answer.py`)
- 근거 1위가 도표이거나 상위 3개 안에 리랭커 0.95 이상 도표가 있으면 **Qwen3-VL이 원본 도표 이미지를 다시 보고** 답한다(미리 만든 설명의 관계 오류 보정). 무관한 도표도 0.8대 점수를 받아 0.95 기준을 둔다.
- 수치·명칭은 '(원본 글자)'(PDF 추출 글자)를, 관계·배치는 이미지를 따르도록 지시.
- **추이 질문**("변해왔나·추이·역대·연도별…")은 후보 20개에서 문서당 최대 2개씩 골라 여러 판을 근거로 쓰고, gpt-oss가 답한다. EXAONE은 '전차와 장갑차 6,900여 대'를 전차 수로 옮기는 오류가 있었다.
- **근거에 없는 수치 표시**: 답변의 '숫자+단위'를 근거 원문(제목·장절 포함)과 대조해 없는 것을 `unverified`로 돌려주고 UI에 "확인 필요"로 표시. '1군단'이 '11군단'에 포함되지 않도록 숫자 경계를 지키고, 표 셀의 단위 없는 숫자(3자리 이상)는 숫자만으로 인정.

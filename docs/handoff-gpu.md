# GPU 장비로 옮겨 이어가기

## 1. 옮길 것

코드는 git(`futurianh1k/getmildocsandmakevectordb`)에 있다. 생성물은 git에 없으므로 직접 복사한다.

| 폴더 | 크기 | 필요 여부 |
|---|---|---|
| `data/runs/` | 6.0GB | **필수.** 수집 원본 PDF. 없으면 다시 수집(약 2시간) |
| `dataset/ocr/` | (dataset 207MB에 포함) | **필수.** OCR 3,391쪽 결과. 다시 만들려면 약 19시간 |
| `dataset/vlm/`, `dataset/figures/` | (dataset에 포함) | **필수.** VLM 1,135개 결과와 도표 이미지. 다시 만들려면 약 10시간 |
| `vectordb/` | 639MB | 선택. 어차피 OCR 반영 후 갱신해야 함. 복사하면 바뀐 청크만 다시 임베딩 |
| `eval/` | 245MB | 선택. 평가 질문(`eval/qa.jsonl`)과 결과. `qa.jsonl`은 복사 권장 |
| `.env` | | **필수.** `LLM_API_KEY`. 키는 git에 없다(`.env.example` 참고) |

`dataset/vlm/*.json` 안의 `image_path`는 이 PC의 절대 경로(`C:\Users\he1fu\...`)다. 경로가 바뀌면 답변 시 도표 이미지를 못 찾는다.
→ 옮긴 뒤 아래 한 줄로 고치거나, 코드에서 `dataset/figures/<figure_id>.png`로 다시 계산하게 바꾼다(권장, 할 일 목록 참고).

```bash
# 프로젝트 폴더에서 실행. Linux에서도 동작하도록 figure_id로 경로를 다시 만든다.
python -c "import json,glob,pathlib;[pathlib.Path(p).write_text(json.dumps({**(d:=json.load(open(p,encoding='utf-8'))),'image_path':str(pathlib.Path('dataset/figures',d['figure_id']+'.png').resolve())},ensure_ascii=False,indent=2),encoding='utf-8') for p in glob.glob('dataset/vlm/*.json')]"
```

## 2. 환경

개발 PC: Windows 11, conda `edu` 환경(Python 3.12).

```bash
conda create -n mndrag python=3.12 -y && conda activate mndrag
pip install -r requirements.txt
python -m playwright install chromium        # 수집할 때만
```

검증된 버전: fastapi 0.142.2, uvicorn 0.40.0, playwright 1.63.0, pypdf 6.19.0, httpx 0.28.1, pymupdf 1.28.2, kiwipiepy 0.24.0, rank-bm25 0.2.2, qdrant-client 1.19.1.

## 3. 파이프라인 실행 순서

```bash
# (수집이 필요하면) 웹 UI '문서 수집' 탭, 또는 crawler.run_crawl 직접 호출
python ocr_scanned.py --concurrency 8                       # 스캔 페이지 OCR (이어서 실행)
python dataset_builder.py                                    # 데이터셋 (OCR 결과 반영)
python figure_enricher.py --tables --captioned-figures      # 새로 생긴 도표·복잡한 표만 VLM
python dataset_builder.py                                    # VLM 결과 반영
python rag_index.py build                                    # 바뀐 청크만 임베딩
python app.py                                                # 웹 UI
```

평가: `python rag_eval.py gen` → `python rag_eval.py variants` → `python rag_eval.py run` (현재 `--title "2022년 국방백서"` 기준으로 작성돼 있음).

## 4. GPU로 빨라질 수 있는 부분

현재 병목은 모두 **Furiosa 엔드포인트 처리량**이다. GPU 장비에서 모델을 직접 띄우면 크게 줄일 수 있다.

| 병목 | 현재 | GPU에서의 선택지 |
|---|---|---|
| OCR (남은 1,587쪽) | 분당 3쪽 → 약 9시간 | Qwen3-VL을 vLLM으로 직접 서빙해 동시 처리. 또는 문서 OCR 전용 모델 검토 |
| 표·도표 VLM | 표당 30~50초 | 위와 같은 서버 공유 |
| 임베딩 | 초당 2.8개 | Qwen3-Embedding-8B 로컬 서빙(또는 sentence-transformers) |
| 리랭킹 | 질문당 약 6초 | Qwen3-Reranker 로컬 서빙, 상위 20 → 10개로 줄이기 |

코드는 OpenAI 호환 API를 쓰므로 `.env`에 `LLM_ENDPOINT=http://localhost:8000/v1`처럼 바꾸면 된다. 모델 이름은 `rag_index.py`(`EMBED_MODEL`, `RERANK_MODEL`), `rag_answer.py`(`TEXT_MODEL`, `TREND_MODEL`, `VLM_MODEL`), `figure_enricher.py`·`ocr_scanned.py`(`VLM_MODEL`)에 상수로 있다. 로컬 서빙 시 모델 이름을 맞추거나 상수를 환경변수로 빼야 한다.

리랭커는 서버가 한 요청의 여러 문서를 순차 처리해 문서 1개씩 병렬로 보내고 있다(`FuriosaClient.rerank`). 로컬 서버가 배치를 제대로 처리하면 한 요청에 묶는 편이 낫다.

## 5. 이어서 할 일 (우선순위 순)

1. **OCR 마무리 → 데이터셋 재생성 → 색인 갱신.** 1967·1968·1988·1989·1990 백서가 아직 OCR 전이다.
2. **도표 이미지 경로를 상대 경로로.** `image_path`를 `dataset/figures/<figure_id>.png`에서 계산하도록 바꿔 장비 이동에 안전하게.
3. **전체 데이터로 재평가.** 여러 판이 섞인 상태에서 머리글·연도 처리·추이 질문을 다시 검증. 실제 사용자 질문 20~30개를 따로 만들 것.
4. **모델 이름·엔드포인트 설정 분리**(환경변수). 로컬 GPU 서빙과 Furiosa를 바꿔 쓰기 쉽게.
5. **Qdrant 서버 모드**(Docker). 로컬 모드는 1개 프로세스만 접근 가능하고 2만 건 이상에서 느리다고 경고한다. 현재 15,375건.
6. **조각난 표 페이지 처리.** 한 페이지에 표 조각이 여러 개면 페이지 전체를 VLM으로 한 번에 처리.
7. **EBOOK 전용 문서 26건.** 뷰어 페이지를 이미지로 캡처해 OCR.
8. **짧은 청크(150자 미만 13%) 원인 조사**, 리랭킹 후보 수(20→10) 조정 실험.

## 6. 참고

- 커밋 이력: `6d334e4` 수집기 → `92035d7` RAG 파이프라인 → `2d45e18` 표 VLM → 이 문서와 함께 커밋된 OCR·전체 확대 작업.
- 웹 서버(`app.py`)와 `rag_index.py`는 같은 `vectordb/`를 동시에 열 수 없다(Qdrant 로컬 모드).
- Furiosa 엔드포인트 사용 가능 모델: EXAONE-4.0-32B-FP8, K-EXAONE-236B-A23B, Qwen3-32B-FP8, Qwen3-Embedding-8B, Qwen3-Reranker-8B, Qwen3-VL-32B-Instruct, gpt-oss-120b.

# GPU 장비로 옮겨 이어가기

2026-10-11 현재 구성과 누적 작업은 [통합 작업 내역](work-log-20261011.md)에 있다.
웹 UI는 **질의응답 / 문서 수집 / 장비·모델 / OCR 실험 / VectorDB 관리**의 5개 탭이다.
기본 로컬 모델은 Qwen3-14B LLM, Qwen3-VL-8B-Instruct, Qwen3-Embedding-4B이며
Ollama CUDA 런타임을 사용한다.
GPU 없는 장비의 API 전용 정책과 최신 실행 방법은 [model-control.md](model-control.md)를 따른다.
아래 Transformers 8B/0.6B 구성은 이전 검증 기록이다.

OCR용 목표 장비는 **RTX 4090 두 장**이다. 우선 GPU마다 독립된 OCR 서버를 띄우고,
한 OCR 프로세스가 두 서버에 페이지를 배분한다. 아래 설정은 실행 시작점이며,
현재 머신에서 PaddleOCR·Tesseract와 Qwen3-VL-8B의 동일 9쪽을 실제 비교했다.
Qwen3-8B 답변과 0.6B 임베딩도 검증했다. 검증된 Transformers 실행 구성은
[on-premise.md](on-premise.md), 실제 시간·토큰·VRAM은
[performance-20261010.md](performance-20261010.md)에 있다. 아래 vLLM 두 서버 예시는 아직 미실행이다.

## 1. 옮길 것

코드는 git(`futurianh1k/getmildocsandmakevectordb`)에 있다. 생성물은 git에 없으므로 직접 복사한다.
아래 크기·재실행 시간은 초기 인계 시점의 기록이다. 현재는 DB와 수집 루트가 추가됐으며
작업 이력·버전 registry·스냅샷도 [최신 보존 목록](work-log-20261011.md#보존-대상과-남은-작업)에 따라 함께 복사한다.

| 폴더 | 크기 | 필요 여부 |
|---|---|---|
| `data/runs/` | 6.0GB | **필수.** 수집 원본 PDF. 없으면 다시 수집(약 2시간) |
| `dataset/ocr/` | (dataset 207MB에 포함) | **필수.** OCR 3,391쪽 결과. 다시 만들려면 약 19시간 |
| `dataset/vlm/`, `dataset/figures/` | (dataset에 포함) | **필수.** VLM 1,135개 결과와 도표 이미지. 다시 만들려면 약 10시간 |
| `vectordb/` | 639MB | 선택. 어차피 OCR 반영 후 갱신해야 함. 복사하면 바뀐 청크만 다시 임베딩 |
| `eval/` | 245MB | 선택. 평가 질문(`eval/qa.jsonl`)과 결과. `qa.jsonl`은 복사 권장 |
| `.env` | | **필수.** `LLM_API_KEY`. 키는 git에 없다(`.env.example` 참고) |

`data/runs/*/documents.jsonl`(및 각 문서의 `metadata.json`) 안의 첨부 경로(`local_path`,
`converted_pdf_path`, `original_text_path`, `rag_chunks_path`)는 이제 작업 폴더 기준 **상대경로**로
저장된다. Linux에서 생성한 상대경로는 `data/runs/`를 통째로 옮기면 그대로 찾아지고,
옮기기 전에 이미 Windows 절대경로
(`C:\Users\...`)로 저장된 예전 레코드도 `storage.resolve_job_path`가 작업 폴더 이름 뒤쪽 구조를
맞춰 복구한다(`tests/test_core.py`의 `test_resolve_job_path_*`가 이 호환성을 검증한다). 손으로
경로를 고칠 필요는 없다. 단, **새 Windows 상대경로의 백슬래시를 Linux에서 정규화하지 않는
문제는 2026-10-10에 수정했고 회귀 테스트를 추가**했다.

`dataset/vlm/*.json` 안의 `image_path`는 예전 PC의 절대 경로일 수 있다.
2026-10-10부터 데이터셋 빌드가 현재 `dataset/figures/<figure_id>.png`를 찾아 청크 경로를 보정한다.
원본 VLM 캐시를 손으로 수정하지 않아도 된다. 생성 청크에는 현재 머신의 절대 경로를 기록하므로,
다른 머신으로 옮긴 뒤 데이터셋과 색인 payload를 다시 빌드한다. 앱에서는 새 청크 디렉터리와
이미지 캐시 디렉터리를 `RAG_DATASET_DIR`, `RAG_FIGURES_DIR`로 나눈다.

## 2. 환경

Linux(Rocky/Ubuntu)에서는 아래 한 줄로 끝난다. 자세한 내용은 [environment-linux.md](environment-linux.md).

```bash
./scripts/setup-linux.sh     # OS 패키지 + venv(3.11+) + Playwright Chromium + 검증
./scripts/run.sh             # http://127.0.0.1:8000
```

Docker: `./scripts/docker.sh up -d app` (Ubuntu 26.04) / `--profile rocky up -d app-rocky` (Rocky 9).

기존 개발 PC: Windows 11, conda `edu` 환경(Python 3.12).

```bash
conda create -n mndrag python=3.12 -y && conda activate mndrag
pip install -r requirements.txt
python -m playwright install chromium        # 수집할 때만
```

검증된 버전은 `requirements.txt`에 고정해 뒀다: fastapi 0.142.2, uvicorn 0.40.0,
playwright 1.63.0, pypdf 6.19.0, httpx 0.28.1, python-docx 1.1.2, pymupdf 1.28.2,
kiwipiepy 0.24.0, rank-bm25 0.2.2, qdrant-client 1.19.1.
Rocky Linux 8.10(Python 3.12.13), Ubuntu 26.04(Python 3.14.4), Rocky 9.8(Python 3.12.15)에서 확인했다.

## 3. 파이프라인 실행 순서

```bash
# (수집이 필요하면) 웹 UI '문서 수집' 탭, 또는 crawler.run_crawl 직접 호출
python ocr_scanned.py --concurrency 2                       # 4절의 OCR_ENDPOINTS/OCR_MODEL 설정 후 두 GPU로 재개
python dataset_builder.py                                    # 데이터셋 (OCR 결과 반영)
python figure_enricher.py --tables --captioned-figures      # 새로 생긴 도표·복잡한 표만 VLM
python dataset_builder.py                                    # VLM 결과 반영
python rag_index.py build                                    # 바뀐 청크만 임베딩
./scripts/run.sh                                             # 웹 UI
```

평가: `python rag_eval.py gen` → `python rag_eval.py variants` → `python rag_eval.py run` (현재 `--title "2022년 국방백서"` 기준으로 작성돼 있음).

## 4. GPU로 빨라질 수 있는 부분

기존 OCR 병목은 **Furiosa 엔드포인트 처리량**이다. OCR은 로컬 2×4090으로 옮기고,
표·도표 VLM, 임베딩, 리랭킹, 답변 모델은 각각 필요에 따라 따로 옮긴다.

| 병목 | 현재 | GPU에서의 선택지 |
|---|---|---|
| OCR (기록상 남은 1,587쪽) | 분당 3쪽 → 약 9시간 | GPU당 Qwen3-VL-8B-Instruct 서버 1개, 페이지를 나눠 처리 |
| 표·도표 VLM | 표당 30~50초 | OCR 품질·VRAM 확인 후 별도 검토 |
| 임베딩 | 초당 2.8개 | Qwen3-Embedding-8B 로컬 서빙(또는 sentence-transformers) |
| 리랭킹 | 질문당 약 6초 | Qwen3-Reranker 로컬 서빙, 상위 20 → 10개로 줄이기 |

### 4.1. 두 4090의 OCR 구성

4090은 **각각 24GB VRAM**이며 **NVLink를 지원하지 않는다**
([NVIDIA 사양](https://www.nvidia.com/en-us/geforce/graphics-cards/40-series/rtx-4090/)).
두 카드의 메모리가 자동으로 합쳐지는 것은 아니다. 기존 32B 모델은 BF16 가중치만 대략
64GB 이상이므로 이 구성에서 그대로 쓰기 어렵다. 8B 모델을 GPU마다 하나씩 띄우는 구성을
처리량 비교의 시작점으로 삼는다. 8B의 실제 메모리에는 vision encoder, KV cache, 활성값도
포함되므로 24GB에서의 실행 가능 여부와 처리량은 아래 제한 설정으로 확인한다.

시작 모델: [Qwen/Qwen3-VL-8B-Instruct](https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct).
기존 Markdown 프롬프트와 페이지별 캐시를 유지할 수 있다. 1960년대 국한문 혼용 문서,
작은 글씨, 표의 수치는 기존 32B 결과 및 원본과 비교한 뒤 전체 실행으로 넘어간다.

```text
GPU 0 → vLLM :8100 → Qwen3-VL-8B-Instruct
GPU 1 → vLLM :8101 → Qwen3-VL-8B-Instruct
                  ↑
ocr_scanned.py 한 프로세스 → 다음 미완료 페이지를 사용 가능한 worker에 배분
                  ↓
dataset/ocr/<파일해시>/pNNNN.md + pNNNN.json
```

앱 `.venv`와 **별도의 모델 서빙 환경**을 만든다. 드라이버 설치는 이 명령에 포함되지 않는다.
먼저 `nvidia-smi`에서 두 카드가 보이는지 확인한다. vLLM 설치 요건은
[공식 Qwen3-VL 가이드](https://docs.vllm.ai/projects/recipes/en/stable/Qwen/Qwen3-VL.html)를 따른다.

```bash
nvidia-smi --query-gpu=index,name,memory.total --format=csv
python3.12 -m venv "$HOME/venvs/mndrag-ocr"
source "$HOME/venvs/mndrag-ocr/bin/activate"
python -m pip install --upgrade pip
python -m pip install 'vllm>=0.11.0'
```

각 서버를 별도 터미널에서 실행한다. 두 터미널 모두 위 모델 서빙 환경을 활성화한다.
첫 실행은 모델 다운로드가 필요하다. 다음 인자는 24GB용 보수적인 시작 설정이며,
검증된 GPU 설정으로 기록한 것은 아니다.

```bash
# 터미널 1 — GPU 0
CUDA_VISIBLE_DEVICES=0 vllm serve Qwen/Qwen3-VL-8B-Instruct \
  --host 127.0.0.1 --port 8100 --tensor-parallel-size 1 \
  --dtype bfloat16 --gpu-memory-utilization 0.90 \
  --max-model-len 12288 --max-num-seqs 1 --enforce-eager \
  --limit-mm-per-prompt '{"image":1,"video":0}' \
  --mm-processor-kwargs '{"size":{"longest_edge":2508800,"shortest_edge":65536}}'

# 터미널 2 — GPU 1
CUDA_VISIBLE_DEVICES=1 vllm serve Qwen/Qwen3-VL-8B-Instruct \
  --host 127.0.0.1 --port 8101 --tensor-parallel-size 1 \
  --dtype bfloat16 --gpu-memory-utilization 0.90 \
  --max-model-len 12288 --max-num-seqs 1 --enforce-eager \
  --limit-mm-per-prompt '{"image":1,"video":0}' \
  --mm-processor-kwargs '{"size":{"longest_edge":2508800,"shortest_edge":65536}}'
```

`size.longest_edge`는 이 processor에서 **최대 픽셀 면적**이다. 여기서는 약 2.5MP로
제한했다. 기본 150 DPI의 A4 페이지를 기준으로 한 시작점이며, 큰 판형은 축소될 수 있다.
작은 글자 품질을 높이려고 DPI를 늘리면 서버의 픽셀 상한도 함께 검토한다.
([모델 processor 설정](https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct/blob/main/preprocessor_config.json),
[Transformers processor 구현](https://github.com/huggingface/transformers/blob/main/src/transformers/models/qwen2_vl/image_processing_qwen2_vl.py),
[vLLM 서빙 인자](https://docs.vllm.ai/en/latest/cli/serve/))

### 4.2. OCR만 로컬 서버로 연결

프로젝트 `.env`에 다음 값을 넣는다. `LLM_ENDPOINT`를 바꾸지 않아도 된다.

```dotenv
OCR_ENDPOINTS=http://127.0.0.1:8100/v1,http://127.0.0.1:8101/v1
OCR_MODEL=Qwen/Qwen3-VL-8B-Instruct
OCR_API_KEY=
```

기존 OCR 설정을 생략하면 Furiosa endpoint/model로 실행된다. 로컬 서버에는 기본
`LLM_API_KEY`를 자동으로 보내지 않는다. 인증을 켠 서버에는 `OCR_API_KEY`를 지정한다.
OCR 클라이언트는 앱 `.venv/bin/python`으로 실행한다.

```bash
# 기존 캐시를 건드리지 않고 1967 백서 20쪽을 별도 폴더에 OCR한다.
.venv/bin/python ocr_scanned.py --files 1967 --limit 20 \
  --out dataset/ocr-benchmark-2gpu --concurrency 2

# 품질 확인 후 전체 미완료 페이지 재개. 기존 pNNNN.md는 건너뛴다.
.venv/bin/python ocr_scanned.py --concurrency 2
```

`.env` 대신 CLI에서도 `--endpoint`를 서버마다 반복하고 `--model`을 지정할 수 있다.
`--concurrency`는 **두 서버를 합친 worker 수**다. 2로 시작하면 서버당 한 페이지씩 보낸다.
각 worker는 완료 후 공유 작업 목록에서 다음 페이지를 가져간다. 캐시 폴더 하나에 대해
OCR 클라이언트 두 프로세스를 동시에 실행하지 않는다.

새 페이지는 `pNNNN.json`에 실제 모델/endpoint/DPI/출력 토큰 상한을 기록한다. 기존
`meta.json`과 완료 페이지는 재개 시 덮어쓰지 않으므로 예전 32B 결과와 새 8B 결과를
함께 유지할 수 있다. 출력이 토큰 상한으로 잘린 페이지는 완료 캐시에 넣지 않는다.

서버가 둘 다 준비된 뒤 **동일한 페이지 집합**으로 1 GPU와 2 GPU를 비교한다. 1 GPU 비교는
`--endpoint http://127.0.0.1:8100/v1 --concurrency 1 --out dataset/ocr-benchmark-1gpu`를 쓰고,
위 2 GPU 샘플과 같은 `--files`/`--limit`를 준다. 재측정은 새 `--out` 경로를 사용해야
기존 결과를 건너뛰지 않는다. 처음 20쪽으로 품질을 보고, 이후 100쪽 이상으로 처리량을 측정한다.
기록할 값은 분당 페이지 수, 실패/잘림 수, GPU별 최대 VRAM, 한자·수치·표 셀 오류다.
기록상 남은 1,587쪽의 예상 시간은 `1587 / 실측 분당 페이지 수` 분으로 계산한다.

OOM이면 이미지 상한·context 길이를 검토하거나 더 작은 모델을 비교한다. 여유가 확인되면
`--enforce-eager` 제거 및 서버 `--max-num-seqs 2` + 클라이언트 `--concurrency 4`를 실험한다.
픽셀 상한이나 모델 변경은 반드시 OCR 품질도 함께 비교한다.

2026-10-10 현재 원본 이동과 실제 GPU 접근을 확인했다. 모델 서빙은 현재 550.120 드라이버에서
PyTorch 2.7.1+cu118 / Transformers 4.57.6으로 검증했으며, 위 vLLM 구성의 설치·속도는 미검증이다.

### 4.3. OCR 외 모델

2026-10-10부터 RAG 임베딩·리랭커·답변/VLM을 역할별 환경변수로 바꿀 수 있다.
`EMBED_ENDPOINT`/`EMBED_MODEL`, `CHAT_ENDPOINT`/`RAG_TEXT_MODEL`,
`VLM_ENDPOINT`/`RAG_VLM_MODEL`, `RERANK_ENDPOINT`/`RERANK_MODEL`을 사용한다.
실제 로컬 임베딩/LLM과 두 벡터DB 설정은 [on-premise.md](on-premise.md)를 참고한다.

리랭커는 서버가 한 요청의 여러 문서를 순차 처리해 문서 1개씩 병렬로 보내고 있다(`FuriosaClient.rerank`). 로컬 서버가 배치를 제대로 처리하면 한 요청에 묶는 편이 낫다.

## 5. 이어서 할 일 (우선순위 순)

> 2026-10-14 기준의 남은 일(평가 후보 확정, 관리자 설정 조정, 최신판 근거 확인, 푸시, 백업 디스크)은 [work-log-20261014.md](work-log-20261014.md#남은-일과-결정이-필요한-것)에 있다. 아래는 이전부터 이어지는 데이터·모델 작업이다.
> 4번(로컬 리랭커)은 2026-10-14에 켜서 운영 중이다.

1. **2×4090 OCR 품질·처리량 검증 → OCR 마무리 → 데이터셋 재생성 → 색인 갱신.** 1967·1968·1988·1989·1990 백서가 아직 OCR 전이다. 4절의 샘플 비교부터 시작한다.
2. **장비 이동 후 경로 재생성.** 현재 이미지 경로 재계산과 Windows 상대경로 정규화는 완료했다. 이동 후 데이터셋/색인 재빌드로 새 절대 경로를 반영한다.
3. **전체 데이터로 재평가.** 여러 판이 섞인 상태에서 머리글·연도 처리·추이 질문을 다시 검증. 실제 사용자 질문 20~30개를 따로 만들 것.
4. **로컬 리랭커 추가 검증.** 역할별 모델·엔드포인트 설정 분리는 완료했다. 로컬 기본 프로필은 리랭킹을 끄며 0.6B 리랭커는 미실행이다.
5. **Qdrant 서버 모드**(Docker). 로컬 모드는 1개 프로세스만 접근 가능하다. 새 데이터셋은 현재 19,048건이며 여러 worker로 운영할 때 서버 모드를 검토한다.
6. **조각난 표 페이지 처리.** 한 페이지에 표 조각이 여러 개면 페이지 전체를 VLM으로 한 번에 처리.
7. **EBOOK 전용 문서 26건.** 뷰어 페이지를 이미지로 캡처해 OCR.
8. **짧은 청크(150자 미만 13%) 원인 조사**, 리랭킹 후보 수(20→10) 조정 실험.

## 6. 참고

- 커밋 이력: `6d334e4` 수집기 → `92035d7` RAG 파이프라인 → `2d45e18` 표 VLM → 이 문서와 함께 커밋된 OCR·전체 확대 작업.
- 웹 서버(`app.py`)와 `rag_index.py`는 같은 `vectordb/`를 동시에 열 수 없다(Qdrant 로컬 모드).
- Furiosa 엔드포인트 사용 가능 모델: EXAONE-4.0-32B-FP8, K-EXAONE-236B-A23B, Qwen3-32B-FP8, Qwen3-Embedding-8B, Qwen3-Reranker-8B, Qwen3-VL-32B-Instruct, gpt-oss-120b.

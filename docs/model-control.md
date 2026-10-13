# 장비별 모델 운영과 웹 UI (2026-10-10)

웹 UI의 **장비·모델** 탭에서 CPU·RAM·디스크와 GPU별 사용률·VRAM·온도·전력을 확인한다.
LLM, VLM, 임베딩, OCR을 각각 선택하고 **변경 적용**을 누르면
`data/model-settings.json`에 저장된다. API 키는 `.env`에서 읽고 브라우저에 보내지 않는다.
질의응답과 수집 메타데이터 보강은 선택한 모델을 사용한다. 진행 중인 요청의 모델은 설정 변경으로 바뀌지 않는다.

## 확인한 장비와 기본 모델

| 항목 | 현재 서버 |
|---|---|
| CPU | Intel Xeon Silver 4316, 20코어 / 40스레드 |
| RAM | 503.5 GiB |
| GPU | RTX 4090 24,564 MiB × 2 |
| OS / 드라이버 | Rocky Linux 8.10 / NVIDIA 550.120 |
| Python / 런타임 | Python 3.12.13 / Ollama 0.40.2 CUDA 12 |

| 역할 | 현재 기본값 | GPU / 서버 |
|---|---|---|
| LLM | `qwen3:14b`, 14.8B, Q4_K_M | GPU 0 / 11436 |
| 임베딩 | `qwen3-embedding:4b`, 4.02B, Q4_K_M, 2,560차원 | GPU 0 / 11436 |
| VLM·OCR | `qwen3-vl:8b-instruct`, 8.77B, Q4_K_M | GPU 1 / 11437 |
| OCR 비교 | PaddleOCR 한국어 또는 중국어·한자 | GPU 1, 별도 `.venv-ocr` |

14B와 4B 임베딩을 동시에 완전히 GPU에 로딩했고, 8B VLM도 별도 GPU에 로딩했다.
Ollama `/api/ps`의 모델별 GPU 메모리는 context 8K에서 약 9.8 / 4.1 / 5.6 GiB였다.
이는 GPU 전체 `nvidia-smi` 사용량과 다르며, CUDA·vision encoder·다른 프로세스 메모리는 장비 카드에서 확인한다.
idle GPU 사용률이 낮은 것은 정상이다. 추론·색인 요청을 동시 처리할 때 사용률이 올라간다.

32B Q4 후보는 UI에 표시하지만 기본값으로 선택하지 않는다. 한 GPU의 24GB 안에서
가중치뿐 아니라 KV cache·이미지 처리 메모리가 필요하므로, 별도 서버·낮은 동시성으로 검증한 뒤 선택한다.
GPU 두 장의 VRAM을 48GB짜리 한 GPU로 취급하지 않는다.

## GPU 없는 장비와 실행 모드

- **자동**: 감지된 NVIDIA GPU와 VRAM에 맞는 로컬 기본 모델을 추천한다. GPU가 없거나 드라이버 조회가 실패하면 API만 선택한다.
- **API**: Furiosa 등 설정된 원격 API 모델만 사용한다. 로컬 모델을 선택할 수 없다.
- **온프레미스**: 모든 역할에 로컬 모델을 선택한다. API 전용 리랭커를 끈다. GPU가 없으면 실행을 거부한다.

GPU 없는 장비에서는 PaddleOCR·로컬 임베딩·LLM·VLM 실행을 막는다.
Ollama는 추론 전에 빈 요청으로 로딩하고 `/api/ps`의 GPU offload를 확인한다.
GPU 비중이 95% 미만이면 모델을 내리고 오류로 표시한다. CPU fallback이나 API 자동 우회는 하지 않는다.
자동 모드로 저장된 로컬 선택을 CPU 장비로 옮긴 경우에는 API 역할 기본값을 사용한다.
온프레미스 모드로 저장했다면 UI에서 API/자동 모드로 바꾼다.

GPU가 한 장이면 `text` Ollama 서버 하나를 모든 역할이 공유하고 한 번에 모델 하나를 로딩한다.
GPU 메모리가 작은 장비는 4B/8B 후보를 추천하며, 역할별 최소 VRAM에 못 미치면 자동 모드에서 해당 역할을 API로 둔다.
모델별 최소 VRAM은 계획용 추정값이다. 실제 로딩 검사와 작업 중 메모리 상태를 함께 확인한다.

## 설치와 실행

기존 `.venv`를 사용하며 처음 설치할 때는 `bash scripts/setup-linux.sh`를 실행한다.
Linux x86_64의 공식 Ollama CUDA 배포본을 프로젝트 내부에 설치한다.
CPU CLI만 복사하면 GPU 라이브러리가 없어 CPU로 로딩될 수 있다.
현재 드라이버 550.120에서 CUDA 12 라이브러리를 사용하는 배포본을 실제 검증했다.

```bash
bash scripts/setup-ollama.sh

# 터미널 1: GPU 0, LLM + 임베딩
.venv/bin/python serve_models.py --role text
# 터미널 2: GPU 1, VLM + OCR (GPU가 한 장이면 생략)
.venv/bin/python serve_models.py --role vision
# 터미널 3: 웹 UI
bash scripts/run.sh
```

브라우저 `http://127.0.0.1:8000` → **장비·모델** → 모델 선택 / 다운로드 / 연결 검사 / 변경 적용.
다운로드에는 네트워크가 필요하다. 가중치 준비 후 로컬 추론은 API 키와 인터넷이 필요 없다.
배포본과 가중치는 `data/model-runtime/`, `data/ollama-models/`에 있다.
기존 시스템 Ollama 11434와 사용자 캐시는 별도로 유지하고 기존 서버의 모델도 선택 목록에 표시한다.
cloud/remote Ollama 모델은 로컬 목록에서 제외하며 프로젝트 서버에는 `OLLAMA_NO_CLOUD=1`을 적용한다.

실행 설정은 GPU UUID 지정, Vulkan 비활성화, flash attention, KV cache `q8_0`,
context 8,192, 두 24GB GPU에서는 요청 동시성 2다.
Vulkan이 CUDA 장치 제한 밖의 GPU를 추가로 찾던 현상 때문에 명시적으로 비활성화했다.
실행 계획은 `.venv/bin/python serve_models.py --role text --plan`으로 확인한다.

## 리랭킹

리랭커는 벡터+키워드 검색으로 뽑은 후보 20개를 질문과의 관련도로 다시 정렬한다.
**장비·모델** 탭의 "리랭킹" 목록에서 고르고 **변경 적용**을 누른다.

| 선택 | 모델 | 처리 위치 | 준비물 |
|---|---|---|---|
| 사용 안 함 (기본값) | — | — | 없음 |
| API | `furiosa-ai/Qwen3-Reranker-8B` | Furiosa API. 질문과 후보 문서가 외부로 전송된다 | `.env`의 `LLM_API_KEY` (또는 `RERANK_ENDPOINT`·`RERANK_API_KEY`) |
| 로컬 | `Qwen/Qwen3-Reranker-0.6B` | 이 장비의 GPU | `./scripts/server.sh start rerank` |

- 실행 방식에 따라 고를 수 있는 항목이 달라진다. **API** 방식에서는 API 리랭커만, **온프레미스** 방식에서는 로컬 리랭커만,
  **자동** 방식에서는 둘 다 고를 수 있다. 어느 방식에서나 끌 수 있다.
- 로컬 리랭커는 [local_rerank_server.py](../local_rerank_server.py)가 `.venv-models` 환경에서 `/v1/rerank`로 제공한다.
  첫 실행 때 모델(1.2GB)을 `dataset/model-cache/`에 내려받는다. VLM과 같은 GPU(마지막 GPU)를 쓴다.
- 로컬 리랭커를 고른 상태에서는 `./scripts/server.sh start`가 리랭커 서버도 함께 띄운다.
- 리랭커를 골랐는데 서버가 꺼져 있거나 키가 없으면 질문 시 오류로 알린다. 조용히 건너뛰지 않는다.
- "리랭커 연결 검사" 버튼은 관련 문서와 무관한 문서를 하나씩 보내 점수를 비교한다.
- 주소와 모델은 `.env`의 `LOCAL_RERANK_ENDPOINT`, `LOCAL_RERANK_MODEL`로 바꿀 수 있다.
  더 큰 모델(예: `Qwen/Qwen3-Reranker-4B`)을 쓰려면 같은 값을 서버 시작 환경에도 준다.
- 답변 화면의 모델 표시 줄에 사용한 리랭커가 함께 나온다.

### 2026-10-11 실측 (질문 3개, 이 장비)

| 선택 | 검색 시간 | VRAM |
|---|---|---|
| 사용 안 함 | 약 0.5초 | — |
| 로컬 0.6B | 약 0.9~1.3초 (모델을 올린 직후 첫 질문 4.1초) | 최대 1.5GB |
| API 8B | 약 6.3초 | — |

**검색 품질은 비교하지 못했다.** 이 장비에 평가용 질문 세트가 없다. 세 질문에서 1위 근거는 대체로 같았지만
2~3위는 선택마다 달랐고, 그 차이가 답변 내용을 바꾼 경우도 있었다. 어느 쪽이 더 정확한지는 평가셋으로 확인해야 한다.

알아 둘 점
- 로컬 0.6B는 관련 있다고 본 문서에 0.99 이상의 점수를 몰아주는 경향이 있다. 답변 단계는 상위 3개 중
  리랭커 점수 0.95 이상인 도표의 원본 이미지를 VLM에 보내는데, 이 기준이 로컬 리랭커에서는 덜 가려 낸다.
- 시험 문장에서 로컬 0.6B는 질문과 무관한 수치 문장("전차 4,300여 대")에 0.98을 줬다. 작은 모델의 한계로 보인다.

## 벡터DB와 OCR

임베딩 모델이 바뀌면 **이 모델로 벡터DB 생성**으로 **VectorDB 관리** 탭을 연다.
모델·데이터셋·이름을 지정하고 새 버전을 생성한 뒤 **이 버전 사용**을 누른다.
같은 모델로 다시 생성해도 기존 DB를 보존한다. 모델 리비전·데이터 해시·부모 버전·메모를 관리한다.
자세한 흐름은 [웹 기록·버전 관리](ui-history-and-versions.md)를 참고한다.
모델·엔드포인트·provider·질문 instruction이 맞는 준비된 DB만 검색에 사용한다.
Furiosa 4,096차원 DB와 기존 로컬 0.6B 1,024차원 DB를 보존한다.
현재 4B DB는 `vectordb/local-qwen3-embedding-4b-9e381af6`이며 새 데이터셋 19,048청크를 사용한다.

```bash
.venv/bin/python build_vectordb.py --stage index \
  --dataset dataset/rebuild-20261010 \
  --db vectordb/local-qwen3-embedding-4b-9e381af6 \
  --embedding-endpoint http://127.0.0.1:11436/v1 \
  --embedding-model qwen3-embedding:4b --embedding-provider ollama \
  --metrics-dir dataset/performance/model-control-20261010/index-4b
```

**OCR 실험** 탭에서 수집한 PDF, 실제 PDF 페이지 번호 1~10쪽 범위, DPI를 선택한다.
OCR 역할을 VLM/API/Paddle 한국어/Paddle 중국어·한자로 바꾸어 같은 페이지를 비교한다.
전사 결과와 실제 반환된 토큰·시간은 UI에 표시하고 `dataset/ocr-workbench/<job>/`에 보관한다.
원문 페이지 이미지와 전사를 나란히 표시하며 원본 PDF의 해당 쪽을 열 수 있다.
장비·모델의 작업 기록과 OCR 실험 기록에서 이전 작업을 조회하고 이름·메모를 저장한다.
이 실험 결과는 기존 `dataset/ocr` 캐시와 벡터DB에 자동 반영되지 않는다.
배치 OCR은 기존 `ocr_scanned.py` / `ocr_local.py`를 사용하고 데이터셋·색인을 갱신한다.

`qwen3-vl:8b` 기본 태그는 이번 실험에서 thinking에 출력 4,096토큰을 모두 쓰고 본문이 비었다.
기본값을 명시적인 **`qwen3-vl:8b-instruct`**로 수정했다. 출력 상한에 도달하면 성공으로 저장하지 않으며
잘린 초안을 별도로 표시한다. 한국어·한자 OCR 정확도는 모델 크기만으로 보장되지 않으므로 원문과 비교한다.
Tesseract는 CPU OCR이어서 GPU 없는 장비의 AI API 전용 정책과 GPU 선택 UI에서는 제외했다.
기존 CLI의 Tesseract 비교 기능은 유지한다.

## vLLM과 API 설정

현재 머신은 **Ollama GPU 실행을 검증**했다. vLLM은 등록·실행 계획을 지원하지만 설치·추론을 검증하지 않았다.
현재 OS·드라이버와 맞는 CUDA/PyTorch/vLLM 환경을 먼저 준비한다.

```bash
.venv/bin/python serve_models.py --runtime vllm --role text --plan
.venv/bin/python serve_models.py --runtime vllm --role vision --plan
```

실행 중인 vLLM을 UI에 등록하려면 `.env`에 `VLLM_ENDPOINT` / `VLLM_MODEL`,
`VLLM_VISION_ENDPOINT` / `VLLM_VISION_MODEL`, `VLLM_EMBED_ENDPOINT` / `VLLM_EMBED_MODEL`을 지정하고
웹을 재시작한다. API는 `LLM_API_KEY`와 역할별 `CHAT_API_KEY`, `VLM_API_KEY`, `EMBED_API_KEY`,
각 `*_ENDPOINT`를 사용한다. 키를 다른 엔드포인트에 전달하지 않도록 별도 설정한다.
CLI의 기존 환경 설정과 웹의 저장된 역할 선택은 다르다. 웹은 역할 선택을 우선한다.

## 성능 기록과 검증 범위

실제 모델 다운로드 시간, 14B LLM의 근거 기반 세 질문, VLM OCR, 4B 색인 구축,
웹 질의응답과 하드웨어 상태를 `dataset/performance/model-control-20261010/`에 기록한다.
토큰은 API/Ollama가 반환한 usage만 사용하며 없으면 미보고로 표시한다.
`wall_seconds`는 호출 클라이언트 경과 시간, Ollama duration은 서버의 나노초 단위 처리 시간이다.
클라이언트 CPU/RSS는 모델 서버 또는 전체 시스템의 자원 사용량을 뜻하지 않는다.
GPU 메모리는 샘플 시점 측정값이며 피크 측정값으로 표시하지 않는다.
Codex 자체 작업 토큰량은 제공되지 않아 추정하지 않는다.

실측 결과는 [model-control-performance.md](model-control-performance.md)에 정리한다.
이전 Transformers/Furiosa 성능은 [performance-20261010.md](performance-20261010.md)에 있다.

참조: [Ollama GPU 지원](https://docs.ollama.com/gpu),
[8B Instruct 배포 모델](https://ollama.com/library/qwen3-vl:8b-instruct),
[vLLM GPU 설치 요구사항](https://docs.vllm.ai/en/stable/getting_started/installation/gpu/).

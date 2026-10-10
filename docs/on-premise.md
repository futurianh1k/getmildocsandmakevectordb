# 2×RTX 4090 온프레미스 구성 (2026-10-10)

현재 웹 UI와 기본 14B/8B/4B Ollama 구성은 [model-control.md](model-control.md)를 참고한다.
아래 Transformers 8B/0.6B 구성과 실행 수치는 이전 검증 기록이다.

현재 Furiosa API를 유지하면서 로컬 검색·답변 경로도 준비한다. 모델별 임베딩 공간이 다르므로
Furiosa 8B 색인과 로컬 0.6B 색인을 분리한다. 모델/엔드포인트/차원/질문 instruction/데이터셋 해시는
각 DB의 `index_metadata.json`에 기록하고, 다른 설정으로 빌드하거나 검색하면 거부한다.
구축 시간·실제 토큰·메모리·OCR 결과는 [현재 머신 성능 기록](performance-20261010.md)에 정리했다.

## 24GB 한 장에서 검토할 모델

| 역할 | 후보 | 24GB용 시작 설정 | 현재 머신 검증 |
|---|---|---|---|
| LLM 기본 | [Qwen3-8B](https://huggingface.co/Qwen/Qwen3-8B) | BF16, context 8K, 동시 요청 1, thinking 끄기 | GPU 0 실행 및 짧은 답변 3회 검증 |
| LLM 추가 후보 | [Qwen3-14B-AWQ](https://huggingface.co/Qwen/Qwen3-14B-AWQ) | 공식 4bit AWQ, context 8K부터 | 미실행, 한국어 RAG 답변 품질 비교 필요 |
| VLM OCR 기본 | [Qwen3-VL-8B-Instruct](https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct) | BF16, 이미지 1장, context 8K, 최대 2,508,800 pixels, 동시 요청 1 | GPU 1에서 9쪽 OCR + 앱의 표 이미지 답변 검증 |
| VLM/LLM 통합 추가 후보 | [Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B), [Qwen3.5-9B](https://huggingface.co/Qwen/Qwen3.5-9B) | 4B BF16부터; 9B는 context/이미지 제한 또는 검증된 4bit 런타임 | 현재 4.57 Transformers 환경에서 미실행; 별도 최신 런타임 필요 |
| 임베딩 | [Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) | BF16, 1,024차원, 배치 8 | GPU 1에서 19,048개 청크 색인 및 검색 검증 |
| 리랭커 추가 후보 | [Qwen3-Reranker-0.6B](https://huggingface.co/Qwen/Qwen3-Reranker-0.6B) | 별도 `/rerank` 호환 서버/어댑터 | 미실행; 로컬 기본 프로필은 리랭킹 끔 |

BF16은 가중치당 2byte이므로 8B는 약 16GB, 14B는 약 28GB가 필요하다. 이 계산에는
vision encoder의 추가 가중치·KV cache·활성값·CUDA 메모리와 양자화 메타데이터가 포함되지 않는다.
따라서 14B BF16은 한 장에 넣기 어렵고, 양자화 또는 작은 모델로 시작한다. advertised 긴 context를
그대로 24GB에서 사용한다고 가정하지 않는다. 한국어/한자/숫자 정확도는 백서 표본으로 별도 평가한다.

Qwen3.5는 이미지와 텍스트를 처리하는 모델이지만, 공식 benchmark 수치가 이 프로젝트의
국한문 OCR 정확도를 보장하지는 않는다. 현재 머신에는 Qwen3 계열에서 검증한 런타임을 유지한다.

## 현재 머신에서 실행한 환경

Rocky Linux 8.10 / glibc 2.28 / Python 3.12.13 / NVIDIA driver 550.120.
GPU 두 장은 각각 RTX 4090 24,564 MiB다. GPU 0은 Qwen3-8B,
GPU 1은 0.6B 임베딩과 Qwen3-VL-8B를 올린다. GPU 1의 모델 추론은 순차 요청으로 제한한다.

```bash
python3.12 -m venv .venv-models
.venv-models/bin/python -m pip install 'torch==2.7.1+cu118' 'torchvision==0.22.1+cu118' \
  --index-url https://download.pytorch.org/whl/cu118
.venv-models/bin/python -m pip install -r requirements-models.txt

# 터미널 1: GPU 0, 텍스트 답변
.venv-models/bin/python local_llm_server.py --device cuda:0 --port 8300 --offline
# 터미널 2: GPU 1, 임베딩
.venv-models/bin/python local_embedding_server.py --device cuda:1 --port 8200 --offline --release-cache
# 터미널 3: GPU 1, 이미지 OCR/답변
.venv-models/bin/python local_vlm_server.py --device cuda:1 --port 8100 --offline
```

세 서버는 기본 `127.0.0.1`에 바인딩한다. `LOCAL_API_KEY`를 지정하면 Bearer 인증을 사용한다.
모델 캐시는 `dataset/model-cache/`이며 이번에 세 모델 가중치를 다운로드했다.
새 머신에서 최초 다운로드할 때는 `--offline`을 빼고 실행한다. 이후 위 명령은
로컬 캐시만으로 모델을 읽는다. 이 서버들은 단일 GPU의 순차 추론을 검증하는 서버로,
LLM streaming과 고처리량 배치 스케줄링은 제공하지 않는다.

현재 드라이버에서 검증한 것은 위 CUDA 11.8 환경이다. 최신 vLLM wheel의 CUDA/PyTorch 요구사항과
현재 드라이버·OS를 대조해야 한다. `pip install vllm`이 현재 머신에서 바로 동작한다고 가정하지 않는다.
[PyTorch 버전별 공식 CUDA wheel](https://pytorch.org/get-started/previous-versions/),
[vLLM GPU 설치 요구사항](https://docs.vllm.ai/en/stable/getting_started/installation/gpu/),
[Qwen3.5 vLLM 가이드](https://docs.vllm.ai/projects/recipes/en/stable/Qwen/Qwen3.5.html).

## 데이터셋과 두 벡터DB 재현

생성물은 git에 올리지 않는다. `build_vectordb.py`가 단계별 시간/CPU/RSS와 실제 API usage를
`dataset/performance/20261010/`에 기록한다. 데이터셋은 기존 완성 OCR/VLM 캐시를 읽고,
샘플 비교용 `dataset/ocr-bench/` 캐시는 사용하지 않는다.

```bash
.venv/bin/python build_vectordb.py --stage dataset

# 기존 Furiosa 사용 경로
.venv/bin/python build_vectordb.py --stage index --db vectordb/furiosa-20261010
.venv/bin/python build_vectordb.py --stage verify --db vectordb/furiosa-20261010 --answer

# 온프레미스: 문서 임베딩과 질문 임베딩 모두 같은 로컬 모델
.venv/bin/python build_vectordb.py --stage index --db vectordb/onprem-20261010 \
  --embedding-endpoint http://127.0.0.1:8200/v1 --embedding-model Qwen/Qwen3-Embedding-0.6B
.venv/bin/python build_vectordb.py --stage verify --db vectordb/onprem-20261010 \
  --embedding-endpoint http://127.0.0.1:8200/v1 --embedding-model Qwen/Qwen3-Embedding-0.6B \
  --chat-endpoint http://127.0.0.1:8300/v1 --text-model Qwen/Qwen3-8B --no-rerank --answer
```

Furiosa 색인은 이전 DB의 벡터를 별도 폴더에 복사해 재사용한다. 텍스트가 달라진 청크만
다시 임베딩하며, 경로/쪽수 등 출처 정보만 달라진 청크는 기존 벡터로 payload를 갱신한다.
빌드 중간에 실패하면 같은 명령으로 재개한다. `status=building`인 DB는 검색에서 거부한다.
이전 `vectordb/qdrant`와 `dataset/chunks.jsonl`은 그대로 보관한다.

## 앱 설정 전환

기존 Furiosa API 키는 `.env`에 유지한다. 역할별 `EMBED_*`, `CHAT_*`, `VLM_*`, `RERANK_*`를
생략하면 기존 Furiosa 설정을 쓴다. 별도 로컬 endpoint로 Furiosa 기본 키를 자동 전달하지 않는다.
`.env.example`에 모든 선택 설정을 정리했다.
새 청크/통계 경로는 `RAG_DATASET_DIR=dataset/rebuild-20261010`, 기존 이미지 캐시 경로는
`RAG_FIGURES_DIR=dataset/figures`로 각각 지정한다. PDF/VLM 입력과 UI 도표 조회가 같은 이미지를 사용한다.
이번 작업은 `.env`에 `RAG_DB_DIR=vectordb/furiosa-20261010` 및 위 데이터/이미지 경로를
설정했다. 앱 재시작 시 검증된 새 Furiosa DB를 사용한다. 실제 요청별 usage는
`dataset/performance/furiosa-live.jsonl`에 이어서 기록한다. 온프레미스 스크립트는 이 값들을
로컬 프로필로 override하고 `dataset/performance/onprem-live.jsonl`에 기록한다.

온프레미스 텍스트 RAG는 로컬 두 서버가 준비된 뒤 실행한다.

```bash
bash scripts/run-onprem.sh
```

이 프로필은 로컬 임베딩+LLM+로컬 Qdrant/BM25를 사용하고, 리랭킹·이미지 답변을 끈다.
따라서 텍스트 RAG 요청이 Furiosa로 fallback하지 않는다. 도표 이미지를 직접 보고 답변하려면
위 VLM 서버를 시작한 뒤 `RAG_ENABLE_VLM=true bash scripts/run-onprem.sh`로 실행한다.
프로필의 VLM endpoint는 로컬 8100, 모델은 Qwen3-VL-8B다. 작은 context에 맞춰
근거당 700자, 이미지 1장, 출력 1,024토큰으로 제한한다. 단일 이미지 URI만 외부 요청 없이 읽는다.
임베딩 DB를 바꾸지 않고 답변 LLM만 바꾸는 것은 가능하다.

OCR 배치 작업은 LLM과 VLM의 8B 인스턴스를 같은 24GB GPU에 함께 올리지 않고 장치 역할을
바꿔 실행한다. GPU별 VLM 인스턴스로 페이지를 나누는 클라이언트는 기존 `ocr_scanned.py`에 있다.
VLM과 작은 임베딩 모델의 GPU 공유에서는 임베딩에 `use_cache=False`와 `--release-cache`를
사용한다. 실제 첫 VLM 추론은 색인 후 임베딩 서버가 유지한 CUDA allocator 캐시 때문에
OOM이 발생했다. 캐시 반환을 추가하고 서버를 다시 시작한 뒤 추론에 성공했다.
두 프로세스의 lock은 서로 독립적이므로 여러 사용자의 동시 임베딩·이미지 추론까지 보장하지 않는다.
동시 처리량이 필요하면 GPU 작업 큐 또는 별도 임베딩 장치를 둔다.

고정 9쪽 OCR 비교는 `.venv/bin/python benchmark_vlm.py`로 실행한다. 원본/페이지/DPI는
PaddleOCR·Tesseract 비교와 같고, VLM processor는 위 픽셀 상한에 따라 이미지를 줄일 수 있다.
생성 전사·페이지별 usage·렌더링과 요청 시간은 `dataset/performance/20261010/vlm-local/`에 저장한다.

Qdrant 로컬 폴더 하나는 한 프로세스만 열 수 있다. 앱이 사용 중인 DB 대신 새 폴더에 빌드한 뒤
프로필을 바꿔 앱을 재시작한다. 여러 worker/서비스로 확장할 때는 Qdrant 서버 모드로 전환한다.

## 측정 범위

API가 반환한 `usage.prompt_tokens/completion_tokens/total_tokens`를 저장한다. 로컬 임베딩은
실제 attention mask 토큰 수, 로컬 LLM은 입력 chat template 및 생성 ID 길이로 usage를 반환한다.
미보고 값은 `null`이며 문자 수로 토큰을 추정해 채우지 않는다. 모델이 다르면 토크나이저도 달라
토큰/초만으로 품질·속도를 단순 비교하지 않는다.

CPU/RSS는 빌드 클라이언트 프로세스의 값이다. GPU 모델 서버의 초기화·추론 시간·피크 allocated
VRAM은 별도로 기록한다. API 벡터 생성 시간은 원격 처리와 네트워크를 포함하고 로컬 GPU 연산과
동일한 범위가 아니다. 과거 OCR/Furiosa 사용량이나 Codex 자체 토큰은 이 기록으로 복원하지 않는다.

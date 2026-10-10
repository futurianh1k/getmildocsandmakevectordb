# 장비·모델 UI와 14B/8B/4B 실측 (2026-10-10)

측정 장비는 Xeon Silver 4316 20코어/40스레드, RAM 503.5 GiB,
RTX 4090 24,564 MiB 두 장, Rocky 8.10, NVIDIA 550.120이다.
Ollama 0.40.2 CUDA 12, context 8,192, Q4_K_M, flash attention, KV cache q8_0를 사용했다.
GPU 0은 14B LLM과 4B 임베딩, GPU 1은 8B Instruct VLM이다.

## 벡터DB 구축

| 항목 | 실제 결과 |
|---|---:|
| 청크 / 벡터 / BM25 ID | 각각 19,048개 |
| 임베딩 모델 / 차원 | Qwen3-Embedding-4B Q4_K_M / 2,560 |
| 전체 경과 시간 | 1,007.95초 = 16.80분 |
| 임베딩 단계 | 915.80초, 20.80청크/초 |
| BM25 생성 | 90.57초 |
| 실제 입력 토큰 | 7,707,607 |
| 임베딩 요청 | 1,192회, 실패 0, 미보고 usage 0 |
| 클라이언트 peak RSS | 2,025.88 MiB |
| DB 디렉터리 크기 | 약 492 MiB |

입력 토큰에는 차원 확인용 1개 입력이 포함된다. 동시 요청들의 시간 합 3,136.07초를
전체 경과 시간으로 사용하지 않는다. 배치 16, 클라이언트 동시성 4, 서버 병렬성 2이며
일부 구간에서 14B LLM을 함께 호출했으므로 단독 처리량의 최대치를 뜻하지 않는다.

검증 단계에서 벡터 수·BM25 ID·데이터셋 SHA256이 일치했고, 누락된 원본/이미지 경로는 각각 0개였다.
2022년 북한 특수작전군, 2006년 주한미군 감축, 2018년 국방비 세 질문의 검색이 성공했다.
전체 QA 평가셋에 대한 검색 정확도 재평가는 이번 범위에 포함되지 않는다.

원본: `dataset/performance/model-control-20261010/index-4b/index-local-qwen3-embedding-4b-9e381af6.json`,
`verify-4b/verify-local-qwen3-embedding-4b-9e381af6.json`.

## 실제 LLM·VLM·OCR 호출

| 검사 | 경과 시간 | 입력 / 출력 토큰 | 결과 |
|---|---:|---:|---|
| 14B LLM, 주한미군 병력 근거 | 1.65초 | 163 / 69 | 37,500 → 25,000, 감축 12,500명 |
| 14B LLM, 없는 예산 정보 | 0.18초 | 109 / 5 | 모른다고 응답 |
| 14B LLM, 가상 연도·출처 구분 | 1.00초 | 152 / 46 | 문서 A/2020, 문서 B/2022 구분 |
| 8B Instruct, 1967 백서 PDF 20쪽 | 13.65초 | 1,393 / 1,146 | 한글·한자 전사 완료 |
| 8B Instruct, 2006 백서 PDF 100쪽 | 12.05초 | 1,897 / 987 | 본문 + Markdown 표 전사 완료 |
| 같은 2006쪽, 브라우저 재실행 | 8.10초 | 1,897 / 987 | OCR UI 결과 표시 완료 |
| PaddleOCR 한국어 GPU, 같은 2006쪽 | 4.62초 | 해당 없음 | 본문·숫자 인식, 표 구조는 행 텍스트 |

VLM OCR은 150 DPI, 페이지 단위 실행이며 첫 호출의 모델 로딩도 페이지 경과 시간에 포함한다.
PaddleOCR 4.62초는 프로세스 시작·모델 로딩을 포함한 작업 시간이다.
Paddle은 생성 모델 토큰을 보고하지 않으므로 텍스트 길이를 토큰으로 대체하지 않는다.
14B의 69토큰 답변은 클라이언트 경과 기준 약 41.9토큰/초였다. 세 질문은 정확도 벤치마크가 아니다.

**발견·수정한 VLM 기본 태그 문제:** `qwen3-vl:8b`에서 `think:false`를 보내도 thinking 출력에
4,096토큰을 소진해 실제 본문이 빈 호출이 세 번 있었다. HTTP 200이어도 OCR은 성공으로 취급하지 않는다.
기본값을 `qwen3-vl:8b-instruct`로 고정한 뒤 위 페이지들은 정상 전사됐다.
한자 페이지에는 여전히 일본어 조사 삽입·한자 오인식이 있고 현대 페이지에도 글자 오인식이 있다.
CER/WER을 계산할 정답 전사본이 없으므로 OCR 정확도 백분율을 제시하지 않는다.

원본: `llm-14b-cases.json`, `ocr-instruct-web.json`, `ocr-paddle-web.json`,
`ocr-recheck.json`, `dataset/ocr-workbench/<job>/report.json`.

## 앱과 GPU 검증

새 4B DB를 사용하는 실제 `/api/ask` 호출에서 다음을 확인했다.

- Qwen3-14B가 북한 특수작전군 **20만여 명**을 출처 `[1]`과 함께 답했다. 검색 2.18초, 생성 0.99초.
- Qwen3-VL-8B-Instruct가 예비병력 표 이미지로 **교도대 62만여 명 / 노농적위군 572만여 명**을 답했다. 검색 0.48초, 생성 1.15초.
- 답변의 도표 이미지 URL은 HTTP 200이었다.

Ollama `/api/ps`에서 각 모델의 `size_vram == size`를 확인했다.
GPU 0의 모델별 GPU 메모리는 14B 약 9.8 GiB + 임베딩 약 4.1 GiB,
GPU 1의 VLM 약 5.6 GiB였다. 전체 VRAM은 CUDA·vision encoder 등 때문에 더 크다.
색인 중 대시보드 샘플은 GPU 0 사용률 86%, 전체 VRAM 약 14.9 GiB였다.
이 값은 샘플이며 지속 평균 또는 최대 피크가 아니다.

모델 다운로드 시간은 14B 167.99초, 4B 임베딩 79.96초, 8B Instruct 63.69초였다.
14B와 임베딩은 동시 다운로드했으므로 두 시간을 더해 전체 다운로드 경과 시간으로 해석하지 않는다.
공식 CUDA 배포본의 SHA256 검증, GPU별 UUID 제한과 Vulkan 비활성화 후 각각 지정 GPU를 확인했다.
기존 사용자 Ollama 11434는 유지했다. vLLM은 설치·실행 검증하지 않았다.

## UI와 정책 테스트

장비·모델 기능 완료 시점의 `pytest tests -q`: **46 passed**. GPU 없음/VRAM 부족/서로 다른 GPU 용량,
역할 선택·설정 저장, 키 비공개, DB provider/instruction 일치,
Ollama 빈 임베딩 preflight와 CPU offload 거부, Transformers GPU 필수 정책을 검증한다.
수집·웹 이력 관리 기능 추가 후 최종 테스트는 **69 passed**이며
[통합 작업 내역](work-log-20261011.md)에 기록했다.

실제 Chromium에서 API 모드의 모델 목록이 API만 포함하고 4,096차원 Furiosa DB를 선택하는 것을 확인했다.
온프레미스로 돌아오면 2,560차원 로컬 DB와 14B/8B Instruct/4B 역할로 복구됐다.
브라우저 질문·OCR 실행·결과 표시가 성공했고 JavaScript 오류 0개,
390px 모바일 화면의 수평 넘침 0건이었다.

원본: `browser-final.json`, `ui-models.png`, `ui-models-mobile.png`, `ui-answer.png`, `ui-ocr.png`.

## 실제 사용 토큰 합계

고유 요청 로그를 모은 `summary.json` 기준 총 **7,743,924토큰**이다.
임베딩 7,707,887 / chat 10,759 / OCR 25,278이며, 실패한 기본 태그 OCR 실험의 thinking 토큰도 포함한다.
1,211개 요청은 HTTP 응답 성공 수다. 전사 성공·정확도를 의미하지 않는다.
이전 `dataset/performance/20261010/` 실험과 중복 합산하지 않았다.
모델 다운로드·빈 로딩 요청·Paddle 작업에는 생성 토큰이 없거나 보고되지 않는다.
Codex 자체 작업 토큰은 측정값이 제공되지 않아 기록하지 않는다.

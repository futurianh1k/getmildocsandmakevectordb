# 로컬 OCR 비교 기록 (2026-10-09)

RTX 4090 두 장에서 PaddleOCR을 실행했고, 같은 PDF 페이지를 Tesseract CPU로 처리했다.
현대 한글 문서의 빠른 OCR 후보는 PaddleOCR 한국어 모델이다. 국한문 혼용 백서는
이번 모델들로 원문을 충분히 보존하지 못했으므로 VLM/원본 대조가 계속 필요하다.

## 수집 원본과 환경

`crawl_samples.py`로 국방부 공식 사이트의 백서 3건, 첨부 PDF 4개를 새로 수집했다.
영문 PDF는 이번 비교에서 제외했다. 작업 폴더는
`data/runs/20261009_230904_ocr_3c80e0/`이며 수집 로그·메타데이터·원본을 함께 보관한다.

| 원본 | 국문 PDF SHA256 앞 16자 | 비교 페이지 |
|---|---|---|
| [1967년 국방백서](https://www.mnd.go.kr/pblictn/mnd/13/723/artclView.do) | `da817279aa3e94da` | PDF 20, 50, 100쪽 |
| [1988년 국방백서](https://www.mnd.go.kr/pblictn/mnd/13/725/artclView.do) | `96be25571da9453d` | PDF 20, 50, 100쪽 |
| [2006년 국방백서](https://www.mnd.go.kr/pblictn/mnd/13/667/artclView.do) | `cd44990d1ecef883` | PDF 20, 50, 100쪽 |

PDF 페이지 번호는 1부터 시작하며 책에 인쇄된 쪽번호와 다르다. 모든 입력은 200 DPI,
RGB로 렌더링했다. `dataset/ocr-bench/manifest.json`에 원본 절대 경로·전체 SHA256·페이지를
고정해 저장했고, 실행 시 PDF가 바뀌었으면 거부한다.

- Rocky Linux 8.10, Python 3.12.13, NVIDIA 드라이버 550.120.
- GPU 0/1 모두 RTX 4090, 각각 24,564 MiB. 샌드박스 밖에서 GPU 접근을 확인했다.
- PaddleOCR 3.7.0 / Paddle GPU 3.3.0 (공식 CUDA 11.8 wheel).
- Tesseract 5.5.1 / tesserocr 2.11.0 / Leptonica 1.85.0.
- 앱 `.venv`와 분리된 `.venv-ocr`를 사용한다. GPU 및 모델 다운로드는 환경에 따라
  샌드박스 밖 실행 권한이 필요하다.

## 실제 결과

| 구성 | 실행 장치 | 처리 페이지 | OCR 연산 합계 | 쪽당 평균 |
|---|---|---:|---:|---:|
| PP-OCRv5 server 검출 + Korean mobile 인식 | GPU 0/1, 서로 다른 페이지 | 9 | 3.35초 | 0.37초 |
| PP-OCRv5 server 검출 + server 중국어 인식 | GPU 1 | 9 | 3.93초 | 0.44초 |
| Tesseract `kor+chi_tra+eng`, LSTM, AUTO PSM | CPU | 9 | 62.34초 | 6.93초 |
| Tesseract `kor+eng`, LSTM, AUTO PSM | CPU | 9 | 41.58초 | 4.62초 |

OCR 연산은 이미 렌더링된 이미지의 인식 호출 시간이다. 모델 다운로드·초기화·PDF 해시·
렌더링·결과 저장 시간을 제외했고, 각 프로세스의 첫 인식도 포함했다. 모델 초기화는
한국어 GPU 0: 9.31초(첫 다운로드 포함), GPU 1: 3.07초(캐시 사용), 중국어: 10.29초,
Tesseract 국한문: 0.23초, 한국어/영어: 0.13초였다. 한국어 두 shard의 실행은 서로 다른 시점에도 수행했으므로
이 표로 두 GPU의 지속 처리량이나 선형 가속을 주장할 수 없다. 표본은 9쪽뿐이다.

원본 이미지와 일부 결과를 직접 대조했다.

- **2006년 PDF 100쪽**: Paddle 한국어는 본문의 `12,500명`, `37,500여 명`, `25,000여 명`
  등을 보존했다. Tesseract는 같은 위치에서 `37,5000]`, `25,0000]` 등의 오독과 과한
  띄어쓰기를 출력했다. `kor+eng`로 바꾸면 빨라졌지만 이 오독은 남았다.
  Paddle 결과에도 표가 셀별 줄로 풀리고 여백 주석이 섞이는 한계가 있다.
- **1967년 PDF 20쪽**: Paddle 한국어는 한자를 대부분 생략하고 조사·숫자만 남겼다.
  중국어 인식기는 한자를 읽지만 한글을 생략/오독했다. Tesseract 다국어 조합은 두 문자계를
  출력하지만 오독이 많았다. 어느 결과도 이 페이지의 확정 OCR로 채택하지 않았다.
- **1988년 PDF 50쪽**: 본문과 표 모두 국한문 혼용이다. 한국어 인식기로 한자 표 제목과
  셀 의미가 사라지므로 연도만으로 OCR 엔진을 선택하면 안 된다.

전체 정답 전사가 없어 CER/WER은 측정하지 않았다. 엔진별 confidence는 서로 같은
정확도 척도가 아니며 출력 글자 수 역시 품질 점수가 아니다. 이번에는 VLM을 새로 실행하지
않았고 기존 VLM 결과를 정답으로 간주하지 않았다. 이후 2026-10-10에 Qwen3-VL-8B를
같은 9쪽으로 실행했다. 평균 요청 시간은 18.03초/쪽이며, 국한문 및 표 복원이 가능했지만
오독도 남았다. 상세 usage/VRAM/전사 대조는 [현재 머신 성능 기록](performance-20261010.md)을 본다.
EasyOCR 등 추가 엔진은 아직 실행 전이다.

## 설치와 재현

```bash
python3.12 -m venv .venv-ocr
.venv-ocr/bin/python -m pip install -r requirements-ocr-local.txt
# 현재 550.120 드라이버에서 검증한 CUDA 런타임
.venv-ocr/bin/python -m pip install paddlepaddle-gpu==3.3.0 \
  -i https://www.paddlepaddle.org.cn/packages/stable/cu118/
.venv-ocr/bin/python ocr_local.py download-tessdata

# 원본이 없으면 앱의 Playwright 환경으로 수집
.venv/bin/python crawl_samples.py --titles 1967,1988,2006 --max-items 3
```

`download-tessdata`는 공식 `tessdata_best`의 `kor`, `chi_tra`, `eng`를
`dataset/ocr-models/tessdata/`에 저장한다. Paddle 모델 캐시는
`dataset/ocr-models/paddle/`에 둔다. 추론 시 외부 LLM API 키는 사용하지 않는다.

새 수집 작업은 타임스탬프 폴더를 만든다. 아래 PDF 경로는 이번 작업 기준이므로 새 작업이면
해당 폴더로 바꾼다.

```bash
.venv-ocr/bin/python ocr_local.py prepare \
  --pdf 'data/runs/20261009_230904_ocr_3c80e0/documents/국방백서/1967년 국방백서(1회)/1967 국방백서.pdf' \
  --pdf 'data/runs/20261009_230904_ocr_3c80e0/documents/국방백서/1988년 국방백서(3회)/1988 국방백서.pdf' \
  --pdf 'data/runs/20261009_230904_ocr_3c80e0/documents/국방백서/2006년 국방백서/2006 국방백서 국문.pdf' \
  --pages 20,50,100 --dpi 200
```

두 터미널에서 아래 명령을 각각 실행한다. 하나의 manifest를 짝수/홀수 인덱스로 분할하므로
같은 페이지를 중복 처리하지 않는다. 캐시 최초 다운로드는 한 프로세스에서 먼저 마친 뒤
두 GPU를 동시에 쓰는 것이 좋다.

```bash
# 터미널 1
.venv-ocr/bin/python ocr_local.py run --backend paddle --device gpu:0 \
  --shards 2 --shard-index 0 --out dataset/ocr-bench/paddle-korean
# 터미널 2
.venv-ocr/bin/python ocr_local.py run --backend paddle --device gpu:1 \
  --shards 2 --shard-index 1 --out dataset/ocr-bench/paddle-korean

# 동일 페이지의 비교 실행
.venv-ocr/bin/python ocr_local.py run --backend paddle --device gpu:1 \
  --language ch --out dataset/ocr-bench/paddle-chinese
.venv-ocr/bin/python ocr_local.py run --backend tesseract \
  --out dataset/ocr-bench/tesseract --previews dataset/ocr-bench/previews
.venv-ocr/bin/python ocr_local.py run --backend tesseract --language kor+eng \
  --out dataset/ocr-bench/tesseract-korean
```

출력은 `<out>/<파일해시16>/pNNNN.md`와 `pNNNN.json`이다. JSON에는 모델/버전/언어/장치/
DPI/모델 파일 해시, 각 줄의 텍스트·좌표·confidence, 처리 시간이 있다. 장치별 실행 요약은
`report-0.json`, `report-1.json`에 남는다. 일반 OCR의 `.md`는 줄 단위 평문이며
VLM의 Markdown 제목·표 구조를 자동 복원하지 않는다.

같은 설정의 완료 페이지는 재사용한다. 다른 설정은 새 `--out`을 사용하거나 `--overwrite`로
다시 처리한다. 재실행의 report는 해당 실행 기준이므로 원래 측정 보고서를 보존하려면 별도로
복사한다. 표본 캐시는 선택한 9쪽만 포함하므로 전체 데이터셋에 곧바로 사용하지 않는다.

연결 확인은 별도 출력 폴더에서 수행했다. 2006년 3쪽의 한국어 Paddle 캐시로 **본문 청크 4개**를
생성했다. 기존 데이터셋이나 벡터 색인은 갱신하지 않았다.

```bash
.venv/bin/python dataset_builder.py --runs data/runs --title '2006년 국방백서' \
  --out dataset/ocr-bench/dataset-paddle-2006 \
  --ocr-dir dataset/ocr-bench/paddle-korean --vlm-dir none
```

## 모델 선택에 주의할 점

PaddleOCR 3.7은 모델 이름을 하나라도 지정하면 `lang`/`ocr_version`의 선택을 무시할 수 있다.
`ocr_local.py`는 검출기와 인식기를 모두 명시한다. 한국어 인식기는
`korean_PP-OCRv5_mobile_rec`로 한국어·영어·숫자용이고, `PP-OCRv5_server_rec`는
중국어·영어·일본어용이다. 국한문 혼용 지원을 동일한 것으로 취급하지 않는다.
[PaddleOCR 공식 모델/언어 문서](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/OCR.html)

GPU 런타임은 [Paddle 공식 Linux 설치 문서](https://www.paddlepaddle.org.cn/documentation/docs/en/install/pip/linux-pip_en.html),
Tesseract 언어 모델은 [공식 tessdata_best](https://github.com/tesseract-ocr/tessdata_best),
Python 바인딩은 [공식 tesserocr](https://github.com/sirfz/tesserocr)를 참고한다.

검증: OCR 단위 테스트 10개, 기존 core 테스트 13개 통과. 모의 Chromium 수집/경로 이동
종단 테스트 통과. 실제 크롤링 3건/첨부 4개와 실제 OCR 4구성 × 9쪽 모두 완료했다.

# 국방부 정책자료집 수집·RAG 구축기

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

## Ubuntu/Linux 실행

```bash
./run_linux.sh
```

LibreOffice PDF 변환 기능이 필요하면 OS에 LibreOffice를 별도 설치한다.

```bash
sudo apt update
sudo apt install -y libreoffice
```

구형 `.hwp` 직접 텍스트 추출은 `hwp5txt`가 있을 때 동작한다. 없더라도 원본 다운로드는 정상 수행하며, LibreOffice가 해당 HWP를 열 수 있으면 변환된 PDF에서 텍스트를 추출한다.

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

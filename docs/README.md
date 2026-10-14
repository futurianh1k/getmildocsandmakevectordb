# 국방부 정책자료 RAG — 작업 문서

국방부 정책자료집(국방백서 등)을 수집해 본문과 부록을 합친 전체 원문·표·도표를 근거로 질문에 답하는 RAG 시스템의 작업 기록이다.
Windows 개발 이후 로컬 Linux의 2×RTX 4090에서 OCR 비교와 14B LLM·8B VLM·4B 임베딩 운영,
최근 5개년 수집, VectorDB 버전과 웹 작업 이력 관리를 구현했다.
최신 구성·실측·남은 작업은 [통합 작업 내역](work-log-20261011.md)을 먼저 읽는다.

| 문서 | 내용 |
|---|---|
| [monitoring.md](monitoring.md) | **운영 감시**: 5분 점검, 경보 조건(디스크·서비스·재시작·백업·실패율·응답 시간·보류), 운영 상태 탭, 기록 파일 |
| [operations.md](operations.md) | **운영**: systemd 자동 재시작·부팅 시작, 매일·매주 백업, 복원 절차와 연습 결과, 다른 디스크(sdb) 안내 |
| [running.md](running.md) | **서버 실행 방법**: 시작·중지·상태·로그, 포트, 다른 기기 접속, 문제 해결 |
| [work-log-20261011.md](work-log-20261011.md) | 2026-10-11 기준 누적 작업, 현재 장비·모델·데이터·웹 상태, 검증과 남은 작업 |
| [accounts.md](accounts.md) | 로그인과 회원 관리: 첫 관리자 만들기, 역할별 권한, 세션, 접속 토큰과의 관계 |
| [chat-history.md](chat-history.md) | 대화 기록 보존, 답변 평가, 평가셋 재실행: 남기는 항목, 화면, API, 재학습용 내보내기 |
| [architecture.md](architecture.md) | 전체 구조, 파일별 역할, 데이터 흐름, 사용 모델, 설계 결정과 근거 |
| [status-and-results.md](status-and-results.md) | 2026-10-09 이전 파이프라인·2022 백서 평가 기록과 알려진 한계 |
| [handoff-gpu.md](handoff-gpu.md) | GPU 장비로 옮기는 방법, 이어서 할 작업과 우선순위 |
| [environment-linux.md](environment-linux.md) | Rocky Linux / Ubuntu 환경 구축 (네이티브 venv, Docker), 검증된 조합 |
| [ocr-local.md](ocr-local.md) | 새 백서 크롤링, 두 4090의 PaddleOCR와 Tesseract 실제 9쪽 비교, 재현 명령 |
| [on-premise.md](on-premise.md) | 24GB 모델 후보, 실제 로컬 임베딩/LLM, Furiosa/온프레미스 벡터DB와 전환 설정 |
| [performance-20261010.md](performance-20261010.md) | 현재 머신의 실제 구축 시간·토큰·CPU/RSS/VRAM, VLM 9쪽 및 앱 답변 검사 |
| [model-control.md](model-control.md) | 장비 자동 감지, API/온프레미스 전환, 웹 모델 선택, 14B/8B/4B Ollama 운영 |
| [model-control-performance.md](model-control-performance.md) | 4B 19,048청크 색인, 14B 답변·8B Instruct OCR, GPU·브라우저 실측 |
| [crawl-recent-years.md](crawl-recent-years.md) | 최근 5개년(2022~2026) 웹 수집, 연도 필터·제외 목록·실행 기록 |
| [security-hardening-20261011.md](security-hardening-20261011.md) | 코드 리뷰 결과, 개발 계획, 1단계 보안 하드닝(인증·경로·URL·엔드포인트·BM25) |
| [garbled-ocr-20261012.md](garbled-ocr-20261012.md) | 글자가 깨진 6개 파일 316쪽 OCR 재처리, 새 데이터셋·벡터DB(현재 활성), 남은 일 |
| [rag-settings.md](rag-settings.md) | 관리자 설정 탭: 답변 길이 상한·근거 수·검색 후보 수 등 RAG 조정값을 웹에서 변경 |
| [evaluation.md](evaluation.md) | **평가셋 만들기**: 로컬 모델이 질문·정답 후보를 쓰고 사람이 근거와 대조해 승인. 답하지 말아야 할 질문, 채점 기준 |
| [responsible-ai.md](responsible-ai.md) | **책임 있는 답변**: 근거가 없으면 모른다고 답한다. 지시문 원칙, 관련도 문턱, 근거 번호 없는 답 보류, 실제 모델 확인 결과와 한계 |
| [answer-report.md](answer-report.md) | 보고서 형식 답변, 실시간 출력, 지어낸 내용을 잡는 보호 장치. **글자가 깨진 문서 4건 발견** |
| [crawl-foundation-20261011.md](crawl-foundation-20261011.md) | 기관 레지스트리, robots·User-Agent·속도 정책, 전역 매니페스트, Phase 1 조사 프롬프트. **국방부 robots.txt로 신규 수집이 차단됨** |
| [ui-history-and-versions.md](ui-history-and-versions.md) | OCR 원문 비교, 작업·수집 기록 관리, 모델·데이터셋별 VectorDB 버전·복원 |

## 한눈에 보는 현재 상태 (2026-10-11 기준)

- **수집**: 국방부 정책자료집 22개 분류, PDF가 있는 문서 77건(6.0GB) 수집 완료. 26건은 PDF 없이 EBOOK만 있어 제외.
- **최근 5개년 별도 수집**: 2022~2026 자료 26건 중 첨부 수집 23건, 파일 32개·484.43 MiB·원문 청크 7,769개. 새 정규화 데이터셋·DB 구축은 별도 작업이다.
- **데이터셋·색인**: 새 청크 19,048개(본문 12,018 / 표·도표 7,030). Qdrant + BM25는 Furiosa 4,096차원, 로컬 Qwen3-Embedding-4B 2,560차원 DB로 분리한다. 이전 0.6B 1,024차원 및 15,375개 색인은 보관한다.
- **도표·표 VLM**: 캡션 있는 도표 + 복잡한 표 1,135개 처리 완료.
- **스캔 문서 OCR**: 19개 파일 4,978쪽 중 **3,391쪽 완료**, 중단 상태. 남은 1,587쪽은 이어서 실행하면 된다.
  - 새 데이터셋에는 완료된 OCR 캐시 전체를 읽어 OCR 기반 본문 청크 5,662개를 반영했다. 남은 OCR을 마친 뒤 다시 생성·색인한다.
- **질의응답·UI**: 장비·모델 탭에서 API/자동/온프레미스 전환. Qwen3-14B 텍스트 답변, Qwen3-VL-8B-Instruct 표 이미지 답변과 Paddle GPU OCR을 검증했다. 실행은 [model-control.md](model-control.md)를 따른다.
- **웹 관리**: OCR 원문 비교, 모델·데이터셋별 VectorDB 버전 생성·복원, 작업·수집 기록 검색·메모·재시작 복원을 지원한다. 관리 기능은 실제 Chromium과 GPU OCR로 검증했다.
- **접근·테스트**: 같은 Tailscale 네트워크에서 `http://100.98.199.102:8000`; 최종 단위·API 테스트 **242 passed**(보안 하드닝·수집 기반 포함). 외부에 열 때는 `APP_API_TOKEN` 설정([보안](security-hardening-20261011.md)).
- **평가**: 이전 2022 국방백서 평가의 검색 R@5 0.987, R@1 0.873은 새 전체 데이터셋의 재평가 결과가 아니다.

## 빠른 실행

```bash
./scripts/server.sh start    # 모델 서버 + 웹 서버를 백그라운드로. http://127.0.0.1:8000
./scripts/server.sh status
```

자세한 실행·중지·접속 방법은 [running.md](running.md)를 본다.

로컬 모델 서버 실행은 [model-control.md](model-control.md#설치와-실행),
파이프라인 전체 실행 순서는 [handoff-gpu.md](handoff-gpu.md#3-파이프라인-실행-순서)를 본다.

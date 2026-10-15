# 국방부 정책자료 RAG — 작업 문서

국방부 정책자료집(국방백서 등)을 수집해 본문과 부록을 합친 전체 원문·표·도표를 근거로 질문에 답하는 RAG 시스템의 작업 기록이다.
Windows 개발 이후 로컬 Linux의 2×RTX 4090에서 OCR 비교와 14B LLM·8B VLM·4B 임베딩 운영,
최근 5개년 수집, VectorDB 버전과 웹 작업 이력 관리를 구현했다.
2026-10-12~14에는 계정·역할, 근거가 없거나 불확실하면 모른다고 답하는 장치, 사람이 정답을 확인하는 평가셋,
자동 재시작·백업·운영 감시를 더했다.
최신 코드 수정은 [2026-10-15 리뷰 반영](review-fixes-20261015.md),
운영 구성·실측·남은 작업은 [2026-10-14 작업 내역](work-log-20261014.md)을 먼저 읽는다.

**사용 설명서**: 질문하는 사람은 [일반 사용자 매뉴얼](manual-user.md), 운영하는 사람은 [관리자 매뉴얼](manual-admin.md).

| 문서 | 내용 |
|---|---|
| [review-fixes-20261015.md](review-fixes-20261015.md) | **리뷰 반영**: 안전한 PDF 변환, 실패 시 기존 전사 보존, 보류 답변 접근 제한, 문맥·수치 검증, 경로 예외 제한 |
| [manual-user.md](manual-user.md) | **일반 사용자 매뉴얼**: 로그인, 질문하기, 답과 근거 읽기, "확인할 수 없습니다"의 뜻, 평가, 내 기록 |
| [manual-admin.md](manual-admin.md) | **관리자 매뉴얼**: 탭별 기능, 회원 관리, 평가셋 검수, 설정, 모델·VectorDB, 서버·백업·경보 대응 |
| [crawl-mnd74-20261014.md](crawl-mnd74-20261014.md) | **업무분야별 자료 수집**: 운영자 결정으로 기록한 robots.txt 경로 예외, bbsgroup 게시판 구조, 검증, HWP 첨부 문제, 결과 |
| [work-log-20261014.md](work-log-20261014.md) | **2026-10-14 작업 내역**: 개발한 것, 발견한 결함과 원인·수정, 실측, 현재 상태, 남은 일 |
| [monitoring.md](monitoring.md) | **운영 감시**: 5분 점검, 경보 조건(디스크·서비스·재시작·백업·실패율·응답 시간·보류), 운영 상태 탭, 기록 파일 |
| [operations.md](operations.md) | **운영**: systemd 자동 재시작·부팅 시작, 매일·매주 백업, 복원 절차와 연습 결과, 다른 디스크(sdb) 안내 |
| [running.md](running.md) | **서버 실행 방법**: 시작·중지·상태·로그, 포트, 다른 기기 접속, 문제 해결 |
| [work-log-20261011.md](work-log-20261011.md) | 2026-10-11 기준 누적 작업, 장비·모델·데이터·웹 상태, 검증과 남은 작업(이전 기록) |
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

## 한눈에 보는 현재 상태 (2026-10-14 기준)

- **웹**: 탭 11개(질의응답, 내 기록, 대화 기록, 평가, 문서 수집, 장비·모델, OCR 실험, VectorDB 관리, 관리자 설정, 회원 관리, 운영 상태).
  - 일반 유저에게는 질의응답과 내 기록만 보인다. 권한은 서버가 판정한다([accounts.md](accounts.md)).
- **답변 원칙**: 근거가 없거나 확실하지 않으면 "제공된 자료에서 확인할 수 없습니다"라고 답한다([responsible-ai.md](responsible-ai.md)).
  - 생성 전: 지시문이 문맥에서 잘리지 않게 근거를 맞추고, 관련도 문턱을 적용한다.
  - 생성 후: 근거 번호 없는 답을 보류하고, 짐작·확인 안 된 수치를 표시한다.
- **모델**: 답변 `qwen3:14b`, 임베딩 `qwen3-embedding:4b`(GPU 0), VLM·OCR `qwen3-vl:8b-instruct`, 리랭커 `Qwen3-Reranker-0.6B`(GPU 1, 켬).
- **벡터DB**: `version-b634482ab361434a8a25` 하나만 남겼다(청크 18,738개, 글자 깨진 쪽을 OCR로 다시 읽은 데이터셋, [garbled-ocr-20261012.md](garbled-ocr-20261012.md)). 지운 옛 DB는 주간 백업에 있다.
- **평가**: 평가 후보 70개에 1차 검토를 마쳤고 사람의 최종 확인을 기다린다. 아직 기준 점수가 없다([evaluation.md](evaluation.md)).
  - 이전 2022 국방백서 평가의 검색 R@5 0.987, R@1 0.873은 지금 데이터셋의 점수가 아니다.
- **운영**: 웹·모델 서버는 systemd 사용자 서비스(죽으면 다시 뜨고 재부팅하면 저절로 뜬다).
  - 매일·매주 백업한다(`~/backups/mnd-rag`, [operations.md](operations.md)).
  - 5분마다 점검하고 관리자 화면에 경보를 띄운다([monitoring.md](monitoring.md)). 지금 경보는 루트 디스크 86%, 설정의 문맥 초과 두 건이다.
- **점검**: 2026-10-15 `./scripts/check.sh --e2e` → 단위·API 테스트 **474 passed**(커버리지 65.09%), 실제 Chromium 브라우저 테스트 7개 통과([리뷰 반영](review-fixes-20261015.md)).
- **수집**: 국방부 정책자료집 77건(6.0GB)과 최근 5개년 23건을 수집했다. 국방부 robots.txt가 새 수집을 막는다([crawl-foundation-20261011.md](crawl-foundation-20261011.md)).
  - 2026-10-14: 운영자 결정으로 **업무분야별 자료**의 지침/제도·통계·연구·발간물만 경로 단위 예외로 수집했다(요청 간격 5초, [crawl-mnd74-20261014.md](crawl-mnd74-20261014.md)). HWP·HWPX 첨부는 모두 PDF로 바꾸고(pyhwp → Chromium 인쇄, 안 되면 뽑은 글을 인쇄), 데이터셋 생성은 PDF만 받는다.
  - 스캔 OCR 남은 쪽, EBOOK 전용 26건은 2026-10-11 기록에서 이어지는 일이다.
- **접근**: 웹은 `127.0.0.1:8000`에서 돌고, 밖에서는 Cloudflare 터널(`cloudflared`)로 들어온다. 계정 로그인이 필요하다.

## 빠른 실행

```bash
./scripts/server.sh start    # 모델 서버 + 웹 서버 (systemd 서비스로 설치돼 있으면 systemd 가 띄운다). http://127.0.0.1:8000
./scripts/server.sh status
./scripts/check.sh --e2e     # 린트 + 단위·API 테스트 + 브라우저 테스트
```

자세한 실행·중지·접속 방법은 [running.md](running.md)를 본다.

로컬 모델 서버 실행은 [model-control.md](model-control.md#설치와-실행),
파이프라인 전체 실행 순서는 [handoff-gpu.md](handoff-gpu.md#3-파이프라인-실행-순서)를 본다.

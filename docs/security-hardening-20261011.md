# 코드 리뷰와 1단계 보안 하드닝 — 2026-10-11

전체 코드 리뷰 결과, 개발 계획, 그리고 1단계(보안)에서 수행한 변경과 사용법을 기록한다.

## 리뷰 범위와 한계

`app.py`, `model_api.py`(일부), `rag_answer.py`, `ai_transport.py`, `model_control.py`(앞부분),
`rag_index.py`(일부), `docs/status-and-results.md`를 직접 읽었다.
`crawler.py`, `dataset_builder.py`, `figure_enricher.py`, `version_store.py`와 프런트엔드 JS는 읽지 못했다.

## 리뷰에서 발견한 문제

| 우선순위 | 문제 | 상태 |
|---|---|---|
| 높음 | 웹 API 인증 없음, `app.py` 직접 실행 시 `0.0.0.0` 바인딩 | **1단계에서 해결** |
| 높음 | `/api/jobs/start`가 임의 `output_root`·`start_url`·`llm_endpoint`를 수락(경로 쓰기, SSRF) | **해결** |
| 높음 | 모델 설정·pull·색인(subprocess)·OCR 시작 엔드포인트가 인증 없이 열려 있음 | **해결**(토큰 설정 시) |
| 높음 | `bm25.pkl`을 `pickle.load`로 읽음(공유·복사된 DB로 코드 실행 가능) | **해결** |
| 중간 | `/api/ask` 동시성 상한·시간 제한·취소 없음 | 2단계 |
| 중간 | `on_event` deprecated, 작업(Job) 저장소·영속화 이중화, `Job`에 락 없음 | 2단계 |
| 중간 | 컨텍스트를 `[:context_chars]`로 자르는데 `unverified_numbers`는 원문 전체와 대조 | 2단계 |
| 중간 | `crawler.py`(1,082줄)·`dataset_builder.py`(889줄) 800줄 초과, 50줄 넘는 함수 | 2단계 |
| 낮음 | 로그 파일 무제한 증가, 루트의 `cpuinfo.txt`·중복 `.bat`, 응답 말투 불일치 | 후순위 |
| 미확인 | 크롤러의 첨부파일 다운로드가 호스트를 제한하는지 | 2단계에서 확인 |

## 개발 계획

1. **안전(이번 문서)** — 인증, 경로·URL·엔드포인트 검증, pickle 제거, 오류 정보 노출 차단
2. **신뢰성** — `lifespan` 전환, Job 저장소 통합(락 포함), `/api/ask` 동시성·제한 시간·취소,
   컨텍스트 절단과 숫자 검증의 일치, `app.py`·`crawler.py`·`dataset_builder.py` 분할,
   `/api/ask`·작업 복구·취소의 통합 테스트와 커버리지 측정
3. **품질** — 전체 데이터 기준 사람 검수 평가셋, 로컬(14B/8B/4B)·API 모델 비교,
   조각난 표·150자 미만 청크 13%·남은 OCR 1,587쪽·EBOOK 26건 처리
4. **운영** — OCR과 답변의 GPU 분리 또는 우선순위 큐, 질의 로그·피드백 수집, 인덱스 증분 갱신과 롤백 UI

## 1단계 변경 내용

| 영역 | 변경 | 위치 |
|---|---|---|
| 인증 | `APP_API_TOKEN` 설정 시 `/api/*`에 토큰 필요. `Authorization: Bearer`, `X-API-Token`, 로그인 쿠키(HttpOnly, SameSite=Strict) 허용. 비교는 `hmac.compare_digest`. `/`, `/health`, `/static`, `/api/auth/login`은 공개 | [security.py](../security.py), [app.py](../app.py) |
| 웹 로그인 | 401을 받으면 토큰을 물어 `/api/auth/login`으로 쿠키를 받고 요청을 재시도. 쿠키라서 `<img>`·다운로드 링크도 인증됨 | [static/auth.js](../static/auth.js) |
| 바인딩 | 직접 실행 시 `HOST`(기본 `127.0.0.1`), `PORT`. loopback 이외 주소는 토큰이 없으면 종료 | `security.check_bind` |
| 쓰기 경로 | `output_root`를 `data/` 아래로 제한. `..`, 심볼릭 링크 우회 차단 | `security.resolve_output_root` |
| 크롤 URL | `start_url`은 https이고 `mnd.go.kr`(하위 도메인 포함)만 허용. 사용자 정보가 든 URL 거부 | `security.validate_start_url` |
| LLM 엔드포인트 | 기본 엔드포인트, 모델 카탈로그, `ALLOWED_LLM_ENDPOINTS`만 허용. `/api/jobs/start`(수동 지정 시)와 `/api/llm/test`에 적용 | `security.validate_llm_endpoint` |
| BM25 | 새 색인은 `bm25.json`. 기존 `bm25.pkl`은 전역 객체를 거부하는 `Unpickler`로만 읽어 재색인 없이 호환 | [bm25_store.py](../bm25_store.py) |
| 오류 노출 | `/api/ask` 502 응답에서 `repr(e)` 제거, 서버 로그에만 기록 | [app.py](../app.py) |

## 설정

| 환경변수 | 의미 |
|---|---|
| `APP_API_TOKEN` | 설정하면 API 인증을 요구. 외부 바인딩 시 필수 |
| `CRAWL_ALLOWED_HOSTS` | 수집 허용 호스트 추가(쉼표 구분). 기본값은 [기관 레지스트리](crawl-foundation-20261011.md)에서 켜진 기관의 도메인 |
| `ALLOWED_LLM_ENDPOINTS` | 직접 입력을 허용할 LLM 엔드포인트(쉼표 구분) |
| `HOST`, `PORT` | `python app.py` 바인딩. `scripts/run.sh`는 기존대로 `--host`, `--port` |

## 동작 변화와 주의

- `/api/llm/test`와 수동 엔드포인트 수집은 허용 목록에 없는 주소를 400으로 거부한다.
  자체 호스팅 주소는 `ALLOWED_LLM_ENDPOINTS`에 등록한다.
- Tailscale 등으로 `0.0.0.0`에 열어 쓰는 운영 환경(예: `docs/README.md`의 접근 주소)에서는
  `.env`에 `APP_API_TOKEN`을 설정한다. `scripts/run.sh`와 `scripts/server.sh`도 127.0.0.1 이외 주소는
  토큰이 없으면 시작하지 않는다. 다만 Tailscale처럼 127.0.0.1로 넘겨주는 프록시를 거친 접근은
  서버가 구분하지 못하므로, 프록시를 쓰는 장비에서는 토큰을 직접 설정해야 한다([실행 방법](running.md#다른-기기에서-접속)).
- Docker 컨테이너 내부는 0.0.0.0에 바인딩하지만 포트는 호스트 127.0.0.1에만 게시된다.
- 인증을 켜도 수집 작업의 `job.error`는 `repr(e)`를 그대로 UI에 보여 준다(2단계 과제).

## 검증

- `tests/test_security.py` 31개 신규. 인증, 경로 탈출, URL·엔드포인트 허용 목록,
  악성 pickle 거부, 오류 응답 정보 누출을 검사한다.
- 전체 단위·API 테스트 **100 passed**(기존 69 + 신규 31). `tests/e2e_management.py`, `tests/e2e_mock.py` 통과.
- 브라우저에서 토큰 로그인 흐름을 직접 확인하지는 않았다. 커버리지는 측정하지 않았다(pytest-cov 미설치).

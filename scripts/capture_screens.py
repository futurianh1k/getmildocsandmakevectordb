"""발표·README 용 질의응답 화면 캡처 (실제 Chromium + 실제 웹 서버, 추론은 fixture).

실행: .venv/bin/python scripts/capture_screens.py docs/images

- 모델·벡터DB 를 쓰지 않는다. 답변 엔진은 아래 DemoEngine 이 정해진 사건(sources → delta → done)을 흘려보낸다.
- 화면은 실제 static/ 과 app.py 이다. 답변 내용은 시연용이며 실제 모델 출력이 아니다.
- 임시 폴더의 계정·대화 기록을 쓰므로 실제 data/ 는 건드리지 않는다.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
NOT_FOUND = "제공된 자료에서 확인할 수 없습니다."


def _source(n, title, page, section, kind, text):
    return {"n": n, "chunk_id": f"demo-{n}", "title": title, "edition": "", "page_start": page, "page_end": page,
            "section_path": section, "content_type": kind, "text": text, "figure_id": "", "source_url": ""}


REPORT_SOURCES = [
    _source(1, "국방혁신 4.0 기본계획", 8, "Ⅱ. 추진 중점", "text",
            "국방혁신 4.0은 북 핵·미사일 대응 능력 강화, 군사전략·작전개념 발전, AI 기반 핵심 첨단전력 확보, "
            "군구조·교육훈련 혁신, 국방 R&D·전력증강 체계 재설계의 다섯 가지 추진 중점으로 구성된다."),
    _source(2, "국방혁신 4.0 기본계획", 12, "Ⅲ. 분야별 과제 > 1. 북 핵·미사일 대응", "text",
            "북 핵·미사일 위협에 대응하기 위해 한국형 3축 체계의 능력과 태세를 강화한다."),
    _source(3, "국방혁신 4.0 기본계획", 18, "Ⅲ. 분야별 과제 > 3. AI 기반 첨단전력", "text",
            "AI 기반 유·무인 복합전투체계를 단계적으로 발전시키고 첨단 과학기술을 전력화에 적용한다."),
    _source(4, "국방혁신 4.0 기본계획", 22, "Ⅲ. 분야별 과제 > 4. 군구조·교육훈련", "text",
            "인구 감소에 대비해 군구조를 정예화하고, 과학화 훈련체계를 확충해 교육훈련을 혁신한다."),
]
REPORT_ANSWER = """## 국방혁신 4.0의 추진 중점

**핵심 요약** 국방혁신 4.0은 다섯 가지 추진 중점으로 구성된다 [1]. 각 중점 아래에 분야별 세부 과제를 둔다 [2][3][4].

### 다섯 가지 추진 중점
| 구분 | 추진 중점 |
|---|---|
| 1 | 북 핵·미사일 대응 능력 강화 [1] |
| 2 | 군사전략·작전개념 발전 [1] |
| 3 | AI 기반 핵심 첨단전력 확보 [1] |
| 4 | 군구조·교육훈련 혁신 [1] |
| 5 | 국방 R&D·전력증강 체계 재설계 [1] |

### 주요 세부 과제
- 한국형 3축 체계의 능력과 태세를 강화한다 [2].
- AI 기반 유·무인 복합전투체계를 단계적으로 발전시킨다 [3].
- 인구 감소에 대비해 군구조를 정예화하고 과학화 훈련체계를 확충한다 [4].

### 참고 및 한계
- 과제별 예산과 일정은 제시된 근거에서 확인할 수 없다."""


class DemoEngine:
    """질문에 따라 보고서형 답변 또는 관련도 문턱 거절(low_relevance)을 흘려보낸다."""

    def answer_stream(self, question, k, year, use_vlm, runtime, style):
        out_of_scope = "날씨" in question
        sources = [] if out_of_scope else REPORT_SOURCES
        common = {"sources": sources, "model": "qwen3:14b (fixture)", "reranker": "Qwen3-Reranker-0.6B",
                  "used_images": [], "trend": False, "unreadable_sources": 0}
        yield {"event": "sources", **common, "timing": {"search": 1.8}}
        answer = NOT_FOUND if out_of_scope else REPORT_ANSWER
        if not out_of_scope:
            for line in answer.splitlines(keepends=True):
                yield {"event": "delta", "text": line}
        done = {"event": "done", **common, "question": question, "answer": answer,
                "cited": [] if out_of_scope else [1, 2, 3, 4], "unverified": [], "weak_citations": [], "style": style,
                "truncated": False, "max_tokens": runtime["max_tokens"], "timing": {"search": 1.8, "generate": 6.4}}
        if out_of_scope:
            done["refusal"] = "low_relevance"
        yield done


def main():
    os.environ.pop("APP_API_TOKEN", None)
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "docs/images").resolve()
    out.mkdir(parents=True, exist_ok=True)
    import accounts
    import app as application
    import ask_api
    import chat_history
    import eval_cases
    import rag_settings

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        accounts.store = accounts.AccountStore(root / "users.db")
        chat_history.store = chat_history.ChatHistoryStore(root / "chat-history.db")
        eval_cases.store = eval_cases.EvalStore(root / "chat-history.db")
        accounts.store.create("admin", "admin password 1", role="admin")
        accounts.store.create("analyst", "user password 22", role="user")
        engine = DemoEngine()
        ask_api._ask_runtime = lambda style: (engine, {"rerank": {"model": "Qwen3-Reranker-0.6B"}, "chat": {"model": "qwen3:14b"}, **rag_settings.runtime_values(rag_settings.RagSettings(), style, local=True)})

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(application.app, host="127.0.0.1", port=port, log_level="error"))
        threading.Thread(target=server.run, daemon=True).start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(.05)
        assert server.started
        base = f"http://127.0.0.1:{port}"
        status = {"index_ready": True, "engine_loaded": True, "documents": ["시연용 화면(모의 추론)"], "years": [],
                  "chunks": 18738, "figure_chunks": 0}

        with sync_playwright() as browser_api:
            browser = browser_api.chromium.launch(headless=True)
            page = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2).new_page()
            page.route("**/api/rag/status", lambda route: route.fulfill(
                status=200, content_type="application/json", body=json.dumps(status)))
            page.goto(base + "/")
            page.wait_for_selector("#loginOverlay")
            page.fill("#loginOverlay [name=username]", "analyst")
            page.fill("#loginOverlay [name=password]", "user password 22")
            page.click("#loginOverlay button[type=submit]")
            page.wait_for_selector(".accountBar")
            page.evaluate("document.getElementById('ragStatus').textContent = "
                          "'시연 화면: 실제 웹 UI · 답변은 모의 추론(fixture) · 운영 벡터DB 청크 18,738개'")

            page.fill("#question", "국방혁신 4.0의 추진 중점과 과제는?")
            page.click("#askBtn")
            page.wait_for_selector("#answerFeedback .feedback")
            page.screenshot(path=str(out / "ask-report.png"), full_page=True)

            page.fill("#question", "오늘 서울 날씨는?")
            page.click("#askBtn")
            page.wait_for_function("document.getElementById('answer').textContent.includes('확인할 수 없습니다')")
            page.wait_for_timeout(300)
            page.screenshot(path=str(out / "ask-refusal.png"), full_page=False)
            browser.close()
        server.should_exit = True
    print(f"capture_screens: {out}")


if __name__ == "__main__":
    main()

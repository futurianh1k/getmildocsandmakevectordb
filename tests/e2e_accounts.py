"""Real Chromium + HTTP API: 첫 관리자 만들기 → 로그인 → 회원 추가 → 일반 유저는 질의응답만.

실행: .venv/bin/python tests/e2e_accounts.py [스크린샷을 둘 폴더]
모델·색인은 쓰지 않는다. 임시 폴더에서 돌며 실제 data/ 는 건드리지 않는다.
"""
from __future__ import annotations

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
ADMIN_PASSWORD, USER_PASSWORD = "admin password 1", "user password 22"


class Engine:
    def answer_stream(self, question, k, year, use_vlm, runtime, style):
        source = {"n": 1, "chunk_id": "c1", "title": "2022년 국방백서", "edition": "전체", "page_start": 28, "page_end": 28,
                  "section_path": "제1장", "content_type": "text", "text": "병력은 20만여 명이다.", "figure_id": "", "source_url": ""}
        common = {"sources": [source], "model": "fixture", "used_images": [], "trend": False, "unreadable_sources": 0}
        yield {"event": "sources", **common, "timing": {"search": 0.1}}
        yield {"event": "delta", "text": "20만여 명이다. [1]"}
        yield {"event": "done", **common, "question": question, "answer": "20만여 명이다. [1]", "cited": [1], "unverified": [],
               "weak_citations": [], "style": style, "truncated": False, "max_tokens": runtime["max_tokens"],
               "timing": {"search": 0.1, "generate": 0.2}}


def main():
    os.environ.pop("APP_API_TOKEN", None)
    import accounts
    import app as application
    import chat_history
    import eval_cases
    import rag_settings

    shots = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        accounts.store = accounts.AccountStore(root / "users.db")
        chat_history.store = chat_history.ChatHistoryStore(root / "chat-history.db")
        eval_cases.store = eval_cases.EvalStore(root / "chat-history.db")
        engine = Engine()
        import ask_api
        ask_api._ask_runtime = lambda style: (engine, {"rerank": False, **rag_settings.runtime_values(rag_settings.RagSettings(), style, local=True)})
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

        with sync_playwright() as browser_api:
            browser = browser_api.chromium.launch(headless=True)

            def open_page():
                page = browser.new_context(viewport={"width": 1300, "height": 900}).new_page()
                page.on("dialog", lambda dialog: dialog.accept())
                return page

            def shot(page, name):
                if shots:
                    shots.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(shots / f"{name}.png"))

            def login(page, name, password):
                page.wait_for_selector("#loginOverlay")
                page.fill("#loginOverlay [name=username]", name)
                page.fill("#loginOverlay [name=password]", password)
                page.click("#loginOverlay button[type=submit]")

            # 1. 계정이 없으면 누구나 관리자 화면을 본다. 회원 관리 탭에서 첫 관리자를 만든다(역할은 관리자로 고정).
            page = open_page()
            page.goto(base + "/?tab=users")
            page.wait_for_function("document.getElementById('userHint').textContent.includes('아직 계정이 없어')")
            assert page.is_disabled("#newUserRole") and page.input_value("#newUserRole") == "admin"
            page.fill("#newUserName", "admin")
            page.fill("#newUserPassword", ADMIN_PASSWORD)
            page.click("#newUserForm button[type=submit]")

            # 2. 그 순간부터 로그인이 필요하다. 틀린 비밀번호는 거절된다.
            login(page, "admin", "wrong password!")
            page.wait_for_function("document.querySelector('#loginOverlay [role=alert]').textContent.includes('올바르지 않습니다')")
            shot(page, "1-login")
            page.fill("#loginOverlay [name=password]", ADMIN_PASSWORD)
            page.click("#loginOverlay button[type=submit]")
            page.wait_for_selector(".accountBar")
            assert "admin · 관리자" in page.inner_text(".accountBar") and page.locator(".tab:visible").count() == 11

            # 3. 관리자가 일반 유저를 만든다.
            page.click('[data-tab="users"]')
            page.wait_for_selector("#userList .jobRow")
            page.fill("#newUserName", "soldier1")
            page.fill("#newUserPassword", USER_PASSWORD)
            page.click("#newUserForm button[type=submit]")
            page.wait_for_function("document.querySelectorAll('#userList .jobRow').length === 2")
            assert "soldier1 · 일반 · 사용 중" in page.inner_text("#userList")
            shot(page, "2-members")

            # 4. 일반 유저는 질의응답 탭만 보고, 질문하고 평가할 수 있다. 관리자 API 는 서버가 막는다.
            user = open_page()
            user.goto(base + "/?tab=history")          # 주소로 관리자 탭을 열어도 질의응답만 보인다
            login(user, "soldier1", USER_PASSWORD)
            user.wait_for_selector(".accountBar")
            assert "soldier1 · 일반" in user.inner_text(".accountBar")
            assert [t.inner_text() for t in user.locator(".tab:visible").all()] == ["질의응답", "내 기록"]
            assert user.is_visible("#tab-ask") and not user.is_visible("#tab-history") and not user.is_visible("#hardwareStrip") and not user.is_visible("#opsBanner")
            user.fill("#question", "북한 특수작전군 병력 규모는?")
            user.click("#askBtn")
            user.wait_for_selector("#answerFeedback .feedback")
            user.click("#answerFeedback button:has-text('좋은 답')")
            user.wait_for_function("document.querySelector('#answerFeedback .hint').textContent.includes('저장했습니다')")
            assert not user.is_visible("#answerFeedback textarea")          # 고친 답 칸은 관리자에게만 있다
            assert user.evaluate("fetch('/api/history').then(r => r.status)") == 403
            assert user.evaluate("fetch('/api/users').then(r => r.status)") == 403
            shot(user, "3-user")
            turn = chat_history.store.list()["items"][0]
            assert (turn["username"], turn["rating"], turn["user_rating"]) == ("soldier1", None, 1)   # 질문자 평가는 관리자 검수와 따로 남는다

            # 4-1. 유저는 내 기록에서 자기 질문을 다시 열고 평가를 바꾼다.
            user.click('[data-tab="mine"]')
            user.wait_for_selector("#mineList .turnRow")
            assert "북한 특수작전군" in user.inner_text("#mineList") and "좋은 답으로 평가함" in user.inner_text("#mineList")
            user.click("#mineList .turnRow")
            user.wait_for_selector("#mineDetail .feedback")
            assert not user.is_visible("#mineDetail textarea")              # 고친 답 칸은 관리자에게만 있다
            user.click("#mineDetail button:has-text('아쉬운 답')")
            user.wait_for_function("document.querySelector('#mineDetail .feedback .hint').textContent.includes('저장했습니다')")
            assert chat_history.store.get(turn["id"])["user_rating"] == -1
            shot(user, "3-mine")

            # 4-2. 관리자는 회원 관리 탭에서 로그인 실패와 계정 변경 기록을 본다.
            page.click('[data-tab="users"]')
            page.wait_for_selector("#auditList .auditRow")
            audit = page.inner_text("#auditList")
            assert "로그인 실패" in audit and "계정 만들기" in audit and "admin → soldier1" in audit
            page.locator("#auditList").scroll_into_view_if_needed()
            shot(page, "4-audit")

            # 5. 관리자는 누가 물었는지 대화 기록에서 본다. 유저를 정지하면 그 화면은 바로 로그인으로 돌아간다.
            page.click('[data-tab="history"]')
            page.wait_for_selector(".turnRow")
            assert "soldier1" in page.inner_text(".turnRow")
            page.click('[data-tab="users"]')
            page.locator("#userList .jobRow", has_text="soldier1").get_by_role("button", name="정지").click()
            page.wait_for_function("document.getElementById('userList').textContent.includes('soldier1 · 일반 · 정지')")
            user.click('[data-tab="ask"]')
            user.fill("#question", "다시 질문")
            user.click("#askBtn")
            user.wait_for_selector("#loginOverlay")

            # 6. 로그아웃하면 로그인 화면으로 돌아간다.
            page.click(".accountBar button:has-text('로그아웃')")
            page.wait_for_selector("#loginOverlay")
            browser.close()
        server.should_exit = True
    print("e2e_accounts: OK")


if __name__ == "__main__":
    main()

"""Real Chromium + HTTP API: 관리자 설정 탭에서 RAG 조정값을 바꾸면 저장되고 다음 질문에 적용된다.

실행: .venv/bin/python tests/e2e_settings.py [스크린샷을 둘 폴더]
모델·색인은 쓰지 않는다. 임시 폴더에서 돌며 실제 data/ 는 건드리지 않는다.
"""
from __future__ import annotations

import json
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


class Engine:
    """검색·모델 없이 답변 흐름만 흉내 낸다. 길이 상한에 닿아 끊긴 답변을 돌려준다."""

    def __init__(self):
        self.calls = []

    def answer_stream(self, question, k, year, use_vlm, runtime, style):
        self.calls.append({"k": k, "style": style, "max_tokens": runtime["max_tokens"], "context_chars": runtime["context_chars"]})
        source = {"n": 1, "chunk_id": "c1", "title": "2022년 국방백서", "edition": "", "page_start": 20, "page_end": 20,
                  "section_path": "제1장", "content_type": "text", "text": "병력은 20만여 명이다.", "figure_id": "", "source_url": ""}
        common = {"sources": [source], "model": "fixture", "used_images": [], "trend": False, "unreadable_sources": 0}
        yield {"event": "sources", **common, "timing": {"search": 0.1}}
        yield {"event": "delta", "text": "## 병력 규모\n\n20만여 명이다. [1]"}
        yield {"event": "done", **common, "question": question, "answer": "## 병력 규모\n\n20만여 명이다. [1]", "cited": [1],
               "unverified": [], "weak_citations": [], "style": style, "truncated": True, "max_tokens": runtime["max_tokens"],
               "timing": {"search": 0.1, "generate": 0.2}}


def isolate_user_data(root: Path) -> None:
    """계정·대화 기록·평가셋을 임시 폴더로 바꾼다. 실제 data/ 에 계정이 있으면 로그인을 요구받고, 질문이 실제 기록에 남는다."""
    import accounts
    import chat_history
    import eval_cases
    accounts.store = accounts.AccountStore(root / "users.db")
    chat_history.store = chat_history.ChatHistoryStore(root / "chat-history.db")
    eval_cases.store = eval_cases.EvalStore(root / "chat-history.db")


def main():
    import app as application
    import model_api
    import model_control
    import rag_settings
    import version_store

    shots = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        isolate_user_data(root)
        (root / "static").symlink_to(PROJECT / "static", target_is_directory=True)
        host = {"hostname": "fixture", "local_ai_allowed": False, "cpu": {"name": "fixture CPU", "physical_cores": 2, "logical_cores": 4, "utilization_percent": 1},
                "memory": {"used_gib": 1, "total_gib": 8}, "disk": {"free_gib": 10}, "gpu": {"devices": [], "message": "fixture CPU; API inference"}}
        entries = [dict(id="api:fixture", model="fixture", label="fixture", provider="api", endpoint="http://127.0.0.1:9/v1",
                        roles=list(model_control.ROLES), ready=True, status="configured", min_gpu_mib=0)]
        store = version_store.VersionStore(root)
        model_control.ROOT = model_api.ROOT = application.BASE_DIR = root
        model_control.inventory = model_api.inventory = lambda **_: host
        model_api.versions = version_store.store = store
        model_api.METRICS_DIR = root / "dataset/performance"
        application.JOBS.clear()
        model_api.JOBS.clear()
        control = model_control.ModelControl(root / "data/settings.json")
        control.catalog = lambda **_: {"entries": entries, "servers": []}
        control.save("api", {role: "api:fixture" for role in model_control.ROLES})
        model_control.control = model_api.control = control

        settings_store = rag_settings.RagSettingsStore(root / "data/rag-settings.json")
        rag_settings.store = settings_store
        engine = Engine()
        # 로컬 14B 모델(문맥 8,192토큰)을 쓰는 장비처럼 보이게 한다.
        import ask_api
        ask_api._answer_models = lambda: {"local": True, "context_tokens": 8192, "chat_model": "qwen3:14b"}
        ask_api._ask_runtime = lambda style: (engine, {"rerank": False, **rag_settings.runtime_values(settings_store.load(), style, local=True)})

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

        with sync_playwright() as browser_api:
            browser = browser_api.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("dialog", lambda dialog: dialog.accept())
            base = f"http://127.0.0.1:{port}"

            def shot(name):
                if shots:
                    shots.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(shots / f"{name}.png"), full_page=True)

            # 1. 탭을 열면 기본값과 문맥 예산이 보인다.
            page.goto(base + "/?tab=admin")
            page.wait_for_selector("#rag-report_max_tokens")
            assert page.input_value("#rag-report_max_tokens") == "2500" and page.input_value("#rag-report_k") == "8"
            assert page.is_checked("#rag-figure_images") and page.is_disabled("#resetRagSettings")
            assert "기본값을 쓰고 있습니다" in page.inner_text("#ragSettingsState")
            assert "8,192" in page.inner_text("#ragBudgetModel") and page.locator(".budgetRow.error").count() == 0
            assert "문맥 안에 들어갑니다" in page.inner_text("#ragBudget")
            shot("1-defaults")

            # 2. 범위를 벗어난 값은 브라우저가 막고, 서로 맞지 않는 값은 서버가 한국어로 알려 준다. 둘 다 저장되지 않는다.
            page.fill("#rag-report_max_tokens", "1")
            page.click("#saveRagSettings")
            assert page.eval_on_selector("#rag-report_max_tokens", "e => !e.validity.valid") and not settings_store.customized()
            page.fill("#rag-report_max_tokens", "2500")
            page.fill("#rag-rerank_top", "100")
            page.click("#saveRagSettings")
            page.wait_for_selector("#ragSettingsMessage.error")
            assert "리랭킹 대상 수는 검색 후보 수 이하" in page.inner_text("#ragSettingsMessage") and not settings_store.customized()
            page.fill("#rag-rerank_top", "20")

            # 3. 보고서 길이를 늘려 저장한다. 문맥 안에 들어가는 조합이다(근거당 글자 수를 줄였다).
            page.fill("#rag-report_max_tokens", "3000")
            page.fill("#rag-context_chars_local_report", "600")
            page.fill("#rag-report_k", "7")
            page.click("#saveRagSettings")
            page.wait_for_function("document.getElementById('ragSettingsMessage').textContent.includes('다음 질문부터 적용')")
            saved = json.loads(settings_store.path.read_text())
            assert (saved["report_max_tokens"], saved["context_chars_local_report"], saved["report_k"]) == (3000, 600, 7)
            assert "변경됨" in page.inner_text("#ragSettingsFields") and page.is_enabled("#resetRagSettings")
            assert "3,000" in page.inner_text("#ragBudget") and page.locator(".budgetRow.error").count() == 0
            shot("2-saved")

            # 4. 다시 열어도 저장한 값이 남아 있고, 질문에 그 값이 쓰인다. 끊긴 답변은 화면에 알린다.
            page.goto(base + "/?tab=admin")
            page.wait_for_selector("#rag-report_max_tokens")
            assert page.input_value("#rag-report_max_tokens") == "3000"
            page.click('[data-tab="ask"]')
            page.fill("#question", "북한 특수작전군 병력 규모는?")
            page.click("#askBtn")
            page.wait_for_selector("#verifyWarn:not([hidden])")
            assert engine.calls[-1] == {"k": 7, "style": "report", "max_tokens": 3000, "context_chars": 600}
            warning = page.inner_text("#verifyWarn")
            assert "길이 상한(3,000토큰)" in warning and "관리자 설정" in warning
            shot("3-truncated-answer")

            # 5. 문맥을 넘는 값은 저장은 되지만 경고한다.
            page.click('[data-tab="admin"]')
            page.wait_for_selector("#rag-report_max_tokens")
            page.fill("#rag-report_max_tokens", "7000")
            page.click("#saveRagSettings")
            page.wait_for_selector("#ragSettingsMessage.error")
            assert "모델 문맥을 넘습니다" in page.inner_text("#ragSettingsMessage")
            assert page.locator(".budgetRow.error").count() == 1 and settings_store.load().report_max_tokens == 7000
            shot("4-over-budget")

            # 6. 기본값으로 되돌린다.
            page.click("#resetRagSettings")
            page.wait_for_function("document.getElementById('rag-report_max_tokens').value === '2500'")
            assert not settings_store.customized() and "기본값으로 되돌렸습니다" in page.inner_text("#ragSettingsMessage")
            assert page.locator(".budgetRow.error").count() == 0

            # 좁은 화면에서도 가로로 넘치지 않는다.
            page.set_viewport_size({"width": 390, "height": 800})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            shot("5-mobile")
            assert not errors, errors
            browser.close()
        server.should_exit = True
    print("e2e_settings: ok")


if __name__ == "__main__":
    main()

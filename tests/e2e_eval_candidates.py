"""Real Chromium + HTTP API: 평가 후보를 만들고, 근거와 대조해 고쳐 승인하거나 버린다. 승인한 것만 평가셋에 들어간다.

실행: .venv/bin/python tests/e2e_eval_candidates.py [스크린샷을 둘 폴더]
모델·색인은 쓰지 않는다(후보를 쓰는 모델은 가짜). 임시 폴더에서 돌며 실제 data/ 는 건드리지 않는다.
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
TEXT = "2026년 병장 봉급은 월 150만 원이다. 병 봉급은 단계적으로 인상해 왔으며, 장병 처우 개선의 핵심 과제로 추진한다. " * 4


def main():
    os.environ.pop("APP_API_TOKEN", None)
    import accounts
    import app as application
    import ask_api
    import chat_history
    import eval_candidates
    import eval_cases
    import model_api

    shots = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "data").mkdir()
        (root / "static").symlink_to(PROJECT / "static", target_is_directory=True)
        application.BASE_DIR = model_api.ROOT = root          # 시작 때 되살리는 작업 기록도 임시 폴더에서
        ask_api.warm = lambda: None                          # 실제 색인을 열지 않는다
        accounts.store = accounts.AccountStore(root / "users.db")
        chat_history.store = chat_history.ChatHistoryStore(root / "chat-history.db")
        eval_cases.store = eval_cases.EvalStore(root / "chat-history.db")
        eval_candidates.store = eval_candidates.CandidateStore(root / "chat-history.db")
        chunks = root / "chunks.jsonl"
        chunks.write_text(json.dumps({"chunk_id": "c1", "document_id": "d1", "title": "2026년 병 복지 길라잡이", "edition": "",
                                      "year": 2026, "content_type": "text", "section_path": "봉급", "page_start": 6, "page_end": 6,
                                      "lang": "ko", "text": TEXT}, ensure_ascii=False), encoding="utf-8")
        reply = '{"question": "2026년 병장 봉급은 얼마인가?", "answer": "월 150만 원이다."}'
        eval_candidates.local_generator = lambda: (chunks, lambda prompt: reply, "fixture-model")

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
            page = browser.new_context(viewport={"width": 1300, "height": 1000}).new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def shot(name):
                if shots:
                    shots.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(shots / f"{name}.png"), full_page=True)

            # 1. 계정 없는 설치를 이 기기에서 연다(관리자). 평가 탭에서 후보를 만든다.
            page.goto(base + "/?tab=eval")
            page.wait_for_selector("#candidateCounts:has-text('검토 대기')")
            page.fill("#candidateCount", "1")
            page.click("#generateCandidates")
            page.wait_for_function("document.getElementById('candidateProgress').textContent.includes('만든 후보 1개')")
            page.wait_for_selector("#candidateList .candidate")
            total = 1 + len(eval_candidates.REFUSAL_QUESTIONS)
            assert f"검토 대기 {total}개" in page.inner_text("#candidateCounts")

            # 2. 근거 원문이 보인다. 질문을 고쳐 승인하면 평가셋에 들어간다.
            generated = page.locator("#candidateList .candidate", has_text="2026년 병 복지 길라잡이")
            assert "월 150만 원" in generated.inner_text() and "답해야 함" in generated.inner_text()
            shot("1-candidates")
            generated.locator("input").first.fill("2026년 병장 월 봉급은?")
            generated.get_by_role("button", name="승인").click()
            page.wait_for_function("document.getElementById('candidateMessage').textContent.includes('승인했습니다')")
            page.wait_for_selector("#evalCases .jobRow:has-text('2026년 병장 월 봉급은?')")
            case_row = page.inner_text("#evalCases")
            assert "본문" in case_row and "승인 -" in case_row        # 계정 없는 설치의 관리자는 이름이 없다

            # 3. 답하지 말아야 할 질문 하나를 버린다. 버린 것은 평가셋에 들어가지 않는다.
            refusal = page.locator("#candidateList .candidate", has_text="답하지 않아야 함").first
            question = refusal.locator("input").first.input_value()
            refusal.locator("input").nth(1).fill("검토 테스트")
            refusal.get_by_role("button", name="버리기").click()
            page.wait_for_function("document.getElementById('candidateMessage').textContent.includes('버렸습니다')")
            assert f"검토 대기 {total - 2}개 · 승인 1개 · 버림 1개" in page.inner_text("#candidateCounts")
            assert question not in page.inner_text("#evalCases")
            shot("2-reviewed")

            # 4. 1차 검토 권장이 있으면 이유가 보이고, 확인한 뒤 한 번에 처리할 수 있다.
            pending = eval_candidates.store.items("pending")
            eval_candidates.store.suggest(pending[0]["id"], "approve", "[1차 검토] 자료에 답이 없음을 확인")
            eval_candidates.store.suggest(pending[1]["id"], "reject", "[1차 검토] 자료에 실제로 있음")
            page.click('[data-tab="ask"]')
            page.click('[data-tab="eval"]')
            page.wait_for_selector("#applySuggestions:not([hidden])")
            assert "(2개)" in page.inner_text("#applySuggestions")
            assert "1차 검토: 승인 권장 — [1차 검토] 자료에 답이 없음을 확인" in page.inner_text("#candidateList")
            page.on("dialog", lambda dialog: dialog.accept())
            page.click("#applySuggestions")
            page.wait_for_function("document.getElementById('candidateMessage').textContent.includes('2개를 처리')")
            assert f"검토 대기 {total - 4}개 · 승인 2개 · 버림 2개" in page.inner_text("#candidateCounts")

            cases = eval_cases.store.cases()
            assert [(c["question"], c["expect"]) for c in cases] == [("2026년 병장 월 봉급은?", "answer"), (pending[0]["question"], "refuse")]
            cases = cases[:1]
            assert [(c["question"], c["expect"], c["kind"]) for c in cases] == [("2026년 병장 월 봉급은?", "answer", "text")]
            assert {c["note"] for c in eval_candidates.store.items("rejected")} == {"검토 테스트", "[1차 검토] 자료에 실제로 있음"}
            assert not errors, errors
            browser.close()
        server.should_exit = True
    print("e2e_eval_candidates: OK")


if __name__ == "__main__":
    main()

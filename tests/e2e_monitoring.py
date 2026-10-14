"""Real Chromium + HTTP API: 운영 점검에서 경보가 생기면 관리자 화면 맨 위에 띠가 뜨고, 운영 상태 탭에 지표·서비스·기록이 보인다.
문제가 풀리면 띠가 사라지고 기록에 '풀림'이 남는다.

실행: .venv/bin/python tests/e2e_monitoring.py [스크린샷을 둘 폴더]
장비 상태(디스크·GPU·서비스)는 가짜로 바꿔 끼운다. 임시 폴더에서 돌며 실제 data/ 는 건드리지 않는다.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))


def main():
    os.environ.pop("APP_API_TOKEN", None)
    import accounts
    import app as application
    import ask_api
    import chat_history
    import eval_cases
    import model_api
    import monitoring
    import monitoring_api

    shots = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "data").mkdir()
        (root / "static").symlink_to(PROJECT / "static", target_is_directory=True)
        application.BASE_DIR = model_api.ROOT = monitoring_api.ROOT = root
        ask_api.warm = lambda: None
        accounts.store = accounts.AccountStore(root / "users.db")
        chat_history.store = chat_history.ChatHistoryStore(root / "chat-history.db")
        eval_cases.store = eval_cases.EvalStore(root / "chat-history.db")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        (root / "data/backup-status.json").write_text(json.dumps({"state": {"ok": True, "at": now}, "archive": {"ok": True, "at": now}}))
        disk = {"used": 90}
        monitoring._disk = lambda path: (100 * 2 ** 30, disk["used"] * 2 ** 30)
        monitoring._gpus = lambda: [{"index": 0, "name": "RTX 4090", "memory_used_mib": 2048, "memory_total_mib": 24564,
                                     "utilization_percent": 5, "temperature_c": 41}]
        monitoring._services = lambda: {name: {"enabled": True, "active": True, "restarts": 0} for name in ("web", "text", "vision", "rerank")}
        monitoring._http_ok = lambda url: True
        monitoring._budget = lambda: []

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

            # 1. 아직 점검하지 않았다: 띠가 그것을 알린다.
            page.goto(base + "/")
            page.wait_for_selector("#opsBanner:not([hidden])")
            assert "점검한 적이 없습니다" in page.inner_text("#opsBanner")

            # 2. 운영 상태 탭에서 지금 점검: 디스크 90% 경보, 지표 타일, 서비스, 날짜별 추세.
            page.click('[data-tab="ops"]')
            page.click("#opsCheckNow")
            page.wait_for_function("document.getElementById('opsChecked').textContent.includes('마지막 점검')")
            banner = page.inner_text("#opsBanner")
            assert "▲ 주의" in banner and "디스크 사용률 90.0%" in banner
            assert "▲ 주의" in page.inner_text("#opsAlerts")
            tiles = page.inner_text("#opsTiles")
            assert "디스크 /" in tiles and "90%" in tiles and "GPU 0 메모리" in tiles and "백업 (매일)" in tiles
            assert page.locator("#opsServices tr").count() == 4 and "● 정상" in page.inner_text("#opsServices")
            page.wait_for_selector("#opsDaily tr")
            assert page.locator("#opsDaily tr").count() == 7
            assert "생김" in page.inner_text("#opsHistory")
            shot("1-ops-alert")

            # 3. 문제가 풀리면 띠가 사라지고 기록에 '풀림'이 남는다.
            disk["used"] = 50
            page.click("#opsCheckNow")
            page.wait_for_selector("#opsBanner", state="hidden")
            assert "정상" in page.inner_text("#opsAlerts")
            page.wait_for_function("document.getElementById('opsHistory').textContent.includes('풀림')")
            shot("2-ops-ok")
            assert not errors, errors
            browser.close()
        server.should_exit = True
    print("e2e_monitoring: OK")


if __name__ == "__main__":
    main()

"""Real Chromium + HTTP APIs + real Qdrant versions; inference uses a local fixture server."""
from __future__ import annotations

import asyncio
import csv
import json
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pymupdf
import uvicorn
from playwright.sync_api import sync_playwright

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))


class Inference(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/embeddings":
            rows = request["input"]
            response = {"data": [{"index": i, "embedding": [1., 0., .5]} for i in range(len(rows))],
                        "usage": {"prompt_tokens": len(rows), "total_tokens": len(rows)}}
        else:
            response = {"choices": [{"message": {"content": "OCR fixture: Original policy page"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
        body = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def isolate_user_data(root: Path) -> None:
    """계정·대화 기록·평가셋을 임시 폴더로 바꾼다. 실제 data/ 에 계정이 있으면 로그인을 요구받고, 질문이 실제 기록에 남는다."""
    import accounts
    import chat_history
    import eval_cases
    accounts.store = accounts.AccountStore(root / "users.db")
    chat_history.store = chat_history.ChatHistoryStore(root / "chat-history.db")
    eval_cases.store = eval_cases.EvalStore(root / "chat-history.db")


def main():
    import os
    import app as application
    import model_api
    import model_control
    import version_store
    from models import CrawlConfig
    from performance import StageTimer, write_json
    timer = StageTimer()
    inference = ThreadingHTTPServer(("127.0.0.1", 0), Inference)
    threading.Thread(target=inference.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        isolate_user_data(root)
        (root / "static").symlink_to(PROJECT / "static", target_is_directory=True)
        (root / "build_vectordb.py").symlink_to(PROJECT / "build_vectordb.py")
        folder = root / "data/runs-recent/test-crawl"
        folder.mkdir(parents=True)
        pdf = pymupdf.open()
        pdf.new_page().insert_text((40, 60), "Original policy page")
        pdf.save(folder / "policy.pdf")
        pdf.close()
        document = {"status": "OK", "title": "2026 테스트 정책", "source_url": "https://source.invalid/1",
                    "attachments": [{"local_path": "policy.pdf", "display_title": "원문"}]}
        (folder / "documents.jsonl").write_text(json.dumps(document) + "\n")
        with (folder / "documents.csv").open("w") as out:
            writer = csv.DictWriter(out, fieldnames=["status", "title", "source_url", "attachment_count"])
            writer.writeheader()
            writer.writerow({"status": "OK", "title": document["title"], "source_url": document["source_url"], "attachment_count": 1})
        dataset = root / "dataset/fixture"
        dataset.mkdir(parents=True)
        (dataset / "chunks.jsonl").write_text(json.dumps({"chunk_id": "fixture", "title": document["title"], "text": "Original policy page",
            "embed_text": "Original policy page", "year": 2026, "page_start": 1, "page_end": 1, "source_path": str(folder / "policy.pdf")}) + "\n")
        endpoint = f"http://127.0.0.1:{inference.server_port}/v1"
        entries = [dict(id=f"api:{name}", model=name, label=name, provider="api", endpoint=endpoint,
                        roles=roles, ready=True, status="configured", min_gpu_mib=0)
                   for name, roles in [("fixture-embed-a", ["embedding"]), ("fixture-embed-b", ["embedding"]), ("fixture-vlm", ["chat", "vision", "ocr"])]]
        host = {"hostname": "fixture", "local_ai_allowed": False, "cpu": {"name": "fixture CPU", "physical_cores": 2, "logical_cores": 4, "utilization_percent": 1},
                "memory": {"used_gib": 1, "total_gib": 8}, "disk": {"free_gib": 10}, "gpu": {"devices": [], "message": "fixture CPU; API inference"}}
        store = version_store.VersionStore(root)
        model_control.ROOT = root
        model_control.inventory = lambda **_: host
        model_api.ROOT = root
        model_api.versions = store
        model_api.METRICS_DIR = root / "dataset/performance"
        model_api.inventory = lambda **_: host
        application.BASE_DIR = root
        application.JOBS.clear()
        model_api.JOBS.clear()
        model_api._pdf_cache = None
        model_api._pdf_stamp = None
        version_store.store = store
        control = model_control.ModelControl(root / "data/settings.json")
        control.catalog = lambda **_: {"entries": entries, "servers": []}
        choices = {r: "api:fixture-vlm" for r in model_control.ROLES}
        choices["embedding"] = "api:fixture-embed-a"
        control.save("api", choices)
        model_control.control = model_api.control = control
        os.environ["PYTHONPATH"] = str(PROJECT)
        os.environ["RAG_DATASET_DIR"] = str(dataset)
        os.environ["RAG_DB_DIR"] = str(root / "vectordb")
        job = application.Job("test-crawl", CrawlConfig(year_start=2022, year_end=2026, output_root=str(folder.parent)), folder)
        job.status = "COMPLETED"
        job.progress.update(processed=1, ok=1, attachments=1)
        application.persist_crawl(job)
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
            base = f"http://127.0.0.1:{port}"
            def get(path):
                response = page.request.get(base + path)
                assert response.ok, response.text()
                return response.json()
            def wait_ready(count):
                for _ in range(180):
                    records = get("/api/vector/versions")
                    assert not any(v["status"] == "failed" for v in records), records
                    if len([v for v in records if v["status"] == "ready"]) == count:
                        return records
                    time.sleep(.5)
                raise AssertionError("Index did not finish")
            page.goto(base + "/?tab=ocr")
            page.wait_for_function("document.querySelector('#ocrPreviewImage').naturalWidth > 0")
            page.fill("#ocrPageStart", "1")
            page.fill("#ocrPageEnd", "1")
            page.click("#startOCR")
            page.wait_for_selector(".ocrComparison pre")
            assert "Original policy page" in page.locator(".ocrComparison pre").inner_text()
            page.wait_for_function("document.querySelector('.ocrComparison img').naturalWidth > 0")
            page.click('[data-tab="vector"]')
            page.wait_for_selector('#vectorDataset option', state='attached')
            page.fill('#vectorName', '첫 버전')
            page.click('#createVector')
            first = wait_ready(1)[0]
            first_bytes = Path(first["path"], "index_metadata.json").read_bytes()
            page.click('#refreshVector')
            page.get_by_role('button', name='이 버전 사용', exact=True).first.click()
            page.wait_for_function("document.querySelector('#vectorMessage').textContent.includes('검색에 사용')")
            assert get('/api/rag/status')['database']['version_id'] == first['id']
            page.select_option('#vectorModel', 'api:fixture-embed-b')
            page.fill('#vectorName', '모델 변경 버전')
            page.click('#createVector')
            records = wait_ready(2)
            second = next(v for v in records if v['id'] != first['id'])
            rejected = page.request.post(base + f"/api/vector/versions/{second['id']}/activate", data={})
            assert rejected.status == 400
            page.click('[data-tab="models"]')
            page.select_option('#model-embedding', 'api:fixture-embed-b')
            page.click('#saveModels')
            page.wait_for_function("document.querySelector('#modelMessage').textContent.includes('설정') && !document.querySelector('#saveModels').disabled")
            page.click('[data-tab="vector"]')
            page.click('#refreshVector')
            page.locator('#vectorVersions .jobRow').filter(has_text='모델 변경 버전').get_by_role('button', name='이 버전 사용', exact=True).click()
            for _ in range(50):
                if get('/api/rag/status')['database'].get('version_id') == second['id']:
                    break
                time.sleep(.1)
            assert get('/api/rag/status')['database']['version_id'] == second['id']
            page.click('[data-tab="models"]')
            page.select_option('#model-embedding', 'api:fixture-embed-a')
            page.click('#saveModels')
            page.wait_for_function("!document.querySelector('#saveModels').disabled")
            assert get('/api/rag/status')['database']['version_id'] == first['id']
            assert Path(first['path'], 'index_metadata.json').read_bytes() == first_bytes
            page.select_option('#taskKind', 'index')
            page.wait_for_selector('#modelJobs .jobRow')
            page.locator('#modelJobs .jobRow').first.get_by_role('button', name='상세·메모').click()
            page.locator('#taskDetail textarea').fill('브라우저에서 저장한 작업 메모')
            page.locator('#taskDetail').get_by_role('button', name='이름·메모 저장').click()
            page.wait_for_function("document.querySelector('#taskDetail').textContent.includes('저장했습니다')")
            assert any(j.get('notes') == '브라우저에서 저장한 작업 메모' for j in get('/api/models/jobs'))
            page.click('[data-tab="crawl"]')
            page.locator('#crawlHistory button').first.click()
            page.locator('#crawlHistoryDetail textarea').fill('최근 자료 수집 기록')
            page.locator('#crawlHistoryDetail').get_by_role('button', name='이름·메모 저장').click()
            page.wait_for_function("document.querySelector('#crawlHistoryDetail').textContent.includes('저장했습니다')")
            application.JOBS.clear()
            model_api.JOBS.clear()
            with ThreadPoolExecutor(1) as executor:
                executor.submit(lambda: asyncio.run(application.restore_finished_crawls())).result()
                executor.submit(lambda: asyncio.run(model_api.restore_model_jobs())).result()
            page.reload()
            assert get('/api/jobs/test-crawl')['notes'] == '최근 자료 수집 기록'
            assert any(j.get('notes') == '브라우저에서 저장한 작업 메모' for j in get('/api/models/jobs'))
            assert get('/api/rag/status')['database']['version_id'] == first['id']
            page.set_viewport_size({'width': 390, 'height': 844})
            page.click('[data-tab="ocr"]')
            page.wait_for_function("document.querySelector('#ocrPreviewImage').naturalWidth > 0")
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'mobile overflow'
            assert not errors, errors
            browser.close()
        server.should_exit = True
        report = {'status': 'passed', 'inference': 'local HTTP fixture', 'vector_versions': 2,
                          'checks': ['original PNG/PDF', 'OCR side-by-side', 'real Qdrant model versions', 'activation model guard',
                                     'rollback and old DB preservation', 'task/crawl notes persistence', 'restart restoration', 'mobile layout'],
                          'resources': timer.finish()}
        report_dir = Path(os.environ.get('E2E_REPORT_DIR', str(PROJECT / 'dataset/performance/ui-management-20261010')))
        write_json(report_dir / 'e2e.json', report)
        print(json.dumps(report, ensure_ascii=False))
    inference.shutdown()


if __name__ == '__main__':
    main()

"""Verify the deployed UI with one real OCR page; store actual usage and screenshots."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from performance import StageTimer, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://100.98.199.102:8000")
    parser.add_argument("--out", type=Path, default=ROOT / "dataset/performance/ui-management-20261010")
    parser.add_argument("--ocr-job", help="Reuse an existing real OCR job when checking presentation changes")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    timer = StageTimer()
    report = {"url": args.url, "status": "running"}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(args.url + "/?tab=ocr")
            page.wait_for_function("document.querySelector('#ocrDocument').options.length > 1")
            docs = page.request.get(args.url + "/api/ocr/documents").json()
            document = next((d for d in docs if "2006" in d["title"] and d["pages"] >= 100), docs[0])
            pdf_page = 100 if document["pages"] >= 100 else 1
            page.select_option("#ocrDocument", document["id"])
            page.fill("#ocrPageStart", str(pdf_page))
            page.fill("#ocrPageEnd", str(pdf_page))
            page.locator("#ocrPageStart").dispatch_event("change")
            page.wait_for_function("document.querySelector('#ocrPreviewImage').naturalWidth > 0")
            if args.ocr_job:
                job_id = args.ocr_job
                page.evaluate("id => window.showOCRJob(id)", job_id)
            else:
                with page.expect_response(lambda response: response.url.endswith('/api/ocr/start') and response.request.method == 'POST') as response_info:
                    page.click("#startOCR")
                response = response_info.value
                assert response.ok, response.text()
                job_id = response.json()["id"]
            report['ocr_job_id'] = job_id
            print(json.dumps({"event": "ocr_started", "job_id": job_id, "document": document["name"], "page": pdf_page}, ensure_ascii=False), flush=True)
            for _ in range(180):
                job = page.request.get(args.url + f"/api/models/jobs/{job_id}").json()
                if job["status"] not in {'queued', 'running'}:
                    break
                time.sleep(.5)
            assert job["status"] == "complete", job.get("error", job)
            report.update(ocr_model=job['model'], ocr_resources=job['resources'], ocr_usage=job.get('api_usage'))
            page.wait_for_selector(".ocrComparison pre")
            page.wait_for_function("document.querySelector('.ocrComparison img').naturalWidth > 0")
            assert page.locator(".ocrComparison pre").inner_text().strip()
            page.locator("#ocrOutput").scroll_into_view_if_needed()
            page.screenshot(path=str(args.out / "ocr-desktop.png"), full_page=True)
            assert page.request.get(args.url + f"/api/ocr/documents/{document['id']}/pdf").headers['content-type'] == 'application/pdf'
            page.click('[data-tab="models"]')
            page.fill('#taskSearch', job_id)
            page.wait_for_selector('#modelJobs .jobRow')
            page.locator('#modelJobs .jobRow').get_by_role('button', name='상세·메모', exact=True).click()
            page.locator('#taskDetail input').fill(f"OCR 원문 비교 검증 · PDF {pdf_page}쪽")
            page.locator('#taskDetail textarea').fill('실제 GPU 모델로 수행한 웹 원문·OCR 비교 및 작업 기록 저장 검증.')
            page.locator('#taskDetail').get_by_role('button', name='이름·메모 저장').click()
            page.wait_for_function("document.querySelector('#taskDetail').textContent.includes('저장했습니다')")
            page.screenshot(path=str(args.out / 'task-history.png'), full_page=True)
            page.click('[data-tab="vector"]')
            page.wait_for_selector('#vectorVersions .jobRow')
            records = page.request.get(args.url + '/api/vector/versions').json()
            assert len(records) >= 3
            assert any(v['in_use'] and v['dimension'] == 2560 for v in records)
            page.locator('#vectorVersions .jobRow').first.get_by_role('button', name='상세·메모', exact=True).click()
            assert 'SHA256' in page.locator('#vectorDetail').inner_text()
            page.screenshot(path=str(args.out / 'vector-versions.png'), full_page=True)
            page.click('[data-tab="crawl"]')
            page.wait_for_selector('#crawlHistory tr')
            crawls = page.request.get(args.url + '/api/jobs').json()
            recent = next(c for c in crawls if c['config'].get('year_start') == 2022 and c['status'] == 'COMPLETED')
            page.fill('#crawlHistorySearch', recent['job_id'])
            page.locator('#crawlHistory button').click()
            page.locator('#crawlHistoryDetail').get_by_role('button', name='결과·로그 보기', exact=True).click()
            page.wait_for_function("document.querySelector('#resultTable tbody').children.length === 26")
            page.screenshot(path=str(args.out / 'crawl-history.png'), full_page=True)
            page.set_viewport_size({'width': 390, 'height': 844})
            for tab in ['ocr', 'vector', 'models', 'crawl']:
                page.click(f'[data-tab="{tab}"]')
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), f'{tab}: mobile overflow'
            page.click('[data-tab="ocr"]')
            page.screenshot(path=str(args.out / 'ocr-mobile.png'), full_page=True)
            page.reload()
            saved = page.request.get(args.url + f'/api/models/jobs/{job_id}').json()
            assert saved['notes'].startswith('실제 GPU 모델')
            assert not errors, errors
            report.update(status='passed', ocr_job_id=job_id, ocr_model=job['model'], ocr_resources=job['resources'],
                          ocr_usage=job.get('api_usage'), document=document, page=pdf_page, vector_versions=len(records),
                          crawl_records=len(crawls), browser_errors=errors, mobile_overflow=False)
            browser.close()
    except Exception as error:
        report.update(status='failed', error=f'{type(error).__name__}: {error}')
        raise
    finally:
        report['resources'] = timer.finish()
        write_json(args.out / 'verification.json', report)
        print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()

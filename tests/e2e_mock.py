from __future__ import annotations
import asyncio, io, json, shutil, sys, tempfile, threading
import os
# 수집 정책은 기관 레지스트리의 호스트만 허용한다. 모의 서버 주소를 임시 허용 호스트로 더한다.
os.environ.setdefault("CRAWL_ALLOWED_HOSTS", "127.0.0.1")
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crawler import run_crawl
import crawler as crawler_module
from dataset_builder import load_documents
from models import CrawlConfig
from storage import resolve_job_path


def pdf_bytes(text: str) -> bytes:
    bio = io.BytesIO()
    c = canvas.Canvas(bio)
    c.drawString(72, 780, text)
    c.drawString(72, 760, '1. Overview')
    c.drawString(72, 740, '2. Details')
    c.save()
    return bio.getvalue()

PDFS = {1: pdf_bytes('Policy document one'), 2: pdf_bytes('Policy document two'), 3: pdf_bytes('Policy document three')}

class H(BaseHTTPRequestHandler):
    years = {1: 2026, 2: 2026, 3: 2026}
    file_downloads = []
    def log_message(self, fmt, *args): pass
    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path == '/mnd/173/subview.do':
            page = int(q.get('pageIndex', ['1'])[0])
            if page == 1:
                body = '''<html><body><h1>정책자료집</h1>
                <a href="/cop/pblictn/selectPublicationUser.do?publicationSeq=1&pageIndex=1">정책문서 1</a>
                <a href="/cop/pblictn/selectPublicationUser.do?publicationSeq=2&pageIndex=1">정책문서 2</a>
                <a href="/mnd/173/subview.do?pageIndex=2">2</a></body></html>'''
            else:
                body = '''<html><body><h1>정책자료집</h1>
                <a href="/cop/pblictn/selectPublicationUser.do?publicationSeq=3&pageIndex=2">정책문서 3</a></body></html>'''
            self._html(body); return
        if u.path == '/cop/pblictn/selectPublicationUser.do':
            seq = int(q.get('publicationSeq',['1'])[0])
            body = f'''<html><body><h2>2026 테스트 정책자료 {seq}</h2>
            <div>발간부서: 국방부 테스트부서</div><div>발간일: {self.years[seq]}-10-0{seq}</div><div>카테고리: 테스트</div>
            <h3>내용 및 목차</h3><div>1. 개요<br>2. 주요 내용</div>
            <a href="/files/{seq}.pdf">PDF 다운로드</a>
            {('<a href="/files/2.hwp">HWP 다운로드</a>' if seq==2 else '')}
            </body></html>'''
            self._html(body); return
        if u.path.startswith('/files/') and u.path.endswith('.pdf'):
            self.file_downloads.append(u.path)
            seq = int(Path(u.path).stem)
            data = PDFS[seq]
            self.send_response(200); self.send_header('Content-Type','application/pdf')
            self.send_header('Content-Disposition', f'attachment; filename="policy_{seq}.pdf"')
            self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data); return
        if u.path == '/files/2.hwp':
            self.file_downloads.append(u.path)
            data = b'FAKE-HWP-FOR-DOWNLOAD-TEST'
            self.send_response(200); self.send_header('Content-Type','application/vnd.hancom.hwp')
            self.send_header('Content-Disposition','attachment; filename="policy_2.hwp"')
            self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data); return
        self.send_response(404); self.end_headers()
    def _html(self, s):
        data=s.encode('utf-8'); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)

async def main():
    extraction_calls = []
    original_extract = crawler_module.extract_any
    def tracked_extract(path):
        extraction_calls.append(str(path))
        return original_extract(path)
    crawler_module.extract_any = tracked_extract
    srv = ThreadingHTTPServer(('127.0.0.1',0), H); port=srv.server_address[1]
    t=threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    with tempfile.TemporaryDirectory() as td:
        out=Path(td)/'job'
        cfg=CrawlConfig(start_url=f'http://127.0.0.1:{port}/mnd/173/subview.do', output_root=td, max_pages=2, delay_sec=0.2, headless=True, convert_to_pdf=False, enable_rag=True, chunk_size=300, chunk_overlap=30)
        logs=[]
        async def emit(level,msg): logs.append((level,msg))
        async def prog(d): pass
        res=await run_crawl(cfg,out,asyncio.Event(),emit,prog)
        assert res['processed']==3, res
        assert (out/'documents.csv').exists()
        assert (out/'documents.jsonl').exists()
        assert (out/'rag_chunks.jsonl').exists()
        docs=[json.loads(x) for x in (out/'documents.jsonl').read_text(encoding='utf-8').splitlines()]
        assert len(docs)==3
        assert all(d['department']=='국방부 테스트부서' for d in docs)
        assert all(d['publication_date'].startswith('2026-10-0') for d in docs)
        assert sum(len(d['attachments']) for d in docs) >= 4
        assert all(d['original_text'] for d in docs)
        pdf_calls = [path for path in extraction_calls if path.endswith('.pdf')]
        assert len(pdf_calls) == len(set(pdf_calls)) == 3, pdf_calls
        print('E2E_OK', json.dumps(res, ensure_ascii=False))
        print('DOCS', len(docs), 'CHUNKS', len((out/'rag_chunks.jsonl').read_text(encoding='utf-8').splitlines()))
        print('LAST_LOGS', logs[-5:])

        # --- 경로 이식성: local_path가 job_dir 기준 상대경로로 저장되는지,
        #     dataset_builder.load_documents()가 그대로/작업 폴더를 옮긴 뒤에도 첨부를 찾는지 ---
        for d in docs:
            for a in d['attachments']:
                assert not Path(a['local_path']).is_absolute(), f"절대경로로 저장됨: {a['local_path']}"
                assert resolve_job_path(out, a['local_path']).exists()

        same_machine = load_documents(Path(td))
        assert len(same_machine) == 3, same_machine
        assert all(Path(a['local_path']).exists() for d in same_machine for a in d['attachments'])
        n_att_before = sum(len(d['attachments']) for d in same_machine)

        # 작업 폴더를 완전히 다른 경로·이름으로 옮긴다 (머신 이동/컨테이너 마운트 변경을 흉내낸다)
        with tempfile.TemporaryDirectory() as td2:
            moved_root = Path(td2) / 'moved_runs'
            moved_job = moved_root / 'different_job_name'
            shutil.copytree(out, moved_job)
            moved_docs = load_documents(moved_root)
            assert len(moved_docs) == 3, moved_docs
            n_att_after = sum(len(d['attachments']) for d in moved_docs)
            assert n_att_after == n_att_before, (n_att_after, n_att_before)
            for d in moved_docs:
                for a in d['attachments']:
                    assert Path(a['local_path']).exists(), a['local_path']
            print('MIGRATION_OK', n_att_after, 'attachments resolved after moving to', moved_job)
    # 목록 제목은 2026이어도 실제 발간일이 2021이면 첨부 요청 전에 제외한다.
    H.years = {1: 2026, 2: 2021, 3: 2022}
    H.file_downloads.clear()
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / 'recent'
        cfg = CrawlConfig(start_url=f'http://127.0.0.1:{port}/mnd/173/subview.do', output_root=td,
                          year_start=2022, year_end=2026, max_pages=2, delay_sec=0.2,
                          convert_to_pdf=False, enable_rag=True, chunk_size=300, chunk_overlap=30)
        res = await run_crawl(cfg, out, asyncio.Event())
        docs = [json.loads(line) for line in (out/'documents.jsonl').read_text().splitlines()]
        assert res['processed'] == 2 and res['year_filtered'] == 1 and res['failed'] == 0, res
        assert {d['publication_date'][:4] for d in docs} == {'2022', '2026'}
        assert '/files/2.pdf' not in H.file_downloads and '/files/2.hwp' not in H.file_downloads
        assert len((out/'filtered_documents.jsonl').read_text().splitlines()) == 1
        print('YEAR_FILTER_E2E_OK', json.dumps(res))
    srv.shutdown()

if __name__=='__main__': asyncio.run(main())

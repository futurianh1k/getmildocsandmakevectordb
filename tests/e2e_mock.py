from __future__ import annotations
import asyncio, io, json, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crawler import run_crawl
from models import CrawlConfig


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
            <div>발간부서: 국방부 테스트부서</div><div>발간일: 2026-10-0{seq}</div><div>카테고리: 테스트</div>
            <h3>내용 및 목차</h3><div>1. 개요<br>2. 주요 내용</div>
            <a href="/files/{seq}.pdf">PDF 다운로드</a>
            {('<a href="/files/2.hwp">HWP 다운로드</a>' if seq==2 else '')}
            </body></html>'''
            self._html(body); return
        if u.path.startswith('/files/') and u.path.endswith('.pdf'):
            seq = int(Path(u.path).stem)
            data = PDFS[seq]
            self.send_response(200); self.send_header('Content-Type','application/pdf')
            self.send_header('Content-Disposition', f'attachment; filename="policy_{seq}.pdf"')
            self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data); return
        if u.path == '/files/2.hwp':
            data = b'FAKE-HWP-FOR-DOWNLOAD-TEST'
            self.send_response(200); self.send_header('Content-Type','application/vnd.hancom.hwp')
            self.send_header('Content-Disposition','attachment; filename="policy_2.hwp"')
            self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data); return
        self.send_response(404); self.end_headers()
    def _html(self, s):
        data=s.encode('utf-8'); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)

async def main():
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
        print('E2E_OK', json.dumps(res, ensure_ascii=False))
        print('DOCS', len(docs), 'CHUNKS', len((out/'rag_chunks.jsonl').read_text(encoding='utf-8').splitlines()))
        print('LAST_LOGS', logs[-5:])
    srv.shutdown()

if __name__=='__main__': asyncio.run(main())

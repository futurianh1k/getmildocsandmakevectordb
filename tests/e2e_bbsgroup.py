"""Real Chromium + 가짜 bbsgroup 게시판: 고른 분류만, 쪽을 넘기며, 고정 공지는 한 번만, 첨부(download.do)를 받는다.

실행: .venv/bin/python tests/e2e_bbsgroup.py
국방부 '업무분야별 자료'(/mnd/74/subview.do)의 화면 구조(2026-10-14 실제 페이지로 확인)를 흉내 낸다. 실제 사이트에는 접속하지 않는다.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("CRAWL_ALLOWED_HOSTS", "127.0.0.1")
from reportlab.pdfgen import canvas  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crawler import run_crawl  # noqa: E402
from models import CrawlConfig  # noqa: E402

# 분류 번호 → (이름, 글 목록). 글: (글 ID, 제목, 작성일, 게시판 번호)
BOARD = {"1": ("일반", [("G1", "일반 공지", "2026.09.01", "100")]),
         "2": ("지침/제도", [(f"I_{n}", f"국방 지침 {n}", f"2026.08.{n:02d}", "200") for n in range(1, 13)]),
         "4": ("통계", [("S_1", "2025년 국방통계연보", "2026.07.01", "29525")])}
PINNED = ("P_1", "고정 공지: 자료 이용 안내", "2026.01.01", "300")   # 어느 분류·쪽에서도 맨 위에 나온다
PER_PAGE = 10


def pdf(text: str) -> bytes:
    out = io.BytesIO()
    c = canvas.Canvas(out)
    c.drawString(72, 780, text)
    c.save()
    return out.getvalue()


class Board(BaseHTTPRequestHandler):
    downloads: list[str] = []
    detail_views: list[str] = []

    def log_message(self, *args):
        pass

    def _send(self, body: bytes, kind: str, extra: dict | None = None):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u, q = urlparse(self.path), parse_qs(urlparse(self.path).query)
        if u.path == "/mnd/74/subview.do":
            seq, page = q.get("findClSeq", [""])[0], int(q.get("page", ["1"])[0])
            posts = BOARD[seq][1] if seq in BOARD else [p for _, (_, ps) in sorted(BOARD.items()) for p in ps]
            shown = [PINNED] + posts[(page - 1) * PER_PAGE: page * PER_PAGE]
            pages = (len(posts) + PER_PAGE - 1) // PER_PAGE
            cats = "".join(f"<li><a href=\"/bbsgroup/mnd/2/artclList.do\" onclick=\"jf_searchArtcl('findClSeq', '{s}'); return false;\"> "
                           f"{name} ({len(ps)}) </a></li>" for s, (name, ps) in BOARD.items())
            rows = "".join(f"<tr><td class=\"td-num\">1</td><td class=\"td-title\"><a href=\"/bbsgroup/mnd/2/{pid}/artclView.do\" "
                           f"onclick=\"jf_viewArtcl('mnd', '2', '{bbs}', '{pid}'); return false;\"><strong>{title}</strong></a></td>"
                           f"<td class=\"td-write\">홍길동</td><td class=\"td-date\">{date}</td></tr>"
                           for pid, title, date, bbs in shown)
            # 실제 사이트처럼 같은 쪽 링크가 숨겨진 것(모바일용)과 보이는 것 두 개 있다. 숨겨진 것이 먼저 나온다.
            hidden = "".join(f"<a style=\"display:none\" href=\"javascript:page_link('{n}')\">{n}</a>" for n in range(1, pages + 1))
            pager = hidden + "".join(f"<a href=\"javascript:page_link('{n}')\">{n}</a>" for n in range(1, pages + 1))
            body = f"""<html><body><h1>업무분야별 자료</h1>
              <form id="f" action="/bbsgroup/mnd/2/artclList.do"><input type="hidden" id="findClSeq" name="findClSeq" value="{seq}">
              <input type="hidden" id="page" name="page" value="{page}"></form>
              <ul class="cate"><li><a href="#">전체({sum(len(ps) for _, ps in BOARD.values())})</a></li>{cats}</ul>
              <table><tbody>{rows}</tbody></table><div class="paging">{pager}</div>
              <script>
                function jf_searchArtcl(k, v) {{ document.getElementById(k).value = v; document.getElementById('page').value = 1; document.getElementById('f').submit(); }}
                function page_link(n) {{ document.getElementById('page').value = n; document.getElementById('f').submit(); }}
                function jf_viewArtcl(a, b, c, d) {{ location.href = '/bbsgroup/mnd/2/' + d + '/artclView.do'; }}
              </script></body></html>"""
            return self._send(body.encode(), "text/html; charset=utf-8")
        if u.path == "/bbsgroup/mnd/2/artclList.do":                     # 실제처럼 폼 제출은 리다이렉트로 목록에 간다
            self.send_response(302)
            self.send_header("Location", "/mnd/74/subview.do?" + u.query)
            self.end_headers()
            return
        parts = u.path.strip("/").split("/")
        if u.path.endswith("/artclView.do"):
            pid = parts[3]
            self.detail_views.append(pid)
            post = next((p for _, ps in BOARD.values() for p in ps if p[0] == pid), PINNED)
            body = f"""<html><body><h2>{post[1]}</h2><div>작성자 : 총관리자 | 작성일 : {post[2]}</div>
              <div class="view-con">본문입니다.</div>
              <a href="/bbs/mnd/{post[3]}/F_{pid}/download.do">{post[1]}.pdf</a></body></html>"""
            return self._send(body.encode(), "text/html; charset=utf-8")
        if u.path.endswith("/download.do"):
            self.downloads.append(u.path)
            name = parts[3][2:]
            return self._send(pdf(f"Document {name}"), "application/pdf", {"Content-Disposition": f'attachment; filename="{name}.pdf"'})
        self.send_response(404)
        self.end_headers()


async def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Board)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "job"
        cfg = CrawlConfig(start_url=f"http://127.0.0.1:{port}/mnd/74/subview.do", output_root=td, category="지침/제도,통계",
                          delay_sec=0.2, convert_to_pdf=False, enable_rag=True, chunk_size=300, chunk_overlap=30)
        logs = []

        async def emit(level, message):
            logs.append((level, message))

        async def progress(_):
            pass
        result = await run_crawl(cfg, out, asyncio.Event(), emit, progress)
        if not (out / "documents.jsonl").exists():
            raise AssertionError(f"문서가 저장되지 않았다: {result} {logs[-12:]}")
        docs = [json.loads(line) for line in (out / "documents.jsonl").read_text(encoding="utf-8").splitlines()]
        titles = sorted(d["title"] for d in docs)
        wanted = sorted([t for _, t, _, _ in BOARD["2"][1]] + ["2025년 국방통계연보", PINNED[1]])
        assert titles == wanted, (titles, logs[-15:])                                 # 일반 분류는 받지 않는다. 고정 공지는 한 번
        assert "G1" not in Board.detail_views and Board.detail_views.count("P_1") == 1
        assert "I_12" in Board.detail_views                                            # 2쪽으로 넘어갔다
        assert sum(len(d["attachments"]) for d in docs) == len(docs) and len(Board.downloads) == len(docs)
        by_title = {d["title"]: d for d in docs}
        assert by_title["2025년 국방통계연보"]["category"] == "통계" and by_title["국방 지침 3"]["category"] == "지침/제도"
        assert by_title["국방 지침 3"]["publication_date"] == "2026.08.03"                 # 목록의 작성일 칸
        assert all("홍길동" not in d["department"] for d in docs)                       # 작성자(사람 이름)는 부서로 쓰지 않는다
        assert result["failed"] == 0, result
        print("e2e_bbsgroup: OK", json.dumps(result, ensure_ascii=False))
    server.shutdown()


if __name__ == "__main__":
    asyncio.run(main())

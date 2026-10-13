from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import re
import shutil
import time
from dataclasses import asdict
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Awaitable, Callable, Any
from urllib.parse import unquote, urljoin, urlparse

from playwright.async_api import async_playwright, BrowserContext, Page, TimeoutError as PlaywrightTimeoutError

from crawl_policy import CrawlBlocked, CrawlPolicy, build_policy, get_checked, route_handler
from llm import enrich_metadata
from models import CrawlConfig, AttachmentRecord, DocumentRecord
from rag import build_chunks, convert_office_to_pdf, extract_any, guess_toc, write_jsonl
from storage import (GENERIC_LABELS, append_global, load_completed_urls_in_runs, resolve_job_path, sanitize_filename,
                     save_document, sha256_file, to_job_relative, unique_path)

DETAIL_HINT = "selectPublicationUser.do"
PAGE_INDEX_RE = re.compile(r"(?:[?&])pageIndex=(\d+)", re.I)
# 국방부 정책자료집: 분류/문서/페이지 이동이 모두 javascript 폼 제출이다.
SEARCH_ARTCL_RE = re.compile(r"jf_searchArtcl\(\s*'(\d+)'")
ARTCL_VIEW_RE = re.compile(r"jf_artclView\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*\)")
CATEGORY_COUNT_RE = re.compile(r"\s*\(\d+\)\s*$")
FILE_EXT_RE = re.compile(r"\.(pdf|hwp|hwpx|doc|docx|xls|xlsx|ppt|pptx|txt|csv|zip)(?:$|[?#])", re.I)
WHITESPACE_RE = re.compile(r"\s+")
DOWNLOAD_WORDS = re.compile(r"(PDF|HWP|HWPX|첨부|다운로드|download|파일|원문)", re.I)
OFFICE_EXTS = {".hwp", ".hwpx", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx"}

Emit = Callable[[str, str], Awaitable[None]]
Progress = Callable[[dict[str, Any]], Awaitable[None]]


async def _noop_emit(level: str, message: str) -> None:
    pass


async def _noop_progress(data: dict[str, Any]) -> None:
    pass


def _clean(text: str) -> str:
    return WHITESPACE_RE.sub(" ", (text or "").strip())


def _parse_content_disposition(value: str) -> str:
    if not value:
        return ""
    # filename*=UTF-8''... 우선
    m = re.search(r"filename\*=([^']*)''([^;]+)", value, re.I)
    if m:
        try:
            return unquote(m.group(2).strip().strip('"'))
        except Exception:
            pass
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', value, re.I)
    if m:
        raw = m.group(1).strip()
        try:
            # 일부 공공사이트의 euc-kr/latin1 깨짐을 완화
            return raw.encode("latin1").decode("utf-8")
        except Exception:
            return unquote(raw)
    return ""


def _ext_from_response(url: str, content_type: str, filename: str, body: bytes) -> str:
    ext = Path(filename).suffix.lower() if filename else ""
    if ext:
        return ext
    m = FILE_EXT_RE.search(url)
    if m:
        return "." + m.group(1).lower()
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    mapping = {
        "application/pdf": ".pdf",
        "application/haansofthwp": ".hwp",
        "application/x-hwp": ".hwp",
        "application/vnd.hancom.hwp": ".hwp",
        "application/zip": ".zip",
        "text/plain": ".txt",
    }
    if ct in mapping:
        return mapping[ct]
    guess = mimetypes.guess_extension(ct or "") or ""
    if guess:
        return guess
    if body.startswith(b"%PDF-"):
        return ".pdf"
    if body.startswith(b"\xd0\xcf\x11\xe0"):
        return ".hwp"
    return ".bin"


def _meaningful_file_stem(label: str, original_name: str, post_title: str) -> str:
    label = _clean(label)
    normalized = label.lower().strip(" :[]()")
    if label and normalized not in GENERIC_LABELS and len(label) <= 120:
        # 버튼 뒤에 "다운로드"가 붙은 경우 제거
        label = re.sub(r"\s*(?:다운로드|download)\s*$", "", label, flags=re.I).strip()
        if label:
            return sanitize_filename(Path(label).stem)
    if original_name:
        return sanitize_filename(Path(original_name).stem)
    return sanitize_filename(post_title)


async def auto_scroll(page: Page) -> None:
    await page.evaluate(
        """
        async () => {
          const sleep = ms => new Promise(r => setTimeout(r, ms));
          let last = -1;
          for (let i=0; i<40; i++) {
            const h = Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
            window.scrollTo(0, h);
            await sleep(120);
            if (h === last) break;
            last = h;
          }
        }
        """
    )


async def scroll_down_for_list(page: Page, max_steps: int = 60, pause_ms: int = 220) -> None:
    """목록 페이지에서 게시물 DOM이 지연/스크롤 로딩되는 경우를 대비한 점진 스크롤.

    단순히 맨 아래로 한 번 점프하지 않고 viewport 단위로 내려가면서 DOM 갱신 시간을 준다.
    마지막에는 페이지 하단까지 이동하여 페이지네이션도 DOM/뷰포트에 들어오게 한다.
    """
    await page.evaluate(
        """
        async ({maxSteps, pauseMs}) => {
          const sleep = ms => new Promise(r => setTimeout(r, ms));
          window.scrollTo(0, 0);
          await sleep(pauseMs);

          let stable = 0;
          let lastHeight = 0;
          let lastY = -1;
          for (let i = 0; i < maxSteps; i++) {
            const doc = document.documentElement;
            const body = document.body;
            const height = Math.max(
              body ? body.scrollHeight : 0,
              doc ? doc.scrollHeight : 0
            );
            const viewport = Math.max(window.innerHeight || 0, 600);
            const nextY = Math.min(window.scrollY + Math.max(420, viewport * 0.80), height);
            window.scrollTo({top: nextY, behavior: 'auto'});
            await sleep(pauseMs);

            const newHeight = Math.max(
              body ? body.scrollHeight : 0,
              doc ? doc.scrollHeight : 0
            );
            const atBottom = window.scrollY + viewport >= newHeight - 8;
            if (newHeight === lastHeight && Math.abs(window.scrollY - lastY) < 2) {
              stable += 1;
            } else {
              stable = 0;
            }
            lastHeight = newHeight;
            lastY = window.scrollY;

            if (atBottom && stable >= 2) break;
          }

          const finalHeight = Math.max(
            document.body ? document.body.scrollHeight : 0,
            document.documentElement ? document.documentElement.scrollHeight : 0
          );
          window.scrollTo(0, finalHeight);
          await sleep(Math.max(pauseMs, 300));
        }
        """,
        {"maxSteps": max_steps, "pauseMs": pause_ms},
    )


async def extract_list_items(page: Page, page_no: int) -> list[dict]:
    raw = await page.locator("a").evaluate_all(
        """
        els => els.map((a, i) => ({
          i,
          text:(a.innerText||a.textContent||'').trim(),
          href:a.href||'', rawHref:a.getAttribute('href')||'',
          onclick:a.getAttribute('onclick')||'', title:a.getAttribute('title')||'',
          aria:a.getAttribute('aria-label')||'',
          imgAlt:(a.querySelector('img') && a.querySelector('img').getAttribute('alt')) || ''
        }))
        """
    )
    out, seen = [], set()
    for a in raw:
        href = (a.get("href") or "").strip()
        onclick = a.get("onclick") or ""
        detail_url = ""
        if DETAIL_HINT.lower() in href.lower():
            detail_url = href
        else:
            m = re.search(r"['\"]([^'\"]*selectPublicationUser\.do[^'\"]*)['\"]", onclick, re.I)
            if m:
                detail_url = urljoin(page.url, m.group(1).replace("&amp;", "&"))
        if not detail_url:
            continue
        if detail_url in seen:
            continue
        seen.add(detail_url)
        title = _clean(a.get("text") or a.get("title") or a.get("aria") or a.get("imgAlt") or "")
        if not title:
            # 카드 링크에 텍스트가 없으면 부모 주변 텍스트를 보조 사용
            try:
                txt = await page.locator("a").nth(int(a["i"])).evaluate("el => (el.parentElement && el.parentElement.innerText) || ''")
                title = _clean(txt)[:180]
            except Exception:
                title = "제목없음"
        out.append({"title": title or "제목없음", "detail_url": detail_url, "list_page": page_no})
    return out


async def discover_list_items_after_scroll(page: Page, page_no: int) -> list[dict]:
    """스크롤을 먼저 수행한 뒤 목록 게시물을 탐색한다.

    1차 점진 스크롤 후 탐색하고, 결과가 없으면 짧은 재대기 + 재스크롤을 한 번 더 수행한다.
    이는 게시판 카드/링크가 intersection observer, 이미지 lazy-load, 비동기 렌더링 뒤에
    DOM에 나타나는 사이트를 위한 fallback이다.
    """
    await scroll_down_for_list(page)
    items = await extract_list_items(page, page_no)
    if items:
        return items

    # 첫 스크롤에서 동적 렌더가 늦게 붙는 경우 재시도
    await page.wait_for_timeout(700)
    await scroll_down_for_list(page, max_steps=30, pause_ms=260)
    return await extract_list_items(page, page_no)


async def extract_title(page: Page, fallback: str) -> str:
    selectors = [
        ".viewCont .title strong",
        "main h1", "main h2", ".view-title", ".board-view-title", ".subject", ".title",
        "article h1", "article h2", "h1", "h2", "h3",
    ]
    bad = {"정책자료집", "내용 및 목차", "발간부서", "첨부파일"}
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for i in range(min(await loc.count(), 8)):
                x = loc.nth(i)
                if await x.is_visible():
                    t = _clean(await x.inner_text())
                    if t and t not in bad and 2 <= len(t) <= 250:
                        return t
        except Exception:
            continue
    return fallback


async def page_text(page: Page) -> str:
    try:
        return await page.locator("body").inner_text(timeout=5000)
    except Exception:
        return ""


def _find_labeled_value(text: str, labels: list[str]) -> str:
    lines = [_clean(x) for x in text.splitlines() if _clean(x)]
    for i, line in enumerate(lines):
        for label in labels:
            if line.startswith(label):
                rest = re.sub(rf"^{re.escape(label)}\s*[:：]?\s*", "", line).strip()
                if rest:
                    return rest[:300]
                if i + 1 < len(lines):
                    nxt = lines[i + 1]
                    # 값이 비어 있는 항목(예: "발간일 :") 뒤의 "조회수 : ..."를 값으로 오인하지 않는다.
                    if not re.match(r"^[가-힣A-Za-z][가-힣A-Za-z /·()_-]{0,30}\s*[:：]", nxt):
                        return nxt[:300]
    # 한 줄짜리 "발간부서 국방부..." 대응
    joined = "\n".join(lines)
    for label in labels:
        m = re.search(rf"{re.escape(label)}\s*[:：]?\s*([^\n]{{1,300}})", joined)
        if m:
            return m.group(1).strip()
    return ""


def _extract_toc_from_body(text: str) -> str:
    lines = [_clean(x) for x in text.splitlines()]
    for i, line in enumerate(lines):
        if re.fullmatch(r"내용\s*및\s*목차|목\s*차|contents?", line, re.I):
            buf = []
            for x in lines[i + 1 : i + 90]:
                if not x:
                    continue
                if re.match(r"^(발간부서|첨부파일|목록|이전글|다음글|담당부서)", x):
                    break
                buf.append(x)
            if buf:
                return "\n".join(buf)[:8000]
    return ""


async def extract_metadata_from_detail(page: Page, fallback_category: str) -> dict[str, str]:
    body = await page_text(page)
    department = _find_labeled_value(body, ["발간부서", "담당부서", "부서"])
    publication_date = _find_labeled_value(body, ["발간일", "발행일", "게시일", "등록일"])
    category = _find_labeled_value(body, ["카테고리", "분류"]) or ("" if fallback_category == "전체" else fallback_category)
    toc = _extract_toc_from_body(body)
    return {
        "department": department,
        "publication_date": publication_date,
        "category": category,
        "toc": toc,
        "page_text": body,
    }


async def discover_attachment_candidates(page: Page) -> list[dict]:
    selector = "a, button, input[type=button], input[type=submit]"
    raw = await page.locator(selector).evaluate_all(
        """
        els => els.map((el, i) => ({
          dom_index:i,
          tag:el.tagName,
          text:(el.innerText||el.textContent||el.value||'').trim(),
          href:el.href||el.getAttribute('href')||'',
          onclick:el.getAttribute('onclick')||'',
          download:el.getAttribute('download')||'',
          title:el.getAttribute('title')||'',
          aria:el.getAttribute('aria-label')||'',
          // <a><input value="PDF"></a> 처럼 링크 안의 버튼은 링크와 같은 첨부다.
          insideLink: el.tagName !== 'A' && !!(el.parentElement && el.parentElement.closest('a')),
          // 첨부 목록 항목의 이름 (예: <li><p>2022년 국방백서(본문)</p><div class="file-links">...)
          context: (() => {
            const li = el.closest('li');
            const p = li && li.querySelector('p');
            return p ? (p.innerText || '').trim() : '';
          })()
        }))
        """
    )
    out, seen = [], set()
    for el in raw:
        if el.get("insideLink"):
            continue
        label = _clean(el.get("text") or el.get("title") or el.get("aria") or el.get("download") or "")
        context = _clean(el.get("context") or "")
        if context and len(context) <= 120 and label.lower().strip(" :[]()") in GENERIC_LABELS:
            label = context
        href = (el.get("href") or "").strip()
        onclick = el.get("onclick") or ""
        direct_url = ""
        if href and not href.lower().startswith(("javascript:", "#")):
            if FILE_EXT_RE.search(href) or DOWNLOAD_WORDS.search(label) or re.search(r"download|fileDown|atch|attach", href, re.I):
                direct_url = urljoin(page.url, href)
        if not direct_url:
            m = re.search(r"['\"]((?:https?://|/)[^'\"]*(?:download|fileDown|atch|attach|\.(?:pdf|hwp|hwpx|docx?|xlsx?|pptx?))[^'\"]*)['\"]", onclick, re.I)
            if m:
                direct_url = urljoin(page.url, m.group(1).replace("&amp;", "&"))
        is_candidate = bool(direct_url or FILE_EXT_RE.search(href) or DOWNLOAD_WORDS.search(label) or re.search(r"download|fileDown|atch|attach", onclick, re.I))
        if not is_candidate:
            continue
        key = direct_url or f"idx:{el['dom_index']}:{label}"
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "dom_index": int(el["dom_index"]),
            "label": label,
            "direct_url": direct_url,
            "href": href,
        })
    return out


async def _save_response_attachment(context: BrowserContext, candidate: dict, detail_url: str, folder: Path, post_title: str, overwrite: bool, job_dir: Path,
                                    policy: CrawlPolicy | None = None) -> AttachmentRecord | None:
    url = candidate.get("direct_url") or ""
    if not url:
        return None
    try:
        if policy is not None:
            # context.request 는 route 를 거치지 않으므로 여기서 직접 정책을 적용한다(리다이렉트 단계마다 검사).
            r = await get_checked(context.request, url, policy, headers={"Referer": detail_url}, timeout=60_000)
        else:
            r = await context.request.get(url, headers={"Referer": detail_url}, timeout=60_000)
        if not r.ok:
            return None
        body = await r.body()
        ctype = (r.headers.get("content-type") or "").lower()
        # HTML 응답은 실제 다운로드가 아니라 중간 페이지일 가능성이 높다.
        if "text/html" in ctype and not body.startswith(b"%PDF-"):
            return None
        original = _parse_content_disposition(r.headers.get("content-disposition") or "")
        ext = _ext_from_response(url, ctype, original, body)
        stem = _meaningful_file_stem(candidate.get("label") or "", original, post_title)
        dest = folder / f"{stem}{ext}"
        if dest.exists() and not overwrite:
            if dest.stat().st_size == len(body):
                pass
            else:
                dest = unique_path(dest)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
        return AttachmentRecord(
            display_title=candidate.get("label") or stem,
            source_url=url,
            original_name=original or Path(urlparse(url).path).name,
            local_path=to_job_relative(dest, job_dir),
            extension=dest.suffix.lower(),
            content_type=ctype,
            size_bytes=dest.stat().st_size,
            sha256=sha256_file(dest),
        )
    except CrawlBlocked:
        raise   # 정책 차단은 '실패'가 아니다. 호출부가 사유를 남기고 클릭 방식으로 다시 시도하지 않는다.
    except Exception:
        return None


async def _click_attachment(page: Page, candidate: dict, folder: Path, post_title: str, overwrite: bool, job_dir: Path) -> AttachmentRecord | None:
    selector = "a, button, input[type=button], input[type=submit]"
    idx = candidate.get("dom_index")
    try:
        loc = page.locator(selector).nth(idx)
        if not await loc.is_visible():
            return None
        async with page.expect_download(timeout=12_000) as info:
            await loc.click(timeout=7000)
        dl = await info.value
        suggested = dl.suggested_filename or ""
        ext = Path(suggested).suffix.lower() or ("." + FILE_EXT_RE.search(candidate.get("href") or "").group(1).lower() if FILE_EXT_RE.search(candidate.get("href") or "") else ".bin")
        stem = _meaningful_file_stem(candidate.get("label") or "", suggested, post_title)
        dest = folder / f"{stem}{ext}"
        if dest.exists() and not overwrite:
            dest = unique_path(dest)
        await dl.save_as(str(dest))
        return AttachmentRecord(
            display_title=candidate.get("label") or stem,
            source_url=dl.url or candidate.get("href") or page.url,
            original_name=suggested,
            local_path=to_job_relative(dest, job_dir),
            extension=dest.suffix.lower(),
            content_type="",
            size_bytes=dest.stat().st_size,
            sha256=sha256_file(dest),
        )
    except Exception:
        return None


async def goto_next_page(page: Page, current_page: int, timeout_ms: int) -> bool:
    old_items = await discover_list_items_after_scroll(page, current_page)
    old_sig = "|".join(x["detail_url"] for x in old_items[:6])
    target = current_page + 1

    links = await page.locator("a").evaluate_all("els => els.map(a => ({href:a.href||'', text:(a.innerText||a.textContent||'').trim()}))")
    for a in links:
        m = PAGE_INDEX_RE.search(a.get("href") or "")
        if m and int(m.group(1)) == target:
            await page.goto(a["href"], wait_until="domcontentloaded", timeout=timeout_ms)
            await page.wait_for_timeout(500)
            new = await discover_list_items_after_scroll(page, target)
            return bool(new) and "|".join(x["detail_url"] for x in new[:6]) != old_sig

    # 숫자 페이지 버튼
    for role in ("link", "button"):
        try:
            loc = page.get_by_role(role, name=str(target), exact=True)
            for i in range(await loc.count()):
                x = loc.nth(i)
                if await x.is_visible():
                    await x.click(timeout=5000)
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
                    except PlaywrightTimeoutError:
                        pass
                    await page.wait_for_timeout(600)
                    new = await discover_list_items_after_scroll(page, target)
                    return bool(new) and "|".join(y["detail_url"] for y in new[:6]) != old_sig
        except Exception:
            pass

    # 다음 버튼 fallback
    for pat in (r"^다음$", r"다음\s*페이지", r"^>$", r"^›$", r"next"):
        try:
            loc = page.get_by_role("link", name=re.compile(pat, re.I))
            for i in range(await loc.count()):
                x = loc.nth(i)
                if await x.is_visible():
                    await x.click(timeout=5000)
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
                    except PlaywrightTimeoutError:
                        pass
                    await page.wait_for_timeout(600)
                    new = await discover_list_items_after_scroll(page, target)
                    return bool(new) and "|".join(y["detail_url"] for y in new[:6]) != old_sig
        except Exception:
            pass
    return False


# ---------------------------------------------------------------------------
# 국방부 정책자료집: 분류 선택 -> 스크롤 -> 문서 카드 하나씩 클릭
# ---------------------------------------------------------------------------

async def list_categories(page: Page) -> list[dict]:
    """분류 목록(전체 제외)을 화면 순서대로 반환한다."""
    raw = await page.locator("a[href*='jf_searchArtcl']").evaluate_all(
        "els => els.map(a => ({text:(a.innerText||a.textContent||'').trim(), href:a.getAttribute('href')||''}))"
    )
    out, seen = [], set()
    for a in raw:
        m = SEARCH_ARTCL_RE.search(a.get("href") or "")
        if not m or m.group(1) == "0" or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        label = _clean(a.get("text") or "")
        out.append({"cl_seq": m.group(1), "name": CATEGORY_COUNT_RE.sub("", label), "label": label})
    return out


def pick_categories(categories: list[dict], wanted: str) -> list[dict]:
    """'전체'면 모든 분류, 아니면 쉼표로 구분한 분류명/번호와 일치하는 분류만."""
    if not wanted or wanted.strip() == "전체":
        return categories
    names = {w.strip() for w in re.split(r"[,\n]", wanted) if w.strip()}
    return [c for c in categories if c["name"] in names or c["label"] in names or c["cl_seq"] in names]


async def _submit_and_wait(page: Page, locator, js_fallback: str, arg: str, timeout_ms: int) -> None:
    """링크를 클릭해 폼 제출 페이지 이동을 기다린다. 클릭이 안 되면 사이트 JS 함수를 직접 호출한다."""
    try:
        await locator.scroll_into_view_if_needed(timeout=5000)
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout_ms):
            await locator.click(timeout=5000)
    except Exception:
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout_ms):
            await page.evaluate(js_fallback, arg)
    await page.wait_for_timeout(500)


async def select_category(page: Page, category: dict, timeout_ms: int) -> None:
    link = page.locator(f"a[href*=\"jf_searchArtcl('{category['cl_seq']}')\"]").first
    await _submit_and_wait(page, link, "s => jf_searchArtcl(s)", category["cl_seq"], timeout_ms)


async def goto_card_page(page: Page, target: int, timeout_ms: int) -> bool:
    link = page.locator(f"a[href*=\"page_link('{target}')\"]")
    if await link.count() == 0:
        return False
    await _submit_and_wait(page, link.first, "p => page_link(p)", str(target), timeout_ms)
    return True


async def collect_card_items(page: Page, page_no: int) -> list[dict]:
    """현재 목록 화면의 문서 카드(jf_artclView 링크)를 화면 순서대로 수집한다."""
    raw = await page.locator("a[href*='jf_artclView']").evaluate_all(
        """
        els => els.map(a => {
          const t = a.querySelector('.title');
          const img = a.querySelector('img');
          const info = {};
          a.querySelectorAll('.detail li').forEach(li => {
            const k = ((li.querySelector('strong') || {}).innerText || '').trim();
            if (k) info[k] = (li.innerText || '').replace(k, '').trim();
          });
          return {
            href: a.getAttribute('href') || '',
            title: ((t ? t.innerText : '') || (img && img.getAttribute('alt')) || a.innerText || '').trim(),
            info,
          };
        })
        """
    )
    out, seen = [], set()
    for a in raw:
        m = ARTCL_VIEW_RE.search(a.get("href") or "")
        if not m or m.group(3) in seen:
            continue
        seen.add(m.group(3))
        site_id, fnct_no, seq = m.groups()
        info = a.get("info") or {}
        out.append({
            "title": _clean(a.get("title") or "")[:180] or "제목없음",
            # 문서 고유키: 분류와 무관하게 동일한 상세 URL
            "detail_url": urljoin(page.url, f"/pblictn/{site_id}/{fnct_no}/{seq}/artclView.do"),
            "artcl_seq": seq,
            "list_page": page_no,
            "author": _clean(info.get("저자", "")),
            "publication_date": _clean(info.get("발간일", "")),
        })
    return out


def _items_sig(items: list[dict]) -> str:
    return "|".join(x["artcl_seq"] for x in items)


async def click_card(page: Page, item: dict, timeout_ms: int) -> None:
    """목록에서 해당 문서 카드까지 스크롤한 뒤 클릭해 상세 화면으로 이동한다."""
    link = page.locator(f"a[href*='jf_artclView'][href*=\"'{item['artcl_seq']}')\"]").first
    await link.scroll_into_view_if_needed(timeout=5000)
    await page.wait_for_timeout(200)
    async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout_ms):
        await link.click(timeout=5000)
    await page.wait_for_timeout(400)


async def ensure_list_page(page: Page, category_url: str, page_no: int, sig: str, timeout_ms: int) -> bool:
    """상세 화면에서 원래 목록 화면(같은 분류/페이지)으로 돌아온다."""
    if _items_sig(await collect_card_items(page, page_no)) == sig:
        return True
    try:
        await page.go_back(wait_until="domcontentloaded", timeout=timeout_ms)
        await page.wait_for_timeout(400)
        if _items_sig(await collect_card_items(page, page_no)) == sig:
            return True
    except Exception:
        pass
    # 뒤로가기가 안 되면 분류 첫 화면에서 페이지를 다시 찾아간다.
    await page.goto(category_url, wait_until="domcontentloaded", timeout=timeout_ms)
    await page.wait_for_timeout(500)
    if page_no > 1:
        await goto_card_page(page, page_no, timeout_ms)
    return _items_sig(await collect_card_items(page, page_no)) == sig


# ---------------------------------------------------------------------------
# 상세 문서 처리 (공통)
# ---------------------------------------------------------------------------

async def process_detail(
    detail: Page,
    context: BrowserContext,
    item: dict,
    category: str,
    list_url: str,
    config: CrawlConfig,
    job_dir: Path,
    docs_root: Path,
    stop_event: asyncio.Event,
    emit: Emit,
    counters: dict[str, Any],
    policy: CrawlPolicy | None = None,
) -> str:
    """현재 열린 상세 화면에서 메타데이터/첨부/RAG 청크를 저장하고 상태를 반환한다."""
    await auto_scroll(detail)
    title = await extract_title(detail, item["title"])
    meta = await extract_metadata_from_detail(detail, category or config.category)
    if category:
        meta["category"] = category
    meta["department"] = meta["department"] or item.get("author", "")
    meta["publication_date"] = meta["publication_date"] or item.get("publication_date", "")
    if publication_year(meta["publication_date"]) is None and publication_year(item.get("publication_date", "")) is not None:
        meta["publication_date"] = item["publication_date"]
    if not year_allowed(config, meta["publication_date"], title):
        record_year_exclusion(job_dir, config, item, meta["publication_date"], title)
        await emit("INFO", f"연도 범위 제외 (발간연도 {publication_year(meta['publication_date'], title) or '미확인'}): {title}")
        return "FILTERED"
    doc_id = hashlib.sha1(item["detail_url"].encode("utf-8")).hexdigest()[:16]
    base = docs_root / sanitize_filename(category) if category else docs_root
    folder = base / sanitize_filename(title)
    folder.mkdir(parents=True, exist_ok=True)

    candidates = await discover_attachment_candidates(detail)
    await emit("INFO", f"첨부 후보 {len(candidates)}개: {title}")
    attachments: list[AttachmentRecord] = []
    seen_hashes = set()
    for cand in candidates:
        if stop_event.is_set():
            break
        try:
            att = await _save_response_attachment(context, cand, detail.url, folder, title, config.overwrite, job_dir, policy)
        except CrawlBlocked as blocked:
            counters["blocked"] = counters.get("blocked", 0) + 1
            await emit("WARN", f"수집 정책 차단: {blocked} ({cand.get('direct_url')})")
            continue
        if att is None:
            att = await _click_attachment(detail, cand, folder, title, config.overwrite, job_dir)
        if att and att.sha256 not in seen_hashes:
            seen_hashes.add(att.sha256)
            attachments.append(att)
            counters["attachments"] += 1
            await emit("INFO", f"첨부 저장: {Path(att.local_path).name}")
        elif att and att.local_path not in {a.local_path for a in attachments}:
            # 같은 내용의 중복 다운로드 파일은 남기지 않는다.
            resolve_job_path(job_dir, att.local_path).unlink(missing_ok=True)

    all_text_parts = []
    all_chunks = []
    attachment_pages = {}
    for att in attachments:
        path = resolve_job_path(job_dir, att.local_path)
        extraction_path = path
        if config.convert_to_pdf and path.suffix.lower() in OFFICE_EXTS:
            converted = await asyncio.to_thread(convert_office_to_pdf, path, folder / "converted_pdf")
            if converted:
                att.converted_pdf_path = to_job_relative(converted, job_dir)
                extraction_path = converted
                await emit("INFO", f"PDF 변환: {path.name} -> {converted.name}")
        await emit("INFO", f"원문 추출: {path.name}")
        pages = await asyncio.to_thread(extract_any, extraction_path)
        if not pages and extraction_path != path:
            pages = await asyncio.to_thread(extract_any, path)
        attachment_pages[att.local_path] = pages
        if pages:
            att.extraction_status = "OK"
            for pg in pages:
                if pg.get("text"):
                    all_text_parts.append(f"\n\n===== {path.name} / page {pg.get('page', 1)} =====\n{pg['text']}")
        else:
            att.extraction_status = "NO_TEXT_EXTRACTOR"

    original_text = "".join(all_text_parts).strip()
    toc = meta["toc"] or guess_toc(original_text[:60_000])
    enriched = {
        "department": meta["department"],
        "publication_date": meta["publication_date"],
        "category": meta["category"],
        "toc": toc,
    }
    if config.use_llm:
        await emit("INFO", f"{config.llm_provider} · {config.llm_model} 메타데이터 보강 실행")
        enriched = await enrich_metadata(
            config.llm_endpoint, config.llm_api_key, config.llm_model,
            title, enriched, meta["page_text"], original_text,
            provider=config.llm_provider,
        )

    # LLM 보강값으로 최종 청크 생성
    rag_path = folder / "rag_chunks.jsonl"
    if config.enable_rag:
        per_doc_chunks = []
        for att in attachments:
            path = resolve_job_path(job_dir, att.converted_pdf_path or att.local_path)
            pages = attachment_pages.get(att.local_path, [])
            if pages:
                per_doc_chunks.extend(build_chunks(
                    doc_id, title, enriched.get("department", ""), enriched.get("publication_date", ""),
                    enriched.get("category", ""), enriched.get("toc", ""), item["detail_url"],
                    path, pages, config.chunk_size, config.chunk_overlap,
                ))
        if per_doc_chunks:
            write_jsonl(rag_path, per_doc_chunks, append=False)
            write_jsonl(job_dir / "rag_chunks.jsonl", per_doc_chunks, append=True)
            all_chunks = per_doc_chunks
            counters["chunks"] += len(per_doc_chunks)

    status = "OK" if attachments else "FAILED"
    error = "" if attachments else "첨부 문서를 찾거나 다운로드하지 못했다."
    if attachments and any(a.extraction_status != "OK" for a in attachments):
        status = "PARTIAL"
        error = "일부 첨부의 텍스트 추출이 불가하다. 원본 파일은 저장되었다."

    original_text_path = folder / "original_text.txt"
    doc = DocumentRecord(
        document_id=doc_id,
        list_page=item["list_page"],
        title=title,
        department=enriched.get("department", ""),
        publication_date=enriched.get("publication_date", ""),
        category=enriched.get("category", ""),
        toc=enriched.get("toc", ""),
        source_url=item["detail_url"],
        list_url=list_url,
        attachments=attachments,
        original_text=original_text,
        original_text_path=to_job_relative(original_text_path, job_dir) if original_text else "",
        rag_chunks_path=to_job_relative(rag_path, job_dir) if all_chunks else "",
        status=status,
        error=error,
        downloaded_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    save_document(folder, doc)
    append_global(job_dir, doc)
    await emit("INFO" if status != "FAILED" else "ERROR", f"{status}: {title} / 첨부 {len(attachments)} / 청크 {len(all_chunks)}")
    return status


def publication_year(date: str, title: str = "") -> int | None:
    """발간일 우선. 조회수가 날짜 칸으로 잘못 추출된 경우 제목 연도로 보완한다."""
    for value in ("" if re.search(r"조회|열람", date or "") else date or "", title or ""):
        match = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", value)
        if match:
            return int(match.group(1))
    return None


def year_allowed(config: CrawlConfig, date: str, title: str) -> bool:
    if config.year_start is None:
        return True
    year = publication_year(date, title)
    return year is not None and config.year_start <= year <= config.year_end


def record_year_exclusion(job_dir: Path, config: CrawlConfig, item: dict, date: str, title: str) -> None:
    year = publication_year(date, title)
    with (job_dir / "filtered_documents.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"title": title, "source_url": item["detail_url"], "publication_date": date,
            "publication_year": year, "reason": "year_unknown" if year is None else "outside_range",
            "year_start": config.year_start, "year_end": config.year_end}, ensure_ascii=False) + "\n")


def _count_result(counters: dict[str, Any], status: str) -> None:
    if status == "FILTERED":
        counters["year_filtered"] = counters.get("year_filtered", 0) + 1
        return
    counters["processed"] += 1
    if status == "OK":
        counters["ok"] += 1
    elif status == "PARTIAL":
        counters["partial"] += 1
    else:
        counters["failed"] += 1


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------

async def _crawl_by_category(
    list_page: Page,
    context: BrowserContext,
    categories: list[dict],
    config: CrawlConfig,
    job_dir: Path,
    docs_root: Path,
    done_urls: set[str],
    counters: dict[str, Any],
    stop_event: asyncio.Event,
    emit: Emit,
    progress: Progress,
    policy: CrawlPolicy | None = None,
) -> None:
    """분류를 하나씩 선택하고, 목록을 스크롤하며 문서 카드를 하나씩 클릭해 처리한다."""
    timeout = config.timeout_ms

    def limit_reached() -> bool:
        return stop_event.is_set() or bool(config.max_items and counters["processed"] >= config.max_items)

    for ci, cat in enumerate(categories, 1):
        if limit_reached():
            break
        name = cat["name"]
        await emit("INFO", f"분류 선택 ({ci}/{len(categories)}): {cat['label']}")
        try:
            await list_page.goto(config.start_url, wait_until="domcontentloaded", timeout=timeout)
            await list_page.wait_for_timeout(500)
            await select_category(list_page, cat, timeout)
        except Exception as e:
            await emit("ERROR", f"분류 선택 실패: {name} - {e!r}")
            continue
        category_url = list_page.url

        page_no = 1
        while not limit_reached():
            counters["page"] = page_no
            await emit("INFO", f"[{name}] 목록 {page_no}페이지: 스크롤 다운하며 문서 탐색")
            await scroll_down_for_list(list_page)
            items = await collect_card_items(list_page, page_no)
            if not items:
                await emit("WARN", f"[{name}] {page_no}페이지에서 문서를 찾지 못했다.")
                break
            sig = _items_sig(items)
            list_url = list_page.url
            await emit("INFO", f"[{name}] 목록 {page_no}페이지: {len(items)}건")
            await progress({**counters, "current": f"{name} {page_no}페이지", "page_items": len(items)})

            returned = True
            for idx, item in enumerate(items, 1):
                if limit_reached():
                    break
                title = item["title"]
                if config.title_keywords and not any(word in title for word in config.title_keywords):
                    continue
                if config.year_start is not None and publication_year(item.get("publication_date", "")) is not None and not year_allowed(config, item["publication_date"], title):
                    record_year_exclusion(job_dir, config, item, item["publication_date"], title)
                    _count_result(counters, "FILTERED")
                    continue
                if item["detail_url"] in done_urls and not config.overwrite:
                    counters["skipped"] += 1
                    await emit("INFO", f"완료 이력 건너뜀: {title}")
                    continue
                if not await ensure_list_page(list_page, category_url, page_no, sig, timeout):
                    await emit("ERROR", f"[{name}] {page_no}페이지 목록으로 돌아오지 못해 이 분류를 중단한다.")
                    returned = False
                    break
                await progress({**counters, "current": title, "page_items": len(items)})
                await emit("INFO", f"[{name}] {page_no}페이지 {idx}/{len(items)} 문서 선택: {title}")
                try:
                    await click_card(list_page, item, timeout)
                    status = await process_detail(
                        list_page, context, item, name, list_url,
                        config, job_dir, docs_root, stop_event, emit, counters, policy,
                    )
                    done_urls.add(item["detail_url"])
                    _count_result(counters, status)
                except Exception as e:
                    _count_result(counters, "FAILED")
                    await emit("ERROR", f"처리 실패: {title} - {e!r}")
                finally:
                    await progress({**counters, "current": title, "page_items": len(items)})
                    if config.delay_sec > 0:
                        await asyncio.sleep(config.delay_sec)

            if not returned or limit_reached():
                break
            if config.max_pages and page_no >= config.max_pages:
                break
            try:
                if not await ensure_list_page(list_page, category_url, page_no, sig, timeout):
                    break
                if not await goto_card_page(list_page, page_no + 1, timeout):
                    break
            except Exception as e:
                await emit("WARN", f"[{name}] 다음 페이지 이동 실패: {e!r}")
                break
            if _items_sig(await collect_card_items(list_page, page_no + 1)) == sig:
                break
            page_no += 1
            if config.delay_sec > 0:
                await asyncio.sleep(config.delay_sec)
        await emit("INFO", f"분류 완료: {name}")


async def _crawl_by_links(
    list_page: Page,
    context: BrowserContext,
    config: CrawlConfig,
    job_dir: Path,
    docs_root: Path,
    done_urls: set[str],
    counters: dict[str, Any],
    stop_event: asyncio.Event,
    emit: Emit,
    progress: Progress,
    policy: CrawlPolicy | None = None,
) -> None:
    """분류 링크가 없는 사이트용: 상세 URL 링크를 새 탭으로 열어 처리한다."""
    if config.category and config.category != "전체":
        try:
            cat = list_page.get_by_text(config.category, exact=True)
            for i in range(await cat.count()):
                if await cat.nth(i).is_visible():
                    await cat.nth(i).click(timeout=5000)
                    await list_page.wait_for_timeout(700)
                    await emit("INFO", f"카테고리 선택: {config.category}")
                    break
        except Exception as e:
            await emit("WARN", f"카테고리 선택 실패, 전체 목록에서 계속: {e!r}")

    page_no = 1
    visited = set()
    while not stop_event.is_set():
        counters["page"] = page_no
        await emit("INFO", f"목록 {page_no}페이지: 게시물 탐색 전 스크롤 다운 시작")
        items = await discover_list_items_after_scroll(list_page, page_no)
        if not items:
            await emit("WARN", f"{page_no}페이지에서 스크롤 후에도 상세 링크를 찾지 못했다.")
            break
        sig = "|".join(x["detail_url"] for x in items)
        if sig in visited:
            await emit("INFO", "이미 방문한 목록이 반복되어 종료한다.")
            break
        visited.add(sig)
        await emit("INFO", f"목록 {page_no}페이지: {len(items)}건")
        await progress({**counters, "current": f"목록 {page_no}페이지", "page_items": len(items)})

        for item in items:
            if stop_event.is_set():
                break
            if config.max_items and counters["processed"] >= config.max_items:
                break
            if config.title_keywords and not any(word in item["title"] for word in config.title_keywords):
                continue
            if item["detail_url"] in done_urls and not config.overwrite:
                counters["skipped"] += 1
                await emit("INFO", f"완료 이력 건너뜀: {item['title']}")
                continue

            detail = await context.new_page()
            detail.set_default_timeout(config.timeout_ms)
            title = item["title"]
            try:
                await progress({**counters, "current": title, "page_items": len(items)})
                await emit("INFO", f"상세 열기: {item['detail_url']}")
                await detail.goto(item["detail_url"], wait_until="domcontentloaded", timeout=config.timeout_ms)
                await detail.wait_for_timeout(400)
                status = await process_detail(
                    detail, context, item, "", list_page.url,
                    config, job_dir, docs_root, stop_event, emit, counters, policy,
                )
                done_urls.add(item["detail_url"])
                _count_result(counters, status)
            except Exception as e:
                _count_result(counters, "FAILED")
                await emit("ERROR", f"처리 실패: {title} - {e!r}")
            finally:
                await detail.close()
                await progress({**counters, "current": title, "page_items": len(items)})
                if config.delay_sec > 0:
                    await asyncio.sleep(config.delay_sec)

        if stop_event.is_set() or (config.max_items and counters["processed"] >= config.max_items):
            break
        if config.max_pages and len(visited) >= config.max_pages:
            break
        moved = await goto_next_page(list_page, page_no, config.timeout_ms)
        if not moved:
            await emit("INFO", "다음 목록 페이지가 없어 종료한다.")
            break
        page_no += 1
        if config.delay_sec > 0:
            await asyncio.sleep(config.delay_sec)


async def run_crawl(
    config: CrawlConfig,
    job_dir: Path,
    stop_event: asyncio.Event,
    emit: Emit = _noop_emit,
    progress: Progress = _noop_progress,
    policy: CrawlPolicy | None = None,
) -> dict[str, Any]:
    policy = policy or build_policy(config.delay_sec)
    start = await policy.check(config.start_url)
    if not start.allowed:
        # 우회하지 않는다. 사유를 남기고 작업을 실패로 끝낸다.
        await emit("ERROR", f"수집 정책 차단: {start.reason}")
        raise CrawlBlocked(start.reason)
    job_dir.mkdir(parents=True, exist_ok=True)
    docs_root = job_dir / "documents"
    docs_root.mkdir(parents=True, exist_ok=True)
    # 같은 출력 폴더의 이전 작업들에서 첨부까지 저장 완료된 문서는 다시 받지 않는다.
    done_runs = {} if config.overwrite else load_completed_urls_in_runs(job_dir.parent)
    done_urls = set(done_runs)
    counters = {"processed": 0, "ok": 0, "partial": 0, "failed": 0, "skipped": 0, "year_filtered": 0, "attachments": 0, "chunks": 0, "page": 1}
    await emit("INFO", f"작업 폴더: {job_dir}")
    if config.year_start is not None:
        await emit("INFO", f"수집 범위: {config.year_start}~{config.year_end}년 (발간일 우선, 없으면 제목 연도; 미확인 제외)")
    if config.overwrite:
        await emit("INFO", "덮어쓰기 모드: 기존 수집 이력과 관계없이 모두 다시 수집한다.")
    else:
        await emit("INFO", f"기존 완료 문서: {len(done_urls)}건 (작업 {len(set(done_runs.values()))}개) - 건너뜀 대상")

    async with async_playwright() as p:
        launch_args = {"headless": config.headless}
        # 서버/컨테이너에 Playwright 번들 Chromium이 없을 때 시스템 Chromium 사용
        if not Path.home().joinpath(".cache/ms-playwright").exists() and Path("/usr/bin/chromium").exists():
            launch_args["executable_path"] = "/usr/bin/chromium"
            launch_args["args"] = ["--no-sandbox", "--disable-dev-shm-usage"]
        try:
            browser = await p.chromium.launch(**launch_args)
        except Exception:
            if Path("/usr/bin/chromium").exists():
                browser = await p.chromium.launch(headless=config.headless, executable_path="/usr/bin/chromium", args=["--no-sandbox", "--disable-dev-shm-usage"])
            else:
                raise
        context = await browser.new_context(
            accept_downloads=True,
            locale="ko-KR",
            timezone_id="Asia/Seoul",
            user_agent=policy.user_agent,
        )
        blocked_logs: set[asyncio.Task] = set()

        def on_blocked(message: str) -> None:
            counters["blocked"] = counters.get("blocked", 0) + 1
            task = asyncio.ensure_future(emit("WARN", f"수집 정책 차단: {message}"))
            blocked_logs.add(task)
            task.add_done_callback(blocked_logs.discard)

        await context.route("**/*", route_handler(policy, on_blocked))
        list_page = await context.new_page()
        list_page.set_default_timeout(config.timeout_ms)
        await emit("INFO", f"목록 접속: {config.start_url}")
        await list_page.goto(config.start_url, wait_until="domcontentloaded", timeout=config.timeout_ms)
        await list_page.wait_for_timeout(800)

        all_categories = await list_categories(list_page)
        args = (config, job_dir, docs_root, done_urls, counters, stop_event, emit, progress, policy)
        if all_categories:
            categories = pick_categories(all_categories, config.category)
            await emit("INFO", f"분류 {len(all_categories)}개 발견, 수집 대상 {len(categories)}개: " + ", ".join(c["name"] for c in categories))
            if not categories:
                await emit("WARN", f"'{config.category}'와 일치하는 분류가 없다. 사용 가능: " + ", ".join(c["name"] for c in all_categories))
            await _crawl_by_category(list_page, context, categories, *args)
        else:
            await emit("INFO", "분류 링크가 없어 상세 링크 방식으로 수집한다.")
            await _crawl_by_links(list_page, context, *args)

        await browser.close()

    if stop_event.is_set():
        await emit("WARN", "사용자 중지 요청으로 작업을 종료했다.")
    else:
        await emit("INFO", "수집 작업이 완료되었다.")
    await progress({**counters, "current": "종료"})
    return counters

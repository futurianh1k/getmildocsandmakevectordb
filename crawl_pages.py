"""국방부 정책자료집 목록·상세 페이지 탐색(Playwright): 스크롤, 목록 항목, 분류·카드 페이지 이동, 제목·메타데이터."""
from __future__ import annotations

import re
from urllib.parse import urljoin

from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError

DETAIL_HINT = "selectPublicationUser.do"
PAGE_INDEX_RE = re.compile(r"(?:[?&])pageIndex=(\d+)", re.I)
# 국방부 정책자료집: 분류/문서/페이지 이동이 모두 javascript 폼 제출이다.
SEARCH_ARTCL_RE = re.compile(r"jf_searchArtcl\(\s*'(\d+)'")
ARTCL_VIEW_RE = re.compile(r"jf_artclView\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*\)")
CATEGORY_COUNT_RE = re.compile(r"\s*\(\d+\)\s*$")
WHITESPACE_RE = re.compile(r"\s+")


def _clean(text: str) -> str:
    return WHITESPACE_RE.sub(" ", (text or "").strip())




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

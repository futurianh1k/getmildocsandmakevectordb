"""국방부 'bbsgroup' 형식 게시판(예: 업무분야별 자료 /mnd/74/subview.do) 탐색: 분류, 목록 행, 쪽 넘김.

이 형식은 정책자료집과 화면 구조가 다르다(2026-10-14 실제 페이지로 확인).
- 분류: <a onclick="jf_searchArtcl('findClSeq', '2')"> 지침/제도 (123) </a>
- 목록 행: 표의 <tr>. <td class="td-title"><a href="/bbsgroup/mnd/2/I_12881794/artclView.do" onclick="jf_viewArtcl(…)">,
  <td class="td-write">작성자</td>, <td class="td-date">2026.09.08</td>
- 작성자 칸은 사람 이름(예: 담당자, '총관리자')이라 쓰지 않는다. 기존 처리는 작성자를 '부서'로 채우는데, 개인 이름이 부서로 색인되기 때문이다.
- 쪽 넘김: <a href="javascript:page_link('2')">
- 첨부: /bbs/mnd/<게시판번호>/<파일ID>/download.do (상세 화면, 기존 첨부 처리가 맡는다)
"""
from __future__ import annotations

import re
from urllib.parse import urljoin

from playwright.async_api import Page

CATEGORY_RE = re.compile(r"jf_searchArtcl\(\s*'findClSeq'\s*,\s*'(\d+)'\s*\)")
COUNT_RE = re.compile(r"\s*\((\d[\d,]*)\)\s*$")
DATE_RE = re.compile(r"작성일\s*:?\s*(\d{4}[.\-]\d{1,2}[.\-]\d{1,2})")
PLAIN_DATE_RE = re.compile(r"\d{4}[.\-]\d{1,2}[.\-]\d{1,2}")


async def is_bbsgroup(page: Page) -> bool:
    return await page.locator("a[onclick*='jf_viewArtcl'], a[onclick*=\"jf_searchArtcl('findClSeq'\"]").count() > 0


async def categories(page: Page) -> list[dict]:
    """[{name, seq, count}]. '전체'는 분류가 아니므로 뺀다."""
    found = []
    for a in await page.locator("a[onclick*='findClSeq']").all():
        match = CATEGORY_RE.search(await a.get_attribute("onclick") or "")
        if not match:
            continue
        text = " ".join((await a.inner_text()).split())
        count = COUNT_RE.search(text)
        found.append({"name": COUNT_RE.sub("", text).strip(), "seq": match.group(1),
                      "count": int(count.group(1).replace(",", "")) if count else None})
    return found


def pick(found: list[dict], wanted: str) -> list[dict]:
    """wanted: 쉼표로 나눈 분류 이름("지침/제도,통계"). 비었거나 '전체'면 모든 분류."""
    names = [w.strip() for w in (wanted or "").split(",") if w.strip() and w.strip() != "전체"]
    if not names:
        return found
    return [c for c in found if c["name"] in names]


ROW_SELECTOR = "a[onclick*='jf_viewArtcl']"


async def _settle(page: Page, timeout_ms: int) -> None:
    """폼 제출 뒤에는 리다이렉트가 따라온다. 수집 정책(crawl_policy.route_handler)은 리다이렉트 목적지도 검사하려고
    이를 다음 이동으로 바꾸므로 이동이 두 번 일어난다. 목록 행이 있는 최종 화면이 열릴 때까지 기다린다."""
    await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    await page.wait_for_selector(ROW_SELECTOR, state="attached", timeout=timeout_ms)
    await page.wait_for_load_state("networkidle", timeout=timeout_ms)


async def select(page: Page, seq: str, timeout_ms: int) -> None:
    """사이트의 분류 함수로 목록을 바꾼다(폼 제출이라 페이지가 다시 열린다)."""
    link = page.locator(f"a[onclick*=\"jf_searchArtcl('findClSeq', '{seq}')\"]").first
    async with page.expect_navigation(wait_until="commit", timeout=timeout_ms):
        await link.click()
    await _settle(page, timeout_ms)


async def items(page: Page, page_no: int = 1) -> list[dict]:
    """목록의 글: [{title, detail_url, publication_date, author, list_page}]. 같은 글이 두 번(고정 공지 등) 나오면 한 번만."""
    rows = await page.evaluate("""() => [...document.querySelectorAll("a[onclick*='jf_viewArtcl']")].map(a => {
        const row = a.closest('tr, li') || a.parentElement;
        const cell = row ? row.querySelector('.td-date') : null;
        return {title: (a.innerText || '').trim(), href: a.getAttribute('href') || '', row: (row ? row.innerText : ''),
                date: cell ? cell.innerText.trim() : ''};
    })""")
    seen, out = set(), []
    for r in rows:
        url = urljoin(page.url, r["href"])
        if not r["title"] or "artclView" not in url or url in seen:
            continue
        seen.add(url)
        cell = PLAIN_DATE_RE.fullmatch(r.get("date") or "")
        labeled = DATE_RE.search(r["row"])
        date = cell.group(0) if cell else labeled.group(1) if labeled else ""
        out.append({"title": " ".join(r["title"].split()), "detail_url": url, "publication_date": date.replace("-", "."),
                    "author": "", "list_page": page_no})
    return out


async def next_page(page: Page, current: int, timeout_ms: int) -> bool:
    """다음 쪽(page_link('n+1'))으로 간다. 없으면 False.
    같은 쪽 링크가 숨겨진 것(모바일용)과 보이는 것 두 개 있어(실제 사이트, 10쪽 → 11쪽의 '다음'), 링크를 누르지 않고
    사이트의 page_link 함수를 직접 부른다."""
    target = current + 1
    if not await page.locator(f"a[href=\"javascript:page_link('{target}')\"]").count():
        return False
    async with page.expect_navigation(wait_until="commit", timeout=timeout_ms):
        await page.evaluate("n => page_link(String(n))", target)
    await _settle(page, timeout_ms)
    return True

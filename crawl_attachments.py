"""상세 페이지의 첨부 찾기와 저장: 내려받기 응답·클릭 다운로드, 파일 이름·확장자 결정."""
from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from playwright.async_api import BrowserContext, Page

from crawl_policy import CrawlBlocked, CrawlPolicy, get_checked
from models import AttachmentRecord
from crawl_pages import _clean
from storage import GENERIC_LABELS, sanitize_filename, sha256_file, to_job_relative, unique_path


FILE_EXT_RE = re.compile(r"\.(pdf|hwp|hwpx|doc|docx|xls|xlsx|ppt|pptx|txt|csv|zip)(?:$|[?#])", re.I)
DOWNLOAD_WORDS = re.compile(r"(PDF|HWP|HWPX|첨부|다운로드|download|파일|원문)", re.I)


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

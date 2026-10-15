from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Any

from playwright.async_api import async_playwright, BrowserContext, Page

from crawl_policy import CrawlBlocked, CrawlPolicy, build_policy, route_handler
from llm import enrich_metadata
from models import CrawlConfig, AttachmentRecord, DocumentRecord
from rag import build_chunks, convert_office_to_pdf, extract_any, guess_toc, write_jsonl
from storage import (append_global, load_completed_urls_in_runs, resolve_job_path, sanitize_filename,
                     save_document, to_job_relative)
from crawl_pages import (auto_scroll, click_card, collect_card_items, discover_list_items_after_scroll, ensure_list_page,
                         extract_metadata_from_detail, extract_title, goto_card_page, goto_next_page, list_categories,
                         pick_categories, scroll_down_for_list, select_category, _items_sig)
import crawl_bbsgroup as bbsgroup
from crawl_attachments import discover_attachment_candidates, _click_attachment, _save_response_attachment

OFFICE_EXTS = {".hwp", ".hwpx", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx"}

Emit = Callable[[str, str], Awaitable[None]]
Progress = Callable[[dict[str, Any]], Awaitable[None]]


async def _noop_emit(level: str, message: str) -> None:
    pass


async def _noop_progress(data: dict[str, Any]) -> None:
    pass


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


async def _open_and_process(context: BrowserContext, item: dict, category: str, list_url: str, page_items: int,
                            config: CrawlConfig, job_dir: Path, docs_root: Path, done_urls: set[str], counters: dict[str, Any],
                            stop_event: asyncio.Event, emit: Emit, progress: Progress, policy: CrawlPolicy | None) -> None:
    """상세 링크 하나를 새 탭으로 열어 처리한다. 제목 조건·완료 이력에 걸리면 열지 않는다."""
    if config.title_keywords and not any(word in item["title"] for word in config.title_keywords):
        return
    if item["detail_url"] in done_urls and not config.overwrite:
        counters["skipped"] += 1
        await emit("INFO", f"완료 이력 건너뜀: {item['title']}")
        return
    detail = await context.new_page()
    detail.set_default_timeout(config.timeout_ms)
    title = item["title"]
    try:
        await progress({**counters, "current": title, "page_items": page_items})
        await emit("INFO", f"상세 열기: {item['detail_url']}")
        await detail.goto(item["detail_url"], wait_until="domcontentloaded", timeout=config.timeout_ms)
        await detail.wait_for_timeout(400)
        status = await process_detail(detail, context, item, category, list_url,
                                      config, job_dir, docs_root, stop_event, emit, counters, policy)
        done_urls.add(item["detail_url"])
        _count_result(counters, status)
    except Exception as e:
        _count_result(counters, "FAILED")
        await emit("ERROR", f"처리 실패: {title} - {e!r}")
    finally:
        await detail.close()
        await progress({**counters, "current": title, "page_items": page_items})
        if config.delay_sec > 0:
            await asyncio.sleep(config.delay_sec)


async def _crawl_bbsgroup(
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
    """bbsgroup 형식 게시판(업무분야별 자료 등): 고른 분류마다 쪽을 넘기며 글을 처리한다(crawl_bbsgroup.py)."""
    found = await bbsgroup.categories(list_page)
    chosen = bbsgroup.pick(found, config.category)
    await emit("INFO", "분류 " + ", ".join(f"{c['name']}({c['count']})" for c in found) +
               " · 수집 대상 " + (", ".join(c["name"] for c in chosen) or "없음"))
    if not chosen:
        await emit("WARN", f"'{config.category}'와 일치하는 분류가 없다.")
        return
    for cat in chosen:
        if stop_event.is_set() or (config.max_items and counters["processed"] >= config.max_items):
            break
        try:
            await _crawl_bbsgroup_category(list_page, context, cat, config, job_dir, docs_root, done_urls, counters,
                                           stop_event, emit, progress, policy)
        except Exception as e:   # 한 분류의 실패(쪽 넘김 등)가 다른 분류의 수집을 막지 않는다
            await emit("ERROR", f"분류 처리 실패: {cat['name']} - {e!r}")
            counters["category_failed"] = counters.get("category_failed", 0) + 1


async def _crawl_bbsgroup_category(list_page: Page, context: BrowserContext, cat: dict, config: CrawlConfig, job_dir: Path,
                                   docs_root: Path, done_urls: set[str], counters: dict[str, Any], stop_event: asyncio.Event,
                                   emit: Emit, progress: Progress, policy: CrawlPolicy | None) -> None:
    """한 분류: 선택하고 쪽을 넘기며 글을 처리한다."""
    await bbsgroup.select(list_page, cat["seq"], config.timeout_ms)
    await emit("INFO", f"분류 선택: {cat['name']} ({cat['count']}건)")
    page_no, seen = 1, set()
    while not stop_event.is_set():
        counters["page"] = page_no
        rows = [r for r in await bbsgroup.items(list_page, page_no) if r["detail_url"] not in seen]
        await emit("INFO", f"{cat['name']} 목록 {page_no}쪽: 새 글 {len(rows)}건")
        if not rows:
            break
        seen.update(r["detail_url"] for r in rows)
        for item in rows:
            if stop_event.is_set() or (config.max_items and counters["processed"] >= config.max_items):
                break
            await _open_and_process(context, item, cat["name"], list_page.url, len(rows), config, job_dir, docs_root,
                                    done_urls, counters, stop_event, emit, progress, policy)
        if stop_event.is_set() or (config.max_items and counters["processed"] >= config.max_items):
            break
        if config.max_pages and page_no >= config.max_pages:
            break
        if not await bbsgroup.next_page(list_page, page_no, config.timeout_ms):
            await emit("INFO", f"{cat['name']}: 마지막 쪽")
            break
        page_no += 1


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
            if stop_event.is_set() or (config.max_items and counters["processed"] >= config.max_items):
                break
            await _open_and_process(context, item, "", list_page.url, len(items), config, job_dir, docs_root,
                                    done_urls, counters, stop_event, emit, progress, policy)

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
        if await bbsgroup.is_bbsgroup(list_page):
            await emit("INFO", "bbsgroup 형식 게시판(분류 · 쪽 넘김)으로 수집한다.")
            await _crawl_bbsgroup(list_page, context, *args)
        elif all_categories:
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

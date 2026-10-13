"""텍스트 층이 없거나 깨진 PDF 페이지를 Qwen3-VL로 OCR해 페이지별 Markdown으로 저장한다.

- 대상(--kind scanned, 기본): dataset_builder가 고르는 파일 중 글자가 거의 없는 페이지(30자 미만)가 절반 이상인 파일
- 대상(--kind garbled): 글자층은 있지만 글꼴 문제로 글자가 깨져 뽑히는 페이지. 그 페이지만 OCR하고,
  dataset_builder는 나머지 페이지에 PDF 글자를 그대로 쓴다(meta.json 의 "mode": "pages").
- 출력: dataset/ocr/<파일 sha256 앞 16자>/p0001.md ... (이미 있는 페이지는 건너뛰므로 중단 후 이어서 실행 가능)
- 1960년대 국한문 혼용 문서에서 VLM이 한국어 조사 자리에 일본어 가나(の·が·を…)를 쓰는 오류가 있어 자동으로 바로잡는다.
- dataset_builder.py가 다음 빌드 때 이 Markdown으로 장·절·항 구조와 표 청크를 만든다.

사용: python ocr_scanned.py [--concurrency 8] [--files 1967] [--limit 20] [--kind scanned|garbled|all]
로컬 GPU: --endpoint http://127.0.0.1:8100/v1 --endpoint http://127.0.0.1:8101/v1
           --model Qwen/Qwen3-VL-8B-Instruct --concurrency 2
환경변수: OCR_ENDPOINTS(쉼표 구분), OCR_MODEL, OCR_API_KEY. RAG의 LLM 설정과 별개다.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pymupdf

from dataset_builder import load_documents, select_files
from models import DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT
from text_quality import garbled_ratio

VLM_MODEL = "furiosa-ai/Qwen3-VL-32B-Instruct"
DPI = 150
TEXT_MIN_CHARS = 30
# 쪽의 글자 가운데 깨진 글자가 이 비율을 넘으면 그 쪽을 OCR 한다. 조금 섞인 쪽은 PDF 글자가 더 정확하다.
GARBLED_PAGE_RATIO = 0.05
KINDS = {"scanned": ("file",), "garbled": ("pages",), "all": ("file", "pages")}
OCR_DIR = Path("dataset/ocr")

PROMPT = """이 이미지는 스캔한 국방 정책 문서의 한 페이지다. 페이지의 글자를 빠짐없이 그대로 옮긴다.
- 읽는 순서대로, 문단은 빈 줄로 구분한다. 장·편 제목은 '# ', 절 제목은 '## ', 그 아래 소제목은 '### '로 표시한다.
- 표는 Markdown 표로 옮기고, 표 바로 위에 표 제목(예: 도표 2-1-5 …)을 한 줄로 쓴다. 그림·사진은 [그림: 한 줄 설명]으로 표시한다.
- 쪽번호와 머리말·꼬리말은 뺀다. 한자는 그대로 둔다. 한국어 문서이므로 조사·어미는 한글로 쓴다. 추측해서 고치지 않는다.
옮긴 글만 출력한다."""

# 한국어 조사 자리에 끼어든 일본어 가나 → 한글 (앞이 한글·한자일 때만)
KANA_FIX = {"の": "의", "が": "가", "を": "를", "は": "는", "に": "에", "と": "와", "も": "도", "で": "에서"}
KANA_RE = re.compile(r"(?<=[가-힣一-鿿])([のがをはにとをもで])")
KANA_ANY_RE = re.compile(r"[぀-ヿ]")


def fix_kana(text: str) -> tuple[str, int]:
    n = 0

    def repl(m: re.Match) -> str:
        nonlocal n
        n += 1
        return KANA_FIX[m.group(1)]
    return KANA_RE.sub(repl, text), n


def scanned_pages(doc) -> list[int]:
    """글자가 거의 없는 페이지 번호(1부터)."""
    return [i + 1 for i, p in enumerate(doc) if len(p.get_text().strip()) < TEXT_MIN_CHARS]


def is_scanned_file(doc) -> bool:
    return len(doc) > 0 and len(scanned_pages(doc)) >= len(doc) * 0.5


def garbled_pages(doc) -> list[int]:
    """글자층이 깨진 페이지 번호(1부터)."""
    return [i + 1 for i, p in enumerate(doc) if garbled_ratio(p.get_text()) >= GARBLED_PAGE_RATIO]


def classify(doc) -> tuple[str, list[int]] | None:
    """OCR 방식과 대상 쪽. ("file", 쪽들): 스캔 문서라 파일 전체를 OCR 결과로 대체한다.
    ("pages", 쪽들): 일부 쪽만 깨져 그 쪽만 OCR 한다. None: OCR 이 필요 없다."""
    if is_scanned_file(doc):
        return "file", scanned_pages(doc)
    pages = garbled_pages(doc)
    return ("pages", pages) if pages else None


def ocr_key(f: dict) -> str:
    return (f.get("sha256") or "")[:16] or re.sub(r"\W", "_", f["name"])[:40]


def find_targets(runs: Path, name_filter: str = "", kinds: tuple[str, ...] = ("file",)) -> list[dict]:
    out = []
    for d in load_documents(runs):
        for f in select_files(d, include_en=False):
            if name_filter and name_filter not in f["name"]:
                continue
            with pymupdf.open(f["path"]) as doc:
                found = classify(doc)
                if found and found[0] in kinds:
                    out.append({"title": d.get("title", ""), "name": f["name"], "path": str(f["path"]),
                                "key": ocr_key(f), "pages": found[1], "n_pages": len(doc), "mode": found[0]})
    return out


async def ocr_page(client: httpx.AsyncClient, path: str, pno: int, *,
                   endpoint: str = DEFAULT_LLM_ENDPOINT, model: str = VLM_MODEL,
                   dpi: int = DPI, max_tokens: int = 6000) -> tuple[str, int]:
    with pymupdf.open(path) as doc:
        png = doc[pno - 1].get_pixmap(dpi=dpi).tobytes("png")
    body = {"model": model, "max_tokens": max_tokens, "temperature": 0,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
                {"type": "text", "text": PROMPT}]}]}
    last = None
    for attempt in range(3):
        try:
            r = await client.post(f"{endpoint.rstrip('/')}/chat/completions", json=body)
            r.raise_for_status()
            choice = r.json()["choices"][0]
            if choice.get("finish_reason") == "length":
                raise RuntimeError("OCR 출력이 잘렸다. --max-tokens와 서버의 context 길이를 늘려 다시 실행한다.")
            text = (choice["message"].get("content") or "").strip()
            text = re.sub(r"^```(?:markdown)?\s*|\s*```$", "", text)
            if not text.strip():
                raise ValueError("OCR 응답이 비어 있다.")
            return fix_kana(text)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            last = e
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError(f"OCR 실패: {last!r}")


def _endpoints(explicit: list[str] | None) -> list[str]:
    values = explicit if explicit is not None else (os.getenv("OCR_ENDPOINTS") or DEFAULT_LLM_ENDPOINT).split(",")
    endpoints = list(dict.fromkeys(value.strip().rstrip("/") for value in values if value.strip()))
    if not endpoints or any(urlsplit(ep).scheme not in {"http", "https"} or not urlsplit(ep).netloc for ep in endpoints):
        raise ValueError("OCR endpoint는 http(s) URL이어야 한다.")
    return endpoints


def _headers(endpoint: str, api_key: str | None) -> dict[str, str]:
    # OCR 키를 지정하지 않은 로컬 서버로 Furiosa 기본 키를 보내지 않는다.
    if api_key is None:
        api_key = os.getenv("OCR_API_KEY")
    if api_key is None:
        api_key = DEFAULT_LLM_API_KEY if endpoint == DEFAULT_LLM_ENDPOINT.rstrip("/") else ""
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


async def run(runs: Path, concurrency: int, name_filter: str, limit: int, *,
              endpoints: list[str] | None = None, model: str | None = None,
              ocr_dir: Path | None = None, dpi: int = DPI, max_tokens: int = 6000,
              api_key: str | None = None, kinds: tuple[str, ...] = ("file",)) -> dict:
    if concurrency < 1 or dpi < 1 or max_tokens < 1 or limit < 0:
        raise ValueError("concurrency/dpi/max_tokens는 양수, limit는 0 이상이어야 한다.")
    endpoints = _endpoints(endpoints)
    model = model or os.getenv("OCR_MODEL") or VLM_MODEL
    ocr_dir = ocr_dir if ocr_dir is not None else OCR_DIR
    targets = find_targets(runs, name_filter, kinds)
    jobs = []
    for t in targets:
        out = ocr_dir / t["key"]
        out.mkdir(parents=True, exist_ok=True)
        # 재개할 때 이전 페이지들의 모델/DPI 기록을 덮어쓰지 않는다.
        if not (out / "meta.json").exists():
            (out / "meta.json").write_text(json.dumps({k: v for k, v in t.items() if k != "pages"} |
                                                      {"ocr_pages": t["pages"], "model": model, "dpi": dpi},
                                                      ensure_ascii=False, indent=2), encoding="utf-8")
        jobs += [(t, p) for p in t["pages"] if not (out / f"p{p:04d}.md").exists()]
    if limit:
        jobs = jobs[:limit]
    total_pages = sum(len(t["pages"]) for t in targets)
    print(f"대상 파일 {len(targets)}개, OCR 대상 {total_pages}페이지, 이번 처리 {len(jobs)}페이지", flush=True)
    print(f"OCR 모델: {model}, 서버 {len(endpoints)}개, 총 동시 처리 {concurrency}개", flush=True)
    if concurrency < len(endpoints):
        print("  주의: 모든 서버를 쓰려면 --concurrency를 서버 수 이상으로 설정한다.", flush=True)

    stats = {"ok": 0, "failed": 0, "kana_fixed": 0, "kana_left_pages": 0}
    t0 = time.time()
    # 한 프로세스가 공유 목록에서 페이지를 배분한다. 두 OCR 프로세스가 같은 캐시를
    # 동시에 훑어 중복 처리하는 일을 피하고, 빠른 서버가 다음 페이지를 바로 가져간다.
    pending = iter(jobs)
    async with AsyncExitStack() as stack:
        clients = [await stack.enter_async_context(httpx.AsyncClient(timeout=600, headers=_headers(ep, api_key)))
                   for ep in endpoints]

        async def worker(client: httpx.AsyncClient, endpoint: str) -> None:
            for t, pno in pending:
                try:
                    text, fixed = await ocr_page(client, t["path"], pno, endpoint=endpoint,
                                                 model=model, dpi=dpi, max_tokens=max_tokens)
                    out = ocr_dir / t["key"]
                    (out / f"p{pno:04d}.json").write_text(json.dumps(
                        {"model": model, "endpoint": endpoint, "dpi": dpi, "max_tokens": max_tokens},
                        ensure_ascii=False, indent=2), encoding="utf-8")
                    # 중단으로 반만 쓰인 Markdown을 완료된 페이지로 재사용하지 않는다.
                    tmp = out / f"p{pno:04d}.md.tmp"
                    tmp.write_text(text, encoding="utf-8")
                    tmp.replace(out / f"p{pno:04d}.md")
                    stats["ok"] += 1
                    stats["kana_fixed"] += fixed
                    stats["kana_left_pages"] += bool(KANA_ANY_RE.search(text))
                except Exception as e:
                    stats["failed"] += 1
                    print(f"  실패 {t['name']} p.{pno}: {e}", flush=True)
                done = stats["ok"] + stats["failed"]
                if done % 25 == 0 or done == len(jobs):
                    el = time.time() - t0
                    eta = el / done * (len(jobs) - done) if done else 0
                    print(f"  {done}/{len(jobs)} ({el / 60:.0f}분 경과, 남은 예상 {eta / 3600:.1f}시간)", flush=True)
        await asyncio.gather(*(worker(clients[i % len(clients)], endpoints[i % len(endpoints)])
                               for i in range(min(concurrency, len(jobs)))))
    stats["seconds"] = round(time.time() - t0, 1)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default="data/runs")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--files", default="", help="파일명에 이 문자열이 있는 것만")
    ap.add_argument("--limit", type=int, default=0, help="이번에 처리할 최대 페이지 수(시험용)")
    ap.add_argument("--endpoint", action="append", help="OpenAI 호환 base URL. GPU 서버마다 반복 지정")
    ap.add_argument("--model", help="OCR 모델 ID (기본: OCR_MODEL 환경변수 또는 기존 Furiosa 모델)")
    ap.add_argument("--out", type=Path, default=OCR_DIR, help="OCR 캐시 폴더. 품질 비교는 별도 폴더 사용")
    ap.add_argument("--dpi", type=int, default=DPI, help="PDF 렌더링 DPI (기본: 150)")
    ap.add_argument("--max-tokens", type=int, default=6000, help="페이지당 최대 출력 토큰")
    ap.add_argument("--kind", choices=sorted(KINDS), default="scanned",
                    help="scanned: 글자층 없는 스캔 문서(기본), garbled: 글자층이 깨진 쪽, all: 둘 다")
    a = ap.parse_args()
    print(json.dumps(asyncio.run(run(Path(a.runs), a.concurrency, a.files, a.limit,
                                    endpoints=a.endpoint, model=a.model, ocr_dir=a.out,
                                    dpi=a.dpi, max_tokens=a.max_tokens, kinds=KINDS[a.kind])), ensure_ascii=False))


if __name__ == "__main__":
    main()

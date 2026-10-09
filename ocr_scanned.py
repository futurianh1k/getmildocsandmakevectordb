"""텍스트 층이 없는 스캔 PDF 페이지를 Qwen3-VL로 OCR해 페이지별 Markdown으로 저장한다.

- 대상: dataset_builder가 고르는 파일 중 글자가 거의 없는 페이지(30자 미만)가 절반 이상인 파일
- 출력: dataset/ocr/<파일 sha256 앞 16자>/p0001.md ... (이미 있는 페이지는 건너뛰므로 중단 후 이어서 실행 가능)
- 1960년대 국한문 혼용 문서에서 VLM이 한국어 조사 자리에 일본어 가나(の·が·を…)를 쓰는 오류가 있어 자동으로 바로잡는다.
- dataset_builder.py가 다음 빌드 때 이 Markdown으로 장·절·항 구조와 표 청크를 만든다.

사용: python ocr_scanned.py [--concurrency 8] [--files 1967] [--limit 20]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import time
from pathlib import Path

import httpx
import pymupdf

from dataset_builder import load_documents, select_files
from models import DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT

VLM_MODEL = "furiosa-ai/Qwen3-VL-32B-Instruct"
DPI = 150
TEXT_MIN_CHARS = 30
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


def ocr_key(f: dict) -> str:
    return (f.get("sha256") or "")[:16] or re.sub(r"\W", "_", f["name"])[:40]


def find_targets(runs: Path, name_filter: str = "") -> list[dict]:
    out = []
    for d in load_documents(runs):
        for f in select_files(d, include_en=False):
            if name_filter and name_filter not in f["name"]:
                continue
            doc = pymupdf.open(f["path"])
            if is_scanned_file(doc):
                out.append({"title": d.get("title", ""), "name": f["name"], "path": str(f["path"]),
                            "key": ocr_key(f), "pages": scanned_pages(doc), "n_pages": len(doc)})
    return out


async def ocr_page(client: httpx.AsyncClient, path: str, pno: int) -> tuple[str, int]:
    png = pymupdf.open(path)[pno - 1].get_pixmap(dpi=DPI).tobytes("png")
    body = {"model": VLM_MODEL, "max_tokens": 6000, "temperature": 0,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
                {"type": "text", "text": PROMPT}]}]}
    last = None
    for attempt in range(3):
        try:
            r = await client.post(f"{DEFAULT_LLM_ENDPOINT.rstrip('/')}/chat/completions", json=body)
            r.raise_for_status()
            text = (r.json()["choices"][0]["message"].get("content") or "").strip()
            text = re.sub(r"^```(?:markdown)?\s*|\s*```$", "", text)
            return fix_kana(text)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            last = e
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError(f"OCR 실패: {last!r}")


async def run(runs: Path, concurrency: int, name_filter: str, limit: int) -> dict:
    targets = find_targets(runs, name_filter)
    jobs = []
    for t in targets:
        out = OCR_DIR / t["key"]
        out.mkdir(parents=True, exist_ok=True)
        (out / "meta.json").write_text(json.dumps({k: v for k, v in t.items() if k != "pages"} |
                                                  {"ocr_pages": t["pages"], "model": VLM_MODEL, "dpi": DPI},
                                                  ensure_ascii=False, indent=2), encoding="utf-8")
        jobs += [(t, p) for p in t["pages"] if not (out / f"p{p:04d}.md").exists()]
    if limit:
        jobs = jobs[:limit]
    total_pages = sum(len(t["pages"]) for t in targets)
    print(f"스캔 파일 {len(targets)}개, OCR 대상 {total_pages}페이지, 이번 처리 {len(jobs)}페이지", flush=True)

    sem = asyncio.Semaphore(concurrency)
    stats = {"ok": 0, "failed": 0, "kana_fixed": 0, "kana_left_pages": 0}
    t0 = time.time()
    async with httpx.AsyncClient(timeout=600, headers={"Authorization": f"Bearer {DEFAULT_LLM_API_KEY}"}) as client:
        async def one(t: dict, pno: int) -> None:
            async with sem:
                try:
                    text, fixed = await ocr_page(client, t["path"], pno)
                    (OCR_DIR / t["key"] / f"p{pno:04d}.md").write_text(text, encoding="utf-8")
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
        await asyncio.gather(*(one(t, p) for t, p in jobs))
    stats["seconds"] = round(time.time() - t0, 1)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default="data/runs")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--files", default="", help="파일명에 이 문자열이 있는 것만")
    ap.add_argument("--limit", type=int, default=0, help="이번에 처리할 최대 페이지 수(시험용)")
    a = ap.parse_args()
    print(json.dumps(asyncio.run(run(Path(a.runs), a.concurrency, a.files, a.limit)), ensure_ascii=False))


if __name__ == "__main__":
    main()

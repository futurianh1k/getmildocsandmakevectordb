"""OCR 비교용 백서 원본 수집. 제목 키워드에 맞는 문서만 수집한다."""
import argparse
import asyncio
import json
import uuid
from datetime import datetime
from pathlib import Path

from crawler import run_crawl
from models import CrawlConfig


async def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--titles", default="1967,1988,2006", help="제목 포함 키워드, 쉼표 구분")
    ap.add_argument("--category", default="국방백서")
    ap.add_argument("--max-items", type=int, default=3)
    ap.add_argument("--out", type=Path, default=Path("data/runs"))
    args = ap.parse_args()
    keywords = [t.strip() for t in args.titles.split(",") if t.strip()]
    if not keywords or args.max_items < 1:
        ap.error("제목 키워드와 양수 --max-items가 필요하다.")
    cfg = CrawlConfig(category=args.category, title_keywords=keywords, max_items=args.max_items,
                      output_root=str(args.out), use_llm=False, enable_rag=False, convert_to_pdf=False)
    job = args.out / (datetime.now().strftime("%Y%m%d_%H%M%S") + "_ocr_" + uuid.uuid4().hex[:6])
    job.mkdir(parents=True, exist_ok=True)
    (job / "job_config.json").write_text(json.dumps(cfg.public_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    async def emit(level, message):
        line = f"{datetime.now().isoformat(timespec='seconds')} [{level}] {message}"
        print(line, flush=True)
        with (job / "run.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    result = await run_crawl(cfg, job, asyncio.Event(), emit=emit)
    print(json.dumps({"job_dir": str(job), **result}, ensure_ascii=False, indent=2), flush=True)
    if result["failed"] or (not result["processed"] and not result["skipped"]):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())

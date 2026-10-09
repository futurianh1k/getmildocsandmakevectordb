"""도표/표 영역을 이미지로 잘라 Qwen3-VL로 설명과 Markdown 표를 만들고 결과를 캐시한다.

- 입력: dataset/figures.jsonl (dataset_builder.py가 생성)
- 출력: dataset/figures/<figure_id>.png, dataset/vlm/<figure_id>.json
- VLM 결과는 dataset_builder.py가 다음 빌드 때 청크에 합친다(apply_vlm).
- 숫자/고유명사는 PDF 글자가 정확하므로 프롬프트에 함께 넣고 그것을 우선하게 한다.

사용: python figure_enricher.py [--dataset dataset] [--tables] [--limit N] [--concurrency 6]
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

from models import DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT

VLM_MODEL = "furiosa-ai/Qwen3-VL-32B-Instruct"
DPI = 150
TABLE_DPI = 200

PROMPT = """너는 국방백서의 도표/표를 검색용 텍스트로 옮기는 도우미다.
이미지는 문서 '{title}' {page}쪽의 {kind_ko}이다.
문서 위치(장 > 절 > 항): {section}
캡션: {caption}
같은 영역에서 PDF로 추출한 글자(숫자·명칭은 이것이 정확하다. 이미지와 다르게 보이면 이 글자를 따른다):
---
{labels}
---
다음 JSON 하나만 출력한다.
{{
  "visual_type": "photo|chart|diagram|table|map|infographic|text_box 중 하나",
  "title": "도표 제목(캡션이 없으면 내용으로 짓는다)",
  "description": "무엇을 보여주는지 한국어 2~4문장. 사진은 장면만 짧게.",
  "table_markdown": "이미지에 글자로 적힌 항목·수치가 있는 표/차트면 Markdown 표, 없으면 빈 문자열",
  "keywords": ["검색에 쓸 핵심어 3~8개"]
}}
규칙:
- 수치는 이미지나 PDF 글자에 실제로 적힌 값만 쓴다. 막대 높이·눈금으로 값을 추정하지 않는다(추정이 필요하면 그 칸은 비운다).
- 항목의 분류·소속은 그림에서 명확히 보일 때만 쓴다. 불확실하면 쓰지 않는다.
- 조직도·흐름도는 관계(상위→하위)를 문장으로 쓴다."""


def figure_region(page, fig: dict, others: list[dict]) -> pymupdf.Rect:
    """캡션/라벨 영역에서 다음 도표 캡션 전까지의 이미지·그림 요소를 포함하는 영역."""
    x0, y0, x1, y1 = fig["bbox"]
    if fig["kind"] == "table":
        return pymupdf.Rect(x0 - 4, y0 - 24, x1 + 4, y1 + 4) & page.rect  # 표 위 캡션까지
    W, H = page.rect.width, page.rect.height
    below = [o["bbox"][1] for o in others if o["bbox"] and o["bbox"][1] > y0 + 5]
    limit = min(below) - 2 if below else H * 0.93
    rects = [pymupdf.Rect(i["bbox"]) for i in page.get_image_info()]
    rects += [d["rect"] for d in page.get_drawings() if d["rect"].width < W * 0.9 and d["rect"].height < H * 0.9]
    for r in rects:
        if r.y0 >= y0 - 4 and r.y0 < limit and r.width > 2 and r.height > 2:
            x0, x1 = min(x0, r.x0), max(x1, r.x1)
            y1 = max(y1, min(r.y1, limit))
    return pymupdf.Rect(x0 - 6, y0 - 6, x1 + 6, y1 + 6) & page.rect


def has_visual(page, rect: pymupdf.Rect) -> bool:
    imgs = [r for r in (pymupdf.Rect(i["bbox"]) for i in page.get_image_info()) if r.intersects(rect)]
    draws = [d for d in page.get_drawings() if d["rect"].intersects(rect)]
    return bool(imgs) or len(draws) >= 5


TABLE_NUMERIC_MIN = 0.35
TABLE_COLS_MIN = 4


def is_complex_table(fig: dict) -> bool:
    """VLM으로 처리할 가치가 있는 표인지. 숫자 칸이 35% 이상이고 4열 이상인 표만 고른다.
    2022 국방백서 155개 표에서 VLM이 다단 머리행을 풀어 준 21개 중 17개를 포착하면서
    처리량(출력 길이)은 전체의 17%였다. 법령 개정 목록·연표 같은 글 위주 표는 PDF 글자로 충분하다."""
    rows = fig.get("pdf_labels") or []
    cells = [c.strip() for r in rows for c in r.split(" | ") if c.strip()]
    if not cells:
        return False
    max_cols = max(r.count(" | ") + 1 for r in rows)
    numeric = sum(bool(re.match(r"^[△▲]?\d[\d,.]*", c)) for c in cells) / len(cells)
    return numeric >= TABLE_NUMERIC_MIN and max_cols >= TABLE_COLS_MIN


def select(figs: list[dict], include_tables: bool, docs: dict,
           all_tables: bool = False, captioned_only: bool = False) -> list[tuple[dict, pymupdf.Rect]]:
    out = []
    by_page: dict[tuple[str, int], list[dict]] = {}
    for f in figs:
        by_page.setdefault((f["source_path"], f["page"]), []).append(f)
    for f in figs:
        if f["kind"] == "table" and not (all_tables or (include_tables and is_complex_table(f))):
            continue
        if f["kind"] == "figure" and captioned_only and not f.get("caption"):
            continue  # 캡션 없는 사진·장식 그림은 검색 가치가 낮다
        doc = docs.setdefault(f["source_path"], pymupdf.open(f["source_path"]))
        page = doc[f["page"] - 1]
        others = [o for o in by_page[(f["source_path"], f["page"])] if o is not f]
        rect = figure_region(page, f, others)
        # 그림 요소가 없는 작은 글씨 상자(text_box)는 PDF 글자로 충분하다
        if f["kind"] == "figure" and not has_visual(page, rect):
            continue
        out.append((f, rect))
    return out


NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
WORD_RE = re.compile(r"[가-힣A-Za-z0-9][가-힣A-Za-z0-9\-/·]{2,}")


NON_NAME_ENDINGS = set("을를은는이가의에도과와로고며다서면한된인적")


def _script(ch: str) -> str:
    if "가" <= ch <= "힣":
        return "ko"
    if ch.isascii() and ch.isalpha():
        return "en"
    return "other"


def _is_misread(w: str, s: str) -> bool:
    """한 글자만 다르고, 그 글자가 단어 끝(조사·어미 자리)이 아니며, 같은 문자 종류(한글↔한글)일 때만 오독으로 본다.
    현황을/현황은, 보급품/보급5 같은 쌍은 제외된다."""
    diff = [i for i, (a, b) in enumerate(zip(w, s)) if a != b]
    if len(diff) != 1:
        return False
    i = diff[0]
    if not (i < len(w) - 1 and _script(w[i]) == _script(s[i]) != "other"):
        return False
    # 일반 낱말(주제를/억제를, 양국의/미국의)은 바꾸지 않는다. 명칭처럼 보이는 단어만 대상이다.
    name_like = any(not ("가" <= c <= "힣") for c in w)  # 스키드-B/C, KF-21
    long_noun = len(w) >= 5 and w[-1] not in NON_NAME_ENDINGS  # 에이태클스형
    return name_like or long_noun


def correct_names(data: dict, labels: list[str], caption: str) -> list[str]:
    """VLM이 잘못 읽은 명칭(스키드→스커드)을 PDF 글자의 같은 길이·한 글자 차이 단어로 바로잡는다."""
    source_words = set(WORD_RE.findall(caption + " " + " ".join(labels)))
    by_len: dict[int, list[str]] = {}
    for w in source_words:
        by_len.setdefault(len(w), []).append(w)
    fixes: dict[str, str] = {}

    def fix(text: str) -> str:
        def repl(m: re.Match) -> str:
            w = m.group(0)
            if w in source_words or len(w) < 3:
                return w
            cands = [s for s in by_len.get(len(w), []) if _is_misread(w, s)]
            if len(cands) == 1:
                fixes[w] = cands[0]
                return cands[0]
            return w
        return WORD_RE.sub(repl, text)

    for key in ("title", "description", "table_markdown"):
        if isinstance(data.get(key), str):
            data[key] = fix(data[key])
    return [f"{a}→{b}" for a, b in fixes.items()]


def unverified_numbers(data: dict, labels: list[str], caption: str) -> list[str]:
    """VLM 출력의 숫자 중 PDF 글자(캡션 포함)에 없는 것. 오독·추정 의심 목록이다."""
    source = re.sub(r"[,\s]", "", caption + " " + " ".join(labels))
    out = []
    for n in NUM_RE.findall(f"{data.get('description', '')} {data.get('table_markdown', '')}"):
        key = n.replace(",", "")
        if len(key) >= 1 and key not in source and n not in out:
            out.append(n)
    return out


def _parse_json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0) if m else text)


TABLE_PROMPT = """너는 국방백서의 표를 검색용 Markdown 표로 정확히 옮기는 도우미다.
이미지는 문서 '{title}' {page}쪽의 표다. 캡션: {caption}
문서 위치(장 > 절 > 항): {section} — 캡션이 없으면 이 위치를 보고 제목을 짓는다.
같은 영역에서 PDF로 추출한 글자(셀 값은 이것이 정확하다. 이미지와 다르게 보이면 이 글자를 따른다):
---
{labels}
---
규칙:
- 표 전체를 Markdown 표 하나로 옮긴다. 행을 생략하거나 '...'로 줄이지 않는다.
- 머리행이 2단 이상이면 열 이름을 '상위열-하위열'로 합쳐 한 줄로 만든다. (예: '국방비 증가율(%)-본예산')
- 병합된 셀(세로로 걸친 값)은 해당하는 모든 행에 같은 값을 채운다.
- 셀 값은 PDF 글자 그대로 쓴다. 값을 계산하거나 추정하지 않는다. 빈 셀은 비운다.
- 단위가 표 위나 머리행에 있으면 열 이름에 포함한다.
아래 형식으로만 출력한다(다른 말 없이):
TITLE: 표 제목(캡션이 없으면 내용으로 짓는다)
DESCRIPTION: 무엇을 정리한 표인지 한국어 1~2문장
TABLE:
| ... |"""


def _parse_table_output(text: str) -> dict:
    """TITLE/DESCRIPTION/TABLE 구분자 형식. 긴 표를 JSON 문자열에 넣으면 잘리거나 이스케이프가 깨지기 쉬워서 쓴다."""
    text = re.sub(r"^```(?:markdown)?|```$", "", text.strip(), flags=re.M)
    title = re.search(r"^TITLE:\s*(.+)$", text, re.M)
    desc = re.search(r"^DESCRIPTION:\s*(.+?)(?=^TABLE:|\Z)", text, re.M | re.S)
    table = re.search(r"^TABLE:\s*\n?(.*)\Z", text, re.M | re.S)
    rows = [r.strip() for r in (table.group(1) if table else "").splitlines() if r.strip().startswith("|")]
    if not rows:
        raise ValueError("표 출력에서 Markdown 표를 찾지 못함")
    return {"visual_type": "table", "title": title.group(1).strip() if title else "",
            "description": desc.group(1).strip() if desc else "", "table_markdown": "\n".join(rows), "keywords": []}


def table_coverage(markdown: str, pdf_text: list[str]) -> float:
    """PDF 글자 속 숫자 중 Markdown 표에 옮겨진 비율(행 누락 감지용)."""
    src = [n.replace(",", "") for n in NUM_RE.findall(" ".join(pdf_text))]
    if not src:
        return 1.0
    got = set(n.replace(",", "") for n in NUM_RE.findall(markdown))
    return round(sum(1 for n in src if n in got) / len(src), 3)


async def describe(client: httpx.AsyncClient, base: str, fig: dict, png: bytes, pdf_text: list[str]) -> dict:
    is_table = fig["kind"] == "table"
    kind_ko = "표" if is_table else "도표/그림"
    labels = "\n".join(pdf_text)[:8000 if is_table else 4000] or "(없음)"
    fmt = dict(title=fig["title"], page=fig["page"], caption=fig.get("caption") or "(없음)", labels=labels,
               section=fig.get("section_path") or "(알 수 없음)")
    prompt = TABLE_PROMPT.format(**fmt) if is_table else PROMPT.format(kind_ko=kind_ko, **fmt)
    body = {
        "model": VLM_MODEL, "max_tokens": 8000 if is_table else 3000, "temperature": 0.1,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
            {"type": "text", "text": prompt},
        ]}],
    }
    last_err = None
    for attempt in range(3):
        try:
            r = await client.post(f"{base}/chat/completions", json=body)
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"]
            data = _parse_table_output(content) if is_table else _parse_json(content)
            if is_table:
                data["coverage"] = table_coverage(data["table_markdown"], pdf_text)
            data["model"] = VLM_MODEL
            return data
        except (httpx.HTTPError, ValueError, KeyError) as e:
            last_err = e
            await asyncio.sleep(2 * (attempt + 1))
    raise RuntimeError(f"VLM 실패: {last_err!r}")


async def run(dataset: Path, include_tables: bool, limit: int, concurrency: int, force: bool,
              kind: str = "", ids: list[str] | None = None, all_tables: bool = False,
              captioned_only: bool = False) -> dict:
    figs = [json.loads(l) for l in (dataset / "figures.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    img_dir, vlm_dir = dataset / "figures", dataset / "vlm"
    img_dir.mkdir(parents=True, exist_ok=True)
    vlm_dir.mkdir(parents=True, exist_ok=True)
    docs: dict = {}
    targets = select(figs, include_tables, docs, all_tables, captioned_only)
    if kind:
        targets = [(f, r) for f, r in targets if f["kind"] == kind]
    if ids:
        targets = [(f, r) for f, r in targets if f["figure_id"] in ids]
    todo = [(f, r) for f, r in targets if force or not (vlm_dir / f"{f['figure_id']}.json").exists()]
    if limit:
        todo = todo[:limit]
    print(f"도표 {len(figs)}개 중 VLM 대상 {len(targets)}개, 이번 처리 {len(todo)}개", flush=True)

    sem = asyncio.Semaphore(concurrency)
    stats = {"ok": 0, "failed": 0}
    t0 = time.time()
    headers = {"Authorization": f"Bearer {DEFAULT_LLM_API_KEY}"} if DEFAULT_LLM_API_KEY else {}
    # 긴 표는 생성에 수 분 걸릴 수 있다
    async with httpx.AsyncClient(timeout=600, headers=headers) as client:
        async def one(f: dict, rect) -> None:
            page = docs[f["source_path"]][f["page"] - 1]
            # 표(특히 부록)는 글자가 작아 해상도를 높인다
            png = page.get_pixmap(dpi=TABLE_DPI if f["kind"] == "table" else DPI, clip=rect).tobytes("png")
            img_path = img_dir / f"{f['figure_id']}.png"
            img_path.write_bytes(png)
            # 잘라낸 영역 안의 모든 PDF 글자: 빌더의 라벨(작은 글씨)보다 완전하다
            pdf_text = [ln.strip() for ln in page.get_text("text", clip=rect).splitlines() if ln.strip()]
            caption = f.get("caption") or ""
            async with sem:
                try:
                    data = await describe(client, DEFAULT_LLM_ENDPOINT.rstrip("/"), f, png, pdf_text)
                    data["name_fixes"] = correct_names(data, pdf_text, caption)
                    data.update({"figure_id": f["figure_id"], "image_path": str(img_path.resolve()),
                                 "region": [round(v, 1) for v in rect], "pdf_text": pdf_text,
                                 "unverified_numbers": unverified_numbers(data, pdf_text, caption)})
                    (vlm_dir / f"{f['figure_id']}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                    stats["ok"] += 1
                except Exception as e:
                    stats["failed"] += 1
                    print(f"  실패 p.{f['page']} {f.get('caption', '')[:30]}: {e}", flush=True)
            done = stats["ok"] + stats["failed"]
            if done % 10 == 0 or done == len(todo):
                print(f"  {done}/{len(todo)} ({time.time() - t0:.0f}s)", flush=True)
        await asyncio.gather(*(one(f, r) for f, r in todo))
    stats["seconds"] = round(time.time() - t0, 1)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default="dataset")
    ap.add_argument("--tables", action="store_true", help="복잡한 표(숫자 35%%+, 4열+)도 VLM으로 처리")
    ap.add_argument("--all-tables", action="store_true", help="모든 표를 VLM으로 처리(느림)")
    ap.add_argument("--captioned-figures", action="store_true", help="캡션 있는 도표만 처리")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--force", action="store_true", help="캐시가 있어도 다시 처리")
    ap.add_argument("--kind", choices=["figure", "table"], help="이 종류만 처리")
    ap.add_argument("--ids", default="", help="이 figure_id만 처리(쉼표 구분, 시험용)")
    a = ap.parse_args()
    print(json.dumps(asyncio.run(run(Path(a.dataset), a.tables or a.kind == "table", a.limit, a.concurrency, a.force,
                                     a.kind or "", [x for x in a.ids.split(",") if x], a.all_tables,
                                     a.captioned_figures)), ensure_ascii=False))


if __name__ == "__main__":
    main()

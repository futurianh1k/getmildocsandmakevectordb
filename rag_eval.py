"""검색 품질 평가: 질문·정답 세트를 만들고 설정별 recall@k / MRR을 비교한다.

  python rag_eval.py variants              # 비교용 데이터셋·색인 생성 (eval/ 아래)
  python rag_eval.py gen [--n 150]         # 질문 세트 생성 → eval/qa.jsonl
  python rag_eval.py run [--rerank-on main] # 설정별 평가 → eval/report.json, eval/report.md

질문 생성
- 텍스트/표: gpt-oss-120b가 청크 하나만으로 답할 수 있는 질문을 만든다(표현을 바꿔 묻도록 지시).
- 도표: Qwen3-VL이 원본 이미지를 보고 만든다. VLM 설명으로 질문을 만들면 VLM 변형이 유리해지므로.

정답 판정
- chunk: 질문을 만든 청크(도표는 같은 figure_id의 조각 포함)가 검색되면 정답
- page : 같은 파일의 같은 페이지 범위가 겹치는 청크가 검색되면 정답(청크 크기가 다른 설정끼리 비교용)
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import random
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from models import DEFAULT_LLM_API_KEY, DEFAULT_LLM_ENDPOINT

EVAL = Path("eval")
GEN_MODEL = "furiosa-ai/gpt-oss-120b"
VLM_MODEL = "furiosa-ai/Qwen3-VL-32B-Instruct"

# 이름: (데이터셋 폴더, 색인 폴더, 데이터셋 생성 인자 또는 None(기존 사용), 임베딩 필드)
VARIANTS = {
    "main":      ("dataset", "vectordb", None, "embed_text"),
    "noheader":  ("dataset", "eval/db_noheader", None, "text"),
    "novlm":     ("eval/ds_novlm", "eval/db_novlm", {"vlm_dir": None}, "embed_text"),
    "chunk400":  ("eval/ds_c400", "eval/db_c400", {"target": 400, "max_len": 600, "min_len": 100}, "embed_text"),
    "chunk1000": ("eval/ds_c1000", "eval/db_c1000", {"target": 1000, "max_len": 1400, "min_len": 200}, "embed_text"),
}

TEXT_PROMPT = """다음은 국방백서의 한 구절이다.
---
{text}
---
이 구절만 읽으면 답할 수 있는 구체적인 질문 1개와 짧은 정답을 만든다.
- 실제 사용자가 검색창에 입력할 법한 자연스러운 한국어 질문
- 구절의 문장을 그대로 베끼지 말고 다른 표현으로 묻는다(핵심 고유명사·수치는 써도 된다)
- "이 구절/이 문서/위 표에서" 같은 말은 쓰지 않는다
- 구절이 목차·머리말처럼 정보가 없으면 question을 빈 문자열로
JSON만 출력: {{"question": "...", "answer": "..."}}"""

FIG_PROMPT = """이미지는 국방백서 {page}쪽의 도표/그림이다. 이미지를 보고, 이 도표를 봐야만 답할 수 있는 구체적인 질문 1개와 짧은 정답을 만든다.
- 실제 사용자가 검색창에 입력할 법한 자연스러운 한국어 질문
- "이 그림/이 도표에서" 같은 말은 쓰지 않는다
- 사진뿐이라 정보가 없으면 question을 빈 문자열로
JSON만 출력: {{"question": "...", "answer": "..."}}"""


def _headers() -> dict:
    return {"Authorization": f"Bearer {DEFAULT_LLM_API_KEY}"} if DEFAULT_LLM_API_KEY else {}


def _parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    return json.loads(m.group(0)) if m else {}


def _load(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


# ---------------------------------------------------------------------------
# 변형 데이터셋·색인
# ---------------------------------------------------------------------------

def build_variants(title: str) -> None:
    from dataset_builder import build
    from rag_index import build_index
    for name, (ds, db, args, field) in VARIANTS.items():
        if name == "main":
            continue
        t0 = time.time()
        if args is not None:
            kw = dict(args)
            vlm_dir = kw.pop("vlm_dir", Path("dataset") / "vlm")
            build(Path("data/runs"), Path(ds), title, target=kw.get("target", 700), max_len=kw.get("max_len", 1000),
                  min_len=kw.get("min_len", 150), vlm_dir=vlm_dir)
        stats = build_index(Path(ds), Path(db), embed_field=field)
        print(f"[{name}] {stats} ({time.time() - t0:.0f}s)", flush=True)


# ---------------------------------------------------------------------------
# 질문 생성
# ---------------------------------------------------------------------------

async def _gen_one(client: httpx.AsyncClient, chunk: dict) -> dict | None:
    base = DEFAULT_LLM_ENDPOINT.rstrip("/")
    img = chunk.get("image_path")
    if chunk["content_type"] == "figure" and img and Path(img).exists():
        b64 = base64.b64encode(Path(img).read_bytes()).decode()
        body = {"model": VLM_MODEL, "max_tokens": 400, "temperature": 0.3, "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            {"type": "text", "text": FIG_PROMPT.format(page=chunk["page_start"])}]}]}
    else:
        body = {"model": GEN_MODEL, "max_tokens": 1500, "temperature": 0.3,
                "messages": [{"role": "user", "content": TEXT_PROMPT.format(text=chunk["text"][:2500])}]}
    for attempt in range(3):
        try:
            r = await client.post(f"{base}/chat/completions", json=body)
            r.raise_for_status()
            qa = _parse_json(r.json()["choices"][0]["message"]["content"])
            q = (qa.get("question") or "").strip()
            if len(q) < 8:
                return None
            return {"question": q, "answer": qa.get("answer", ""), "chunk_id": chunk["chunk_id"],
                    "figure_id": chunk.get("figure_id", ""), "content_type": chunk["content_type"],
                    "source_file": chunk["source_file"], "page_start": chunk["page_start"], "page_end": chunk["page_end"],
                    "generator": body["model"]}
        except (httpx.HTTPError, ValueError, KeyError):
            await asyncio.sleep(2 * (attempt + 1))
    return None


async def generate(n: int, seed: int) -> list[dict]:
    chunks = _load(Path("dataset/chunks.jsonl"))
    rnd = random.Random(seed)
    text = [c for c in chunks if c["content_type"] == "text" and len(c["text"]) >= 200 and c["section_path"] != "앞부분"]
    table = [c for c in chunks if c["content_type"] == "table" and len(c["text"]) >= 80]
    fig = [c for c in chunks if c["content_type"] == "figure" and c.get("image_path") and "-" not in c["chunk_id"][-3:]]
    n_fig, n_tab = round(n * 0.14), round(n * 0.14)
    pick = (rnd.sample(fig, min(n_fig + 6, len(fig))) + rnd.sample(table, min(n_tab + 4, len(table)))
            + rnd.sample(text, min(n - n_fig - n_tab + 8, len(text))))  # 실패분을 고려해 여유 있게 뽑는다
    sem = asyncio.Semaphore(8)
    async with httpx.AsyncClient(timeout=180, headers=_headers()) as client:
        async def one(c):
            async with sem:
                return await _gen_one(client, c)
        out = [q for q in await asyncio.gather(*(one(c) for c in pick)) if q]
    # 유형별 목표 개수로 자른다
    want = {"figure": n_fig, "table": n_tab, "text": n - n_fig - n_tab}
    final, cnt = [], {k: 0 for k in want}
    for q in out:
        if cnt[q["content_type"]] < want[q["content_type"]]:
            final.append(q)
            cnt[q["content_type"]] += 1
    return final


# ---------------------------------------------------------------------------
# 평가
# ---------------------------------------------------------------------------

def _hit_chunk(q: dict, h: dict) -> bool:
    if h["chunk_id"] == q["chunk_id"]:
        return True
    return bool(q.get("figure_id")) and h.get("figure_id") == q["figure_id"]


def _hit_page(q: dict, h: dict) -> bool:
    return h.get("source_file") == q["source_file"] and h["page_start"] <= q["page_end"] and q["page_start"] <= h["page_end"]


def _metrics(qs: list[dict], ranks: list[int | None]) -> dict:
    n = len(qs)
    out = {f"recall@{k}": round(sum(1 for r in ranks if r is not None and r <= k) / n, 3) for k in (1, 5, 10)}
    out["mrr@10"] = round(sum(1 / r for r in ranks if r is not None and r <= 10) / n, 3)
    return out


def evaluate(variant: str, mode: str, rerank: bool, qs: list[dict], workers: int = 4) -> dict:
    from rag_index import Retriever
    _, db, _, _ = VARIANTS[variant]
    r = Retriever(Path(db))
    t0 = time.time()

    def run(q):
        hits = r.search(q["question"], k=10, mode=mode, rerank=rerank, prefer_recent=False, candidates=40)
        rc = next((i for i, h in enumerate(hits, 1) if _hit_chunk(q, h)), None)
        rp = next((i for i, h in enumerate(hits, 1) if _hit_page(q, h)), None)
        return rc, rp, [h["chunk_id"] for h in hits[:5]]

    with ThreadPoolExecutor(workers) as ex:
        res = list(ex.map(run, qs))
    r.close()
    out = {"variant": variant, "mode": mode, "rerank": rerank, "seconds": round(time.time() - t0, 1),
           "chunk": _metrics(qs, [x[0] for x in res]), "page": _metrics(qs, [x[1] for x in res]), "by_type": {}}
    for t in ("text", "table", "figure"):
        idx = [i for i, q in enumerate(qs) if q["content_type"] == t]
        if idx:
            out["by_type"][t] = {"n": len(idx), "chunk": _metrics([qs[i] for i in idx], [res[i][0] for i in idx]),
                                 "page": _metrics([qs[i] for i in idx], [res[i][1] for i in idx])}
    out["misses"] = [{"question": qs[i]["question"], "content_type": qs[i]["content_type"], "page": qs[i]["page_start"]}
                     for i, x in enumerate(res) if x[1] is None or x[1] > 5]
    return out


def write_report(results: list[dict], n: int) -> str:
    lines = [f"# 검색 평가 결과 (질문 {n}개, 2022 국방백서)", "",
             "| 설정 | 검색 | 리랭커 | R@1 | R@5 | R@10 | MRR | 페이지 R@5 | 텍스트 R@5 | 표 R@5 | 도표 R@5 | 시간(s) |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        c, p, bt = r["chunk"], r["page"], r["by_type"]
        g = lambda t: bt.get(t, {}).get("chunk", {}).get("recall@5", "-")
        lines.append(f"| {r['variant']} | {r['mode']} | {'O' if r['rerank'] else '-'} | {c['recall@1']} | {c['recall@5']} | "
                     f"{c['recall@10']} | {c['mrr@10']} | {p['recall@5']} | {g('text')} | {g('table')} | {g('figure')} | {r['seconds']} |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("variants")
    v.add_argument("--title", default="2022년 국방백서")
    g = sub.add_parser("gen")
    g.add_argument("--n", type=int, default=150)
    g.add_argument("--seed", type=int, default=7)
    r = sub.add_parser("run")
    r.add_argument("--rerank-on", default="main", help="리랭커까지 평가할 변형(쉼표 구분)")
    a = ap.parse_args()
    EVAL.mkdir(exist_ok=True)
    if a.cmd == "variants":
        build_variants(a.title)
    elif a.cmd == "gen":
        qs = asyncio.run(generate(a.n, a.seed))
        with (EVAL / "qa.jsonl").open("w", encoding="utf-8") as f:
            for q in qs:
                f.write(json.dumps(q, ensure_ascii=False) + "\n")
        print(f"질문 {len(qs)}개:", {t: sum(1 for q in qs if q['content_type'] == t) for t in ('text', 'table', 'figure')})
    else:
        qs = _load(EVAL / "qa.jsonl")
        plan = [("main", "dense", False), ("main", "bm25", False), ("main", "hybrid", False)]
        plan += [(name, "hybrid", False) for name in VARIANTS if name != "main"]
        plan += [(name, "hybrid", True) for name in a.rerank_on.split(",") if name]
        results = []
        for variant, mode, rr in plan:
            res = evaluate(variant, mode, rr, qs)
            results.append(res)
            print(f"{variant:10} {mode:6} rerank={rr!s:5} chunk={res['chunk']} page_R@5={res['page']['recall@5']} ({res['seconds']}s)", flush=True)
        (EVAL / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        md = write_report(results, len(qs))
        (EVAL / "report.md").write_text(md, encoding="utf-8")
        print("\n" + md)


if __name__ == "__main__":
    main()

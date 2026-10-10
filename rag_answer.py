"""검색 결과를 근거로 답변을 생성한다.

- 텍스트 근거만 있으면 EXAONE-4.0-32B로 답한다(빠름).
- 상위 근거에 도표가 있으면 Qwen3-VL에 원본 도표 이미지를 함께 넣는다. VLM이 미리 만든 설명에는 관계·분류 오류가
  있을 수 있으므로 답할 때 이미지를 다시 보게 한다.
- 모든 문장에 [번호]로 출처를 달고, 근거에 없으면 모른다고 답하게 한다.

사용: python rag_answer.py "북한 특수작전군 병력 규모는?"
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import time
from pathlib import Path

import httpx

from rag_index import FuriosaClient, Retriever

TEXT_MODEL = os.getenv("RAG_TEXT_MODEL") or "furiosa-ai/EXAONE-4.0-32B-FP8"
# 여러 판을 종합하는 추이 질문은 추론 모델이 대상·연도를 덜 혼동한다
# (EXAONE은 "전차와 장갑차 6,900여 대"를 전차 수로 옮김, gpt-oss는 별도 수치 없음으로 처리. 생성 ~10초)
TREND_MODEL = os.getenv("RAG_TREND_MODEL") or "furiosa-ai/gpt-oss-120b"
VLM_MODEL = os.getenv("RAG_VLM_MODEL") or "furiosa-ai/Qwen3-VL-32B-Instruct"
MAX_IMAGES = int(os.getenv("RAG_MAX_IMAGES", "2"))
CONTEXT_CHARS_PER_SOURCE = int(os.getenv("RAG_CONTEXT_CHARS_PER_SOURCE", "1800"))
FIG_SCORE_MIN = 0.95
# "어떻게 변해왔나", "추이", "역대" 같은 질문은 여러 판(연도)의 자료가 필요하다
TREND_RE = re.compile(r"변해\s*왔|변화|추이|추세|역대|연도별|해마다|그동안|과거와|비교")
NOT_FOUND = "제공된 자료에서 확인할 수 없습니다."
TYPE_KO = {"text": "본문", "table": "표", "figure": "도표"}

SYSTEM_PROMPT = """너는 국방부 정책자료(국방백서 등)를 근거로 답하는 질의응답 도우미다.
규칙:
1. 아래 [근거]에 있는 내용만 사용한다. 근거에 없으면 번호 없이 "제공된 자료에서 확인할 수 없습니다."라고만 답하고 추측하지 않는다.
2. 문장마다 근거 번호를 [1], [2]처럼 붙인다.
3. 수치·날짜·고유명사는 근거에 적힌 그대로 쓴다. 표에 같은 항목의 값이 여러 열로 있으면(예: 본예산/추경예산) 열 이름과 함께 모두 제시한다.
   수치가 가리키는 대상도 근거 그대로 쓴다. 예: 근거가 '전차와 장갑차 6,900여 대'면 '전차 6,900여 대'로 바꾸지 않는다.
   질문한 대상의 수치가 어떤 연도 자료에 따로 없으면 그 연도는 빼거나 '해당 자료에 별도 수치 없음'이라고 쓴다.
4. 근거끼리 내용이 다르면(예: 발간 연도가 다른 백서) 출처별로 나눠 제시한다.
5. 도표 이미지가 함께 주어지면 직접 확인해 답한다.
   - 수치·명칭은 근거의 '(원본 글자)'가 가장 정확하다(PDF에서 그대로 뽑은 글자). 이미지의 작은 글씨보다 이것을 따른다.
   - 상하 관계·배치·분류는 이미지를 따른다. 도표 설명 문장과 이미지가 다르면 이미지가 맞다.
6. 핵심 답을 먼저 1~2문장으로 쓰고, 필요하면 항목으로 덧붙인다. 군더더기 없이 간결하게.
7. 같은 내용을 반복하지 않는다. '원본 글자', '근거', '도표 설명' 같은 내부 표현을 답변에 쓰지 않는다(출처는 [번호]로만 표시)."""


NUM_TOKEN_RE = re.compile(r"(?<![\d.,])\d[\d,]*(?:\.\d+)?(?:[가-힣A-Za-z%]{1,3})?")
PARTICLE_TAIL_RE = re.compile(r"(에서|으로|부터|까지|에는|에|의|은|는|이|가|을|를|과|와|로|도|만)$")


def unverified_numbers(answer: str, source_texts: list[str]) -> list[str]:
    """답변의 '숫자+단위'(1군단, 4,300여, 10,000km) 중 근거 원문에 그대로 없는 것.
    앞자리 숫자 경계를 지켜 '1군단'이 '11군단'에 포함된 것으로 보지 않는다. 오독·지어낸 수치 의심 목록이다."""
    # PDF 줄바꿈 때문에 '1963 년'처럼 숫자와 단위 사이에 공백이 생긴 경우를 맞춘다
    corpus = re.sub(r"(\d)\s+([가-힣A-Za-z%])", r"\1\2", "\n".join(source_texts))
    out: list[str] = []
    def found(s: str) -> bool:
        return bool(re.search(r"(?<![\d.,])" + re.escape(s), corpus))

    for tok in NUM_TOKEN_RE.findall(re.sub(r"\[\d+\]", "", answer)):
        tok = PARTICLE_TAIL_RE.sub("", tok)  # '9에', '15형의' → '9', '15형'
        num = re.match(r"\d[\d,]*(?:\.\d+)?", tok).group(0)
        unit = tok[len(num):]
        # 단위를 뒤에서부터 줄여 본다(156명입니 → 156명). 단위가 있으면 최소 한 글자는 남겨
        # '1군단'이 숫자 '1'만으로 통과하지 않게 한다.
        ok = any(found(num + unit[:k]) for k in range(len(unit), 0 if unit else -1, -1))
        # 표 셀에는 단위 없이 숫자만 있는 경우가 많다(단위는 머리행). 3자리 이상·쉼표·소수점처럼
        # 우연히 겹치기 어려운 숫자는 숫자만 있어도 확인된 것으로 본다.
        if not ok and (len(re.sub(r"\D", "", num)) >= 3 or "," in num or "." in num):
            ok = bool(re.search(r"(?<![\d.,])" + re.escape(num) + r"(?![\d])", corpus))
        if not ok and tok not in out:
            out.append(num + unit[:1] if unit else num)
    return out


def _source_label(n: int, h: dict) -> str:
    pages = f"p.{h['page_start']}" + (f"-{h['page_end']}" if h.get("page_end") and h["page_end"] != h["page_start"] else "")
    parts = [f"[{n}] {h.get('title', '')} {h.get('edition', '')}".strip(), pages, TYPE_KO.get(h.get("content_type", ""), "")]
    if h.get("section_path"):
        parts.append(h["section_path"])
    return " | ".join(p for p in parts if p)


class AnswerEngine:
    def __init__(self, db_dir: Path = Path("vectordb"), client: FuriosaClient | None = None):
        self.client = client or FuriosaClient()
        self.retriever = Retriever(db_dir, self.client)

    def close(self) -> None:
        self.retriever.close()

    def _chat(self, model: str, messages: list[dict], max_tokens: int = 3000, route: dict | None = None) -> str:  # 추론 모델은 추론 토큰도 쓴다
        if route is not None:
            from ai_transport import chat
            data = chat(route, messages, max_tokens, self.client.metrics)
            content = data["choices"][0]["message"].get("content") or ""
            return re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
        endpoint = (os.getenv("VLM_ENDPOINT") or self.client.base).rstrip("/") if model == VLM_MODEL else self.client.base
        headers = self.client.headers
        if endpoint != self.client.base:
            key = os.getenv("VLM_API_KEY", "")
            headers = {"Authorization": f"Bearer {key}"} if key else {}
        body = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": 0.0}
        if os.getenv("RAG_DISABLE_THINKING", "false").lower() in {"1", "true", "yes"}:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        started = time.perf_counter()
        r = httpx.post(f"{endpoint}/chat/completions", headers=headers, timeout=180, json=body)
        r.raise_for_status()
        data = r.json()
        self.client.metrics.record(operation="chat", model=model, endpoint=endpoint,
                                   seconds=time.perf_counter() - started, usage=data.get("usage"), http_status=r.status_code)
        content = data["choices"][0]["message"].get("content") or ""
        return re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()

    def answer(self, question: str, k: int = 6, year: int | None = None, use_vlm: bool = True,
               runtime: dict | None = None) -> dict:
        use_vlm = use_vlm and os.getenv("RAG_ENABLE_VLM", "true").lower() not in {"0", "false", "no"}
        t0 = time.time()
        trend = year is None and bool(TREND_RE.search(question))
        if trend:
            # 같은 문서(판)에서 최대 2개씩만 골라 여러 연도의 근거가 들어오게 한다
            pool = self.retriever.search(question, k=20, year=year, prefer_recent=False,
                                         rerank=runtime.get("rerank", False) if runtime else None)
            per_doc: dict[str, int] = {}
            hits = []
            for h in pool:
                if per_doc.get(h.get("document_id"), 0) < 2:
                    per_doc[h.get("document_id")] = per_doc.get(h.get("document_id"), 0) + 1
                    hits.append(h)
            hits = sorted(hits[: max(k, 8)], key=lambda h: (h.get("year") or 0))  # 연도순으로 제시
        else:
            hits = self.retriever.search(question, k=k, year=year,
                                         rerank=runtime.get("rerank", False) if runtime else None)
        t_search = time.time() - t0

        sources = []
        for n, h in enumerate(hits, 1):
            img = h.get("image_path") or ""
            sources.append({
                "n": n, "chunk_id": h["chunk_id"], "title": h.get("title", ""), "edition": h.get("edition", ""),
                "year": h.get("year"), "page_start": h["page_start"], "page_end": h.get("page_end", h["page_start"]),
                "section_path": h.get("section_path", ""), "content_type": h.get("content_type", ""),
                "visual_type": h.get("visual_type", ""), "text": h["text"], "score": round(h.get("score", 0.0), 4),
                "figure_id": h.get("figure_id", "") if img and Path(img).exists() else "",
                "source_url": h.get("source_url", ""), "label": _source_label(n, h),
            })
        if not sources:
            return {"question": question, "answer": NOT_FOUND, "sources": [], "cited": [], "model": "",
                    "used_images": [], "unverified": [], "timing": {"search": round(t_search, 2), "generate": 0.0}}

        context_chars = runtime.get("context_chars", 1100) if runtime else CONTEXT_CHARS_PER_SOURCE
        context = "\n\n".join(f"{s['label']}\n{s['text'][:context_chars]}" for s in sources)
        # 도표 이미지는 상위 3개 안에서 1위이거나 리랭커 점수가 아주 높을 때만 쓴다.
        # (무관한 도표도 0.8대 점수를 받는 경우가 있어 0.95 기준을 둔다)
        figs = [s for s in sources[:3] if s["figure_id"] and (s["n"] == 1 or s["score"] >= FIG_SCORE_MIN)]
        figs = figs[:1 if runtime and runtime["vision"]["provider"] != "api" else MAX_IMAGES] if use_vlm else []
        user_text = f"[근거]\n{context}\n\n[질문]\n{question}"
        if figs:
            model = runtime["vision"]["model"] if runtime else VLM_MODEL
            content: list[dict] = []
            for s in figs:
                hit = hits[s["n"] - 1]
                b64 = base64.b64encode(Path(hit["image_path"]).read_bytes()).decode()
                content.append({"type": "text", "text": f"[{s['n']}]번 근거의 도표 이미지:"})
                content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
            content.append({"type": "text", "text": user_text})
            messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}]
        else:
            model = runtime["chat"]["model"] if runtime else TREND_MODEL if trend else TEXT_MODEL
            messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_text}]

        t1 = time.time()
        route = runtime["vision" if figs else "chat"] if runtime else None
        text = self._chat(model, messages, max_tokens=runtime.get("max_tokens", 1500) if runtime else int(os.getenv("RAG_MAX_TOKENS", "3000")), route=route)
        if NOT_FOUND in text and len(re.sub(r"\[\d+\]", "", text).strip()) <= len(NOT_FOUND) + 5:
            text = NOT_FOUND  # "[2] 제공된 자료에서…"처럼 근거 번호가 붙어 나오는 경우 정리
        cited = sorted({int(x) for x in re.findall(r"\[(\d+)\]", text) if 1 <= int(x) <= len(sources)})
        return {
            "question": question, "answer": text, "sources": sources, "cited": cited, "model": model,
            "used_images": [s["n"] for s in figs],
            # 연도 등은 문서 제목·장절 경로에만 있는 경우가 있어 함께 대조한다
            "unverified": unverified_numbers(text, [f"{s['title']} {s['section_path']} {s['text']}" for s in sources])
            if text != NOT_FOUND else [],
            "trend": trend,
            "timing": {"search": round(t_search, 2), "generate": round(time.time() - t1, 2)},
        }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question")
    ap.add_argument("--db", default="vectordb")
    ap.add_argument("-k", type=int, default=6)
    ap.add_argument("--year", type=int)
    a = ap.parse_args()
    eng = AnswerEngine(Path(a.db))
    res = eng.answer(a.question, k=a.k, year=a.year)
    eng.close()
    print(f"[{res['model']}] 검색 {res['timing']['search']}s / 생성 {res['timing']['generate']}s / 이미지 {res['used_images']}")
    print(res["answer"])
    print("\n출처:")
    for s in res["sources"]:
        mark = "*" if s["n"] in res["cited"] else " "
        print(f" {mark}{s['label']}")


if __name__ == "__main__":
    main()

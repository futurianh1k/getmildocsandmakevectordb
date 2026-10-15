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
import os
import re
import time
from pathlib import Path
from typing import Iterator

import httpx

from rag_index import FuriosaClient, Retriever, tokenize
from rag_settings import RagSettings
from text_quality import is_garbled

TEXT_MODEL = os.getenv("RAG_TEXT_MODEL") or "furiosa-ai/EXAONE-4.0-32B-FP8"
# 여러 판을 종합하는 추이 질문은 추론 모델이 대상·연도를 덜 혼동한다
# (EXAONE은 "전차와 장갑차 6,900여 대"를 전차 수로 옮김, gpt-oss는 별도 수치 없음으로 처리. 생성 ~10초)
TREND_MODEL = os.getenv("RAG_TREND_MODEL") or "furiosa-ai/gpt-oss-120b"
VLM_MODEL = os.getenv("RAG_VLM_MODEL") or "furiosa-ai/Qwen3-VL-32B-Instruct"
MAX_IMAGES = int(os.getenv("RAG_MAX_IMAGES", "2"))
CONTEXT_CHARS_PER_SOURCE = int(os.getenv("RAG_CONTEXT_CHARS_PER_SOURCE", "1800"))
# "어떻게 변해왔나", "추이", "역대" 같은 질문은 여러 판(연도)의 자료가 필요하다
TREND_RE = re.compile(r"변해\s*왔|변화|추이|추세|역대|연도별|해마다|그동안|과거와|비교")
NOT_FOUND = "제공된 자료에서 확인할 수 없습니다."
TYPE_KO = {"text": "본문", "table": "표", "figure": "도표"}

SYSTEM_PROMPT = """너는 국방부 정책자료(국방백서 등)를 근거로 답하는 질의응답 도우미다. 틀린 답보다 모른다는 답이 낫다.
규칙:
1. 아래 [근거]에 있는 내용만 사용한다. 일반 상식·사전 지식·추측은 쓰지 않는다.
   근거에 답이 없거나 무관한 요청이면 번호 없이 "제공된 자료에서 확인할 수 없습니다."라고만 답한다.
   근거가 있어도 확실히 답할 수 없으면 같다: 근거가 질문과 다른 대상·연도·조건을 말하거나, 같은 시점의 근거끼리 다른데
   어느 쪽이 맞는지 알 수 없거나, 글이 깨지거나 잘려 뜻이 분명하지 않으면.
   근거가 질문의 일부에만 답하면 확인되는 부분만 답하고 확인할 수 없는 부분을 밝힌다. '~로 보인다', '아마'처럼 짐작으로 채우지 않는다.
2. 사실을 말하는 문장마다 근거 번호를 [1], [2]처럼 붙인다. 근거 번호를 붙일 수 없는 내용은 쓰지 않는다.
3. 수치·날짜·고유명사는 근거에 적힌 그대로 쓴다. 표에 같은 항목의 값이 여러 열로 있으면(예: 본예산/추경예산) 열 이름과 함께 모두 제시한다.
   수치가 가리키는 대상도 근거 그대로 쓴다. 예: 근거가 '전차와 장갑차 6,900여 대'면 '전차 6,900여 대'로 바꾸지 않는다.
   질문한 대상의 수치가 어떤 연도 자료에 따로 없으면 그 연도는 빼거나 '해당 자료에 별도 수치 없음'이라고 쓴다.
   근거에 없는 수치(증감률·합계·앞으로의 값)를 새로 계산하거나 추정하지 않는다.
4. 근거끼리 내용이 다르면(예: 발간 연도가 다른 백서) 출처별로 나눠 제시한다. 여러 연도의 자료는 최신 자료부터 제시한다.
   질문의 전제가 근거와 다르면 근거에 따라 바로잡는다.
5. 도표 이미지가 함께 주어지면 직접 확인해 답한다.
   - 수치·명칭은 근거의 '(원본 글자)'가 가장 정확하다(PDF에서 그대로 뽑은 글자). 이미지의 작은 글씨보다 이것을 따른다.
   - 상하 관계·배치·분류는 이미지를 따른다. 도표 설명 문장과 이미지가 다르면 이미지가 맞다.
6. 핵심 답을 먼저 1~2문장으로 쓰고, 필요하면 항목으로 덧붙인다. 군더더기 없이 간결하게.
7. 같은 내용을 반복하지 않는다. '원본 글자', '근거', '도표 설명' 같은 내부 표현을 답변에 쓰지 않는다(출처는 [번호]로만 표시).
8. 전망·의견·정책 평가를 요청받으면 근거에 적힌 내용만 전하고 자기 의견을 덧붙이지 않는다."""


BRIEF_FORMAT = "6. 핵심 답을 먼저 1~2문장으로 쓰고, 필요하면 항목으로 덧붙인다. 군더더기 없이 간결하게."
REPORT_FORMAT = """6. 답변은 아래 틀의 마크다운 보고서로 쓴다. 괄호 안은 설명이므로 그대로 옮겨 쓰지 않는다.

   ## (질문의 주제를 나타내는 제목. '제목:' 같은 말을 붙이지 않는다)

   **핵심 요약** (질문에 대한 답 2~3문장)

   ### (소제목)
   - (내용을 문장으로 쓰고 문장 끝에 근거 번호) [1]

   | 구분 | (연도나 항목) | (연도나 항목) |
   |---|---|---|
   | (항목) | (값) [2] | (값) [2] |

   ### 참고 및 한계
   - (근거 자료의 기준 연도, 자료 간 차이, 근거에 없어 답하지 못한 부분)

   - 소제목은 근거가 뒷받침하는 만큼만 1~4개 쓴다.
   - 표는 수치를 연도별·항목별로 비교할 때 쓴다. 같은 종류의 수치가 세 줄 넘게 이어지면 글머리표 대신 표로 정리한다. 비교할 수치가 없으면 표를 쓰지 않는다.
   - 근거 번호는 그 내용이 있는 문장이나 표 칸의 끝에 붙인다. 번호만 따로 한 줄에 쓰지 않는다.
   - '참고 및 한계'에는 본문에 없던 새로운 사실을 쓰지 않는다. 쓸 내용이 없으면 이 절을 생략한다.
   - 단순한 사실 질문이면 제목, 핵심 요약, 짧은 본문 하나면 충분하다. 분량을 채우려고 근거 밖의 내용이나 일반 상식을 넣지 않는다.
   - 근거의 글이 깨져 읽을 수 없으면 그 근거는 쓰지 않는다. 확인하지 못한 부분은 '참고 및 한계'에 밝힌다."""
assert BRIEF_FORMAT in SYSTEM_PROMPT
STYLES = {"brief": SYSTEM_PROMPT, "report": SYSTEM_PROMPT.replace(BRIEF_FORMAT, REPORT_FORMAT)}


def system_prompt(style: str) -> str:
    """근거 규칙(1~5, 7)은 형식과 무관하게 같다. 6번(답변 형식)만 바뀐다."""
    if style not in STYLES:
        raise ValueError(f"답변 형식은 {', '.join(STYLES)} 중 하나입니다.")
    return STYLES[style]


def _clean(content: str) -> str:
    """추론 모델이 답 앞에 붙이는 <think> 블록을 뺀다. 닫히지 않은 블록도 끝까지 버린다."""
    return re.sub(r"<think>.*?(?:</think>|$)", "", content, flags=re.S).strip()


class ThinkFilter:
    """글이 조각으로 올 때 <think>…</think> 를 화면에 내보내지 않는다. 태그가 조각 경계에 걸려도 처리한다."""
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.buffer, self.inside, self.started = "", False, False

    def _emit(self, text: str) -> str:
        if not self.started:
            text = text.lstrip()   # 답의 첫 글자 앞 공백·빈 줄은 버린다
            self.started = bool(text)
        return text

    def feed(self, piece: str) -> str:
        self.buffer += piece
        out = []
        while True:
            if self.inside:
                end = self.buffer.find(self.CLOSE)
                if end < 0:
                    self.buffer = self.buffer[-(len(self.CLOSE) - 1):]   # 닫는 태그의 앞부분일 수 있는 꼬리만 남긴다
                    break
                self.buffer, self.inside = self.buffer[end + len(self.CLOSE):], False
                continue
            start = self.buffer.find(self.OPEN)
            if start >= 0:
                out.append(self._emit(self.buffer[:start]))
                self.buffer, self.inside = self.buffer[start + len(self.OPEN):], True
                continue
            # 여는 태그의 앞부분으로 끝나면('<thi') 다음 조각을 볼 때까지 그 부분은 내보내지 않는다
            hold = next((n for n in range(len(self.OPEN) - 1, 0, -1) if self.buffer.endswith(self.OPEN[:n])), 0)
            out.append(self._emit(self.buffer[:len(self.buffer) - hold]))
            self.buffer = self.buffer[len(self.buffer) - hold:]
            break
        return "".join(out)

    def flush(self) -> str:
        rest, self.buffer = ("" if self.inside else self.buffer), ""
        return self._emit(rest)


# 숫자는 쉼표로 끝나지 않는다: "900, 800" 의 쉼표는 자릿수 구분이 아니라 나열이다.
NUM_TOKEN_RE = re.compile(r"(?<![\d.,])\d(?:[\d,]*\d)?(?:\.\d+)?(?:[가-힣A-Za-z%]{1,3})?")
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
        num = re.match(r"\d(?:[\d,]*\d)?(?:\.\d+)?", tok).group(0)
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


WEAK_CITATION_OVERLAP = 0.34   # 문장의 내용어 가운데 인용한 근거에도 나오는 비율이 이보다 낮으면 표시한다
MIN_CLAIM_TOKENS = 3


def weak_citations(answer: str, sources: list[dict]) -> list[dict]:
    """근거 번호를 달았지만 그 근거의 글과 내용어가 거의 겹치지 않는 문장. 지어낸 내용에 번호만 붙인 경우를 찾는다.
    바꿔 쓴 표현도 걸릴 수 있으므로 오류 판정이 아니라 '확인 필요' 목록이다."""
    vocabulary = {s["n"]: set(tokenize(f"{s.get('title', '')} {s.get('section_path', '')} {s['text']}")) for s in sources}
    flagged = []
    for line in answer.splitlines():
        cited = sorted({int(n) for n in re.findall(r"\[(\d+)\]", line) if int(n) in vocabulary})
        if not cited or line.lstrip().startswith("#"):
            continue
        claim = re.sub(r"\[\d+\]", "", line)
        claim = re.sub(r"[*_`|>]+|^\s*(?:[-+]|\d+\.)\s+", " ", claim).strip()
        tokens = set(tokenize(claim))
        if len(tokens) < MIN_CLAIM_TOKENS:
            continue
        support = set().union(*(vocabulary[n] for n in cited))
        if len(tokens & support) / len(tokens) < WEAK_CITATION_OVERLAP:
            flagged.append({"cited": cited, "text": claim[:120]})
    return flagged


LIMITS_HEADING_RE = re.compile(r"^#+\s*참고 및 한계")
# 짐작 표현. 근거에도 같은 표현이 있으면(예: 계획 문서의 '~할 것으로 예상된다') 근거를 옮긴 것이라 표시하지 않는다.
SPECULATIVE_RE = re.compile(r"것으로 보인다|것으로 보입니다|로 보인다|로 보입니다|아마|추정된다|추정됩니다|짐작|것 같다|것 같습니다|"
                            r"가능성이 있|가능성이 높|예상된다|예상됩니다|추측")
# 문맥 맞추기(실측 2026-10-14, qwen3:14b: 본문 0.64, 표 0.74, 섞인 근거 0.76 토큰/자). 여유를 두어 0.78 로 센다.
GUARD_TOKENS_PER_CHAR = 0.78
TEMPLATE_TOKENS = 150        # 대화 틀(역할 표시 등)
IMAGE_TOKENS = 1300          # 도표 이미지 한 장
MIN_SOURCE_CHARS = 600       # 이보다 짧게 자르느니 순위가 낮은 근거를 뺀다


def uncited_sentences(answer: str, n_sources: int) -> list[str]:
    """유효한 근거 번호가 없는 사실 문장. 제목·표·'확인할 수 없다'는 문장·'참고 및 한계' 절은 보지 않는다.
    지시문은 번호를 붙일 수 없는 내용을 쓰지 말라고 하므로, 여기 걸린 문장은 근거 없이 쓴 것일 수 있다."""
    flagged, in_limits = [], False
    for line in answer.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            in_limits = bool(LIMITS_HEADING_RE.match(stripped))
            continue
        if in_limits or not stripped or stripped.startswith("|") or "확인할 수 없" in stripped:
            continue
        if any(1 <= int(n) <= n_sources for n in re.findall(r"\[(\d+)\]", stripped)):
            continue
        claim = re.sub(r"\*\*[^*]+\*\*", " ", re.sub(r"\[\d+\]", "", stripped))       # '**핵심 요약**' 같은 머리말
        claim = re.sub(r"[*_`>]+|^\s*(?:[-+]|\d+\.)\s+", " ", claim).strip()
        if len(set(tokenize(claim))) >= MIN_CLAIM_TOKENS:
            flagged.append(claim[:120])
    return flagged


def _claim(line: str) -> str:
    claim = re.sub(r"\*\*[^*]+\*\*", " ", re.sub(r"\[\d+\]", "", line.strip()))
    return re.sub(r"[*_`>]+|^\s*(?:[-+]|\d+\.)\s+", " ", claim).strip()


def speculative_sentences(answer: str, sources: list[dict]) -> list[str]:
    """근거에 없는 짐작 표현('~로 보인다', '아마', '추정된다')이 든 문장. 지시문은 짐작으로 채우지 말라고 한다."""
    texts = {s["n"]: s["text"] for s in sources}
    flagged = []
    for line in answer.splitlines():
        if not line.strip() or line.lstrip().startswith(("#", "|")):
            continue
        cited = [int(n) for n in re.findall(r"\[(\d+)\]", line) if int(n) in texts]
        corpus = "\n".join(texts[n] for n in cited) if cited else "\n".join(texts.values())
        if any(m.group(0) not in corpus for m in SPECULATIVE_RE.finditer(line)):
            flagged.append(_claim(line)[:120])
    return flagged


def fit_to_context(labels: list[str], per_source: int, fixed_chars: int, context_tokens: int | None, max_tokens: int,
                   images: int = 0) -> tuple[int, int]:
    """(넣을 근거 수, 근거당 글자 수). 모델 문맥을 넘으면 Ollama 는 입력의 앞부분(지시문)부터 잘라 버린다.
    그래서 지시문·질문·답변 상한·이미지를 먼저 빼고 남는 자리에 근거를 넣는다. 근거당 글자를 MIN_SOURCE_CHARS 까지 줄이고,
    그래도 넘치면 순위가 낮은(뒤쪽) 근거부터 뺀다. 문맥 크기를 모르면(API 모델) 그대로 둔다."""
    if not context_tokens or not labels:
        return len(labels), per_source
    room = (context_tokens - max_tokens - TEMPLATE_TOKENS - images * IMAGE_TOKENS) / GUARD_TOKENS_PER_CHAR - fixed_chars
    floor = min(per_source, MIN_SOURCE_CHARS)
    for n in range(len(labels), 0, -1):
        per = int((room - sum(len(label) + 3 for label in labels[:n])) / n)
        if per >= floor:
            return n, min(per, per_source)
    remaining = int(room - len(labels[0]) - 3)
    if remaining < 100:
        raise ValueError(f"선택한 모델 문맥({context_tokens:,}토큰)에 지시문·질문·답변 상한을 넣을 수 없습니다. 관리자 설정에서 답변 길이 상한을 줄이세요.")
    return 1, min(per_source, remaining)


def fit_context(texts: list[str], per_source: int) -> list[str]:
    """근거당 글자 수 상한으로 자르되, 짧은 근거가 남긴 몫은 잘릴 근거에 앞에서부터 나눠 준다(전체 분량은 그대로).
    표는 끝에서 잘리면 마지막 행(연도별 표라면 최신 연도)이 빠진다."""
    spare = sum(max(0, per_source - len(t)) for t in texts)
    fitted = []
    for t in texts:
        extra = min(spare, max(0, len(t) - per_source))
        spare -= extra
        fitted.append(t[: per_source + extra])
    return fitted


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

    def _chat(self, model: str, messages: list[dict], max_tokens: int = 3000, route: dict | None = None) -> tuple[str, bool]:
        """(답변 글, 길이 상한에 닿아 끊겼는지). 추론 모델은 추론 토큰도 쓴다."""
        if route is not None:
            from ai_transport import chat
            data = chat(route, messages, max_tokens, self.client.metrics)
            choice = data["choices"][0]
            return _clean(choice["message"].get("content") or ""), choice.get("finish_reason") == "length"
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
        choice = data["choices"][0]
        return _clean(choice["message"].get("content") or ""), choice.get("finish_reason") == "length"

    def _prepare(self, question: str, k: int, year: int | None, use_vlm: bool, runtime: dict | None, style: str) -> dict:
        """검색하고 모델에 보낼 메시지를 만든다. 답변 생성 전 단계까지."""
        prompt = system_prompt(style)
        # 웹은 관리자 설정에서 고른 조정값을 넘긴다. 없으면(CLI·색인 점검) 기본값이다.
        tuning: RagSettings = (runtime or {}).get("tuning") or RagSettings()
        search = {"candidates": tuning.search_candidates, "rerank_top": tuning.rerank_top,
                  "rerank": runtime.get("rerank", False) if runtime else None}
        use_vlm = (use_vlm and tuning.figure_images
                   and os.getenv("RAG_ENABLE_VLM", "true").lower() not in {"0", "false", "no"})
        t0 = time.time()
        trend = year is None and bool(TREND_RE.search(question))
        if trend:
            # 같은 문서(판)에서 몇 개씩만 골라 여러 연도의 근거가 들어오게 한다. 고르는 순서는 일반 질문처럼
            # 최신판 우선이라, 근거 수가 모자라면 오래된 판부터 빠진다.
            pool = self.retriever.search(question, k=tuning.trend_pool, year=year, **search)
            per_doc: dict[str, int] = {}
            hits = []
            for h in pool:
                if per_doc.get(h.get("document_id"), 0) < tuning.trend_per_document:
                    per_doc[h.get("document_id")] = per_doc.get(h.get("document_id"), 0) + 1
                    hits.append(h)
            # 최신판부터 제시한다([1]이 가장 최근 판). 같은 판 안에서는 점수순을 지킨다.
            hits = sorted(hits[: max(k, tuning.trend_min_sources)], key=lambda h: -(h.get("year") or 0))
        else:
            # 깨진 근거를 빼고도 k개가 남도록 조금 더 가져온다.
            hits = self.retriever.search(question, k=k + tuning.spare_hits, year=year, **search)
        t_search = time.time() - t0
        # 가장 관련 높은 근거도 관련도가 낮으면 모델에 묻지 않는다(무관한 근거를 엮어 답을 지어내는 것을 막는다).
        # 리랭커 점수(0~1)일 때만 판단한다. RRF 점수는 질문마다 크기가 달라 문턱을 둘 수 없다.
        refusal = ""
        if hits and tuning.min_relevance and all("rerank" in h for h in hits) \
                and max(h["rerank"] for h in hits) < tuning.min_relevance:
            hits, refusal = [], "low_relevance"
        # 글자가 깨진 근거는 모델에 주지 않는다(읽을 수 없는 근거에 번호를 달아 내용을 지어내는 것을 막는다).
        readable = [h for h in hits if not is_garbled(h["text"])]
        found, hits = len(hits), readable if trend else readable[:k]
        unreadable = found - len(readable)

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
        prepared = {"question": question, "sources": sources, "trend": trend, "style": style, "refusal": refusal, "context_trimmed": {},
                    "unreadable_sources": unreadable, "t_search": t_search, "figs": [], "model": "", "messages": [], "route": None, "max_tokens": 0}
        if not sources:
            return prepared

        context_chars = runtime.get("context_chars", 1100) if runtime else CONTEXT_CHARS_PER_SOURCE
        # 도표 이미지는 상위 3개 안에서 1위이거나 리랭커 점수가 아주 높을 때만 쓴다.
        # (무관한 도표도 0.8대 점수를 받는 경우가 있어 기준 점수를 둔다. 기본 0.95)
        figs = [s for s in sources[:3] if s["figure_id"] and (s["n"] == 1 or s["score"] >= tuning.figure_score_min)]
        figs = figs[:1 if runtime and runtime["vision"]["provider"] != "api" else MAX_IMAGES] if use_vlm else []
        if trend:
            # 추이 질문은 여러 판을 견줘야 한다. 1번 판의 이미지 한 장을 붙이면 답이 그 해에서 멈추므로
            # 여러 판의 표를 글로 함께 읽게 한다.
            figs = []
        route = runtime["vision" if figs else "chat"] if runtime else None
        max_tokens = runtime.get("max_tokens", 1500) if runtime else int(os.getenv("RAG_MAX_TOKENS", "3000"))
        local_context = route.get("context") if route and route.get("provider") != "api" else None
        keep, per_source = fit_to_context([s["label"] for s in sources], context_chars, len(prompt) + len(question) + 20,
                                          local_context, max_tokens, len(figs))
        if keep < len(sources) or per_source < context_chars:
            prepared["context_trimmed"] = {"dropped": len(sources) - keep, "per_source_chars": per_source}
            sources = prepared["sources"] = sources[:keep]
            figs = [s for s in figs if s["n"] <= keep]
        texts = fit_context([s["text"] for s in sources], per_source)
        for source, text in zip(sources, texts):
            source["context_text"] = text  # 전체 원문은 보존하고 생성·검증에 사용한 실제 범위도 기록한다.
        context = "\n\n".join(f"{s['label']}\n{text}" for s, text in zip(sources, texts))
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
            messages = [{"role": "system", "content": prompt}, {"role": "user", "content": content}]
        else:
            model = runtime["chat"]["model"] if runtime else TREND_MODEL if trend else TEXT_MODEL
            messages = [{"role": "system", "content": prompt}, {"role": "user", "content": user_text}]
        return {**prepared, "figs": figs, "model": model, "messages": messages, "route": route, "max_tokens": max_tokens}

    def _empty(self, p: dict) -> dict:
        return {"question": p["question"], "answer": NOT_FOUND, "sources": [], "cited": [], "model": "",
                "used_images": [], "unverified": [], "weak_citations": [], "uncited": [], "speculative": [], "refusal": p["refusal"],
                "withheld": "", "context_trimmed": p.get("context_trimmed", {}),
                "trend": p["trend"], "style": p["style"],
                "unreadable_sources": p["unreadable_sources"], "truncated": False,
                "timing": {"search": round(p["t_search"], 2), "generate": 0.0}}

    def _finish(self, p: dict, text: str, t_generate: float, truncated: bool = False) -> dict:
        """모델이 쓴 글에서 인용 번호와 확인되지 않은 수치를 뽑아 응답을 만든다.
        truncated: 답변이 길이 상한(max_tokens)에 닿아 중간에 끊겼다."""
        sources = p["sources"]
        validation_sources = [{**s, "text": s.get("context_text", s["text"])} for s in sources]
        if NOT_FOUND in text and len(re.sub(r"\[\d+\]", "", text).strip()) <= len(NOT_FOUND) + 5:
            text = NOT_FOUND  # "[2] 제공된 자료에서…"처럼 근거 번호가 붙어 나오는 경우 정리
        cited = sorted({int(x) for x in re.findall(r"\[(\d+)\]", text) if 1 <= int(x) <= len(sources)})
        # 근거 번호가 하나도 없는 답은 근거 없이 쓴 것으로 보고 내보내지 않는다. 원문은 관리자가 검토하도록 남긴다.
        refusal, withheld = "", ""
        if text != NOT_FOUND and not cited:
            refusal, withheld, text = "uncited", text, NOT_FOUND
        return {
            "question": p["question"], "answer": text, "sources": sources, "cited": cited, "model": p["model"],
            "used_images": [s["n"] for s in p["figs"]],
            # 연도 등은 문서 제목·장절 경로에만 있는 경우가 있어 함께 대조한다
            "unverified": unverified_numbers(text, [f"{s['title']} {s['section_path']} {s['text']}" for s in validation_sources])
            if text != NOT_FOUND else [],
            "weak_citations": weak_citations(text, validation_sources) if text != NOT_FOUND else [],
            "uncited": uncited_sentences(text, len(sources)) if text != NOT_FOUND else [],
            "speculative": speculative_sentences(text, validation_sources) if text != NOT_FOUND else [],
            "refusal": refusal, "withheld": withheld, "context_trimmed": p.get("context_trimmed", {}),
            "unreadable_sources": p["unreadable_sources"],
            "truncated": truncated, "max_tokens": p["max_tokens"],
            "trend": p["trend"], "style": p["style"],
            "timing": {"search": round(p["t_search"], 2), "generate": round(t_generate, 2)},
        }

    def answer(self, question: str, k: int = 6, year: int | None = None, use_vlm: bool = True,
               runtime: dict | None = None, style: str = "brief") -> dict:
        p = self._prepare(question, k, year, use_vlm, runtime, style)
        if not p["sources"]:
            return self._empty(p)
        t1 = time.time()
        text, truncated = self._chat(p["model"], p["messages"], max_tokens=p["max_tokens"], route=p["route"])
        return self._finish(p, text, time.time() - t1, truncated)

    def answer_stream(self, question: str, k: int = 6, year: int | None = None, use_vlm: bool = True,
                      runtime: dict | None = None, style: str = "brief") -> Iterator[dict]:
        """answer 와 같은 결과를 단계별로 내보낸다: sources(검색 직후) → delta(글 조각)… → done(최종 결과).
        화면은 done 의 answer 를 최종본으로 쓴다(delta 를 이어 붙인 것과 같지만 앞뒤 공백 등이 정리돼 있다)."""
        if runtime is None:
            raise ValueError("실시간 출력은 웹에서 고른 모델 경로가 필요합니다.")
        p = self._prepare(question, k, year, use_vlm, runtime, style)
        yield {"event": "sources", "sources": p["sources"], "model": p["model"], "trend": p["trend"],
               "used_images": [s["n"] for s in p["figs"]], "unreadable_sources": p["unreadable_sources"],
               "timing": {"search": round(p["t_search"], 2)}}
        if not p["sources"]:
            yield {"event": "done", **self._empty(p)}
            return
        from ai_transport import chat_stream
        visible, raw, outcome = ThinkFilter(), [], {}
        pending, cited = "", False
        t1 = time.time()
        for piece in chat_stream(p["route"], p["messages"], p["max_tokens"], self.client.metrics, outcome=outcome):
            raw.append(piece)
            shown = visible.feed(piece)
            if shown:
                pending += shown
                cited = cited or any(1 <= int(n) <= len(p["sources"]) for n in re.findall(r"\[(\d+)\]", pending))
                if cited:
                    yield {"event": "delta", "text": pending}
                    pending = ""
        tail = visible.flush()
        if tail and cited:
            yield {"event": "delta", "text": tail}
        yield {"event": "done", **self._finish(p, _clean("".join(raw)), time.time() - t1, outcome.get("truncated", False))}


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

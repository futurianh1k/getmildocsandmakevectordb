"""오프라인 데모 모드: GPU·모델 서버·API 키 없이 합성데이터로 수집 → 검색 → 답변 → 검증 흐름을 보여 준다.

켜는 법: 환경변수 ``MND_DEMO=1`` (Windows 데모 exe 가 켠다). 합성데이터는 ``demo/`` 에 있고
``scripts/make_synthetic_data.py`` 가 만든다.

모델 대신 쓰는 것(모두 CPU, 외부 통신 없음):
- 임베딩: 글자 n-gram 해시 벡터. 의미를 이해하는 모델이 아니라 어휘가 겹치는 정도를 본다.
- 리랭커: 질문의 내용어(형태소) 가운데 근거에 나오는 비율(0~1). 관리자 설정의 관련도 문턱이 그대로 동작한다.
- 답변: 생성 모델 없이 근거에서 질문과 겹치는 문장·표 행을 골라 근거 번호를 붙인다(발췌형).
  rag_answer 의 생성 후 검증(근거 번호 확인, 원문에 없는 수치 표시)은 실제 모델과 똑같이 거친다.
"""
from __future__ import annotations

import os
import re
import time
import zlib
from math import sqrt
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parent
DEMO_DIR = Path(os.getenv("MND_DEMO_DIR") or ROOT / "demo")
DATASET_DIR = DEMO_DIR / "dataset"
DB_DIR = DEMO_DIR / "vectordb"
RUNS_DIR = DEMO_DIR / "runs"

DIMENSION = 512
ENDPOINT = "offline://local"
EMBED_ROUTE = {"id": "offline:embedding", "label": "오프라인 해시 임베딩(데모)", "model": "offline-hash-ngram-512",
               "provider": "offline", "endpoint": ENDPOINT, "roles": ["embedding"], "min_gpu_mib": 0, "ready": True}
CHAT_ROUTE = {"id": "offline:extractive", "label": "오프라인 발췌형 답변(데모)", "model": "offline-extractive",
              "provider": "offline", "endpoint": ENDPOINT, "roles": ["chat", "vision"], "min_gpu_mib": 0, "ready": True}
RERANK_ROUTE = {"id": "offline:rerank", "label": "오프라인 어휘 재정렬(데모)", "model": "offline-lexical-rerank",
                "provider": "offline", "endpoint": ENDPOINT, "roles": ["rerank"], "min_gpu_mib": 0, "ready": True}
NOT_FOUND = "제공된 자료에서 확인할 수 없습니다."
# 질문에 흔히 붙는 말. 근거와 겹쳐도 관련도로 치지 않는다.
STOPWORDS = {"무엇", "어떻", "어떤", "얼마", "무슨", "어디", "언제", "누구", "왜", "알리", "주", "하", "되", "있", "없", "것", "수",
             "등", "대하", "관하", "말하", "설명", "정리", "궁금", "가지", "보", "나", "이", "그", "저", "좀", "요", "변하",
             "오", "알", "해주", "줄", "다", "현재", "지금", "최근",
             "년", "명", "원", "개", "대", "만", "조", "억", "판", "기준", "몇"}   # 단위 명사


def enabled() -> bool:
    return os.getenv("MND_DEMO", "").lower() in {"1", "true", "yes", "on"}


def database() -> dict:
    """합성데이터 벡터DB. ask_api 가 model_control.database 대신 쓴다."""
    import json
    meta_path = DB_DIR / "index_metadata.json"
    ready = meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if ready else {}
    return {"path": str(DB_DIR), "ready": ready and meta.get("status") == "ready",
            "points": meta.get("stats", {}).get("points", 0), "dimension": meta.get("dimension"),
            "dataset_path": str(DATASET_DIR), "dataset_sha256": meta.get("dataset_sha256")}


# ---------------------------------------------------------------------------
# 임베딩
# ---------------------------------------------------------------------------

WORD_RE = re.compile(r"[가-힣]+|[A-Za-z]+|\d+(?:[.,]\d+)*")


def _features(text: str) -> list[str]:
    if "Query: " in text:          # rag_index 가 질문 앞에 붙이는 지시문은 모든 질문에 같으므로 뺀다
        text = text.split("Query: ", 1)[1]
    out = []
    for word in WORD_RE.findall(text.lower()):
        out.append("w:" + word)
        if len(word) >= 2:
            out.extend("b:" + word[i:i + 2] for i in range(len(word) - 1))
        if len(word) >= 3:
            out.extend("t:" + word[i:i + 3] for i in range(len(word) - 2))
    return out


def embed_one(text: str) -> list[float]:
    vector = [0.0] * DIMENSION
    for feature in _features(text):
        h = zlib.crc32(feature.encode("utf-8"))
        vector[h % DIMENSION] += 1.0 if (h >> 16) & 1 else -1.0
    norm = sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


async def embed(texts: list[str]) -> list[list[float]]:
    return [embed_one(t) for t in texts]


# ---------------------------------------------------------------------------
# 재정렬(관련도)
# ---------------------------------------------------------------------------

def _terms(text: str) -> set[str]:
    from rag_index import tokenize
    return {t for t in tokenize(text) if t not in STOPWORDS and len(t) >= 1}


def rerank(query: str, documents: list[str]) -> list[float]:
    """질문 내용어 가운데 근거에 나오는 비율. 질문에 내용어가 없으면 0."""
    wanted = _terms(query)
    if not wanted:
        return [0.0] * len(documents)
    scores = []
    for doc in documents:
        have = _terms(doc)
        scores.append(round(len(wanted & have) / len(wanted), 4))
    return scores


# ---------------------------------------------------------------------------
# 발췌형 답변
# ---------------------------------------------------------------------------

LABEL_RE = re.compile(r"^\[(\d+)\] ", re.M)
SENTENCE_RE = re.compile(r"(?<=[다요음함됨임])\.\s+|(?<=\.)\s+(?=[가-힣])")
CAPTION_NO_RE = re.compile(r"^\[[^]]*\]\s*")
SKIP_RE = re.compile(r"^발간일 |시연용 합성데이터 -")   # 표지의 발간 정보·안내 문구는 답으로 옮기지 않는다
MAX_UNITS = 5
MAX_PER_SOURCE = 2


def _parse(messages: list[dict]) -> tuple[str, list[tuple[int, str, str]]]:
    """rag_answer 가 만든 사용자 메시지에서 질문과 근거(번호, 머리글, 본문)를 꺼낸다."""
    content = messages[-1]["content"]
    if isinstance(content, list):
        content = "\n".join(part.get("text", "") for part in content if part.get("type") == "text")
    body, _, question = content.partition("\n\n[질문]\n")
    body = body.removeprefix("[근거]\n")
    starts = [m.start() for m in LABEL_RE.finditer(body)]
    sources = []
    for i, start in enumerate(starts):
        block = body[start: starts[i + 1] if i + 1 < len(starts) else len(body)].strip()
        label, _, text = block.partition("\n")
        sources.append((int(LABEL_RE.match(label).group(1)), label, text.strip()))
    return question.strip(), sources


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_row(line: str) -> bool:
    """표의 한 행. 데이터셋은 '칸 | 칸' 으로, 마크다운 표는 '| 칸 | 칸 |' 으로 적는다."""
    return line.startswith("|") or " | " in line


def _units(text: str) -> list[str]:
    """근거 본문을 답에 옮길 단위로 나눈다. 문장, 그리고 표의 행은 '첫 칸: 열 이름 값' 형태의 한 줄."""
    units, header, caption = [], None, ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("[표") or line.startswith("[도표"):
            caption, header = line, None
            continue
        if _is_row(line):
            cells = _cells(line)
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            if header is None:
                header = cells
                continue
            pairs = [f"{h} {v}" for h, v in zip(header[1:], cells[1:]) if v]
            row = f"{cells[0]}: " + ", ".join(pairs) if pairs else cells[0]
            # 표 제목을 앞에 붙여 행만 떼어 와도 무엇의 수치인지 알 수 있게 한다
            units.append(f"{CAPTION_NO_RE.sub('', caption)} - {row}" if caption else row)
            continue
        header, caption = None, ""
        units.extend(s.strip() for s in SENTENCE_RE.split(line) if len(s.strip()) >= 8)
    return units


def compose(messages: list[dict]) -> str:
    question, sources = _parse(messages)
    wanted = _terms(question)
    report = "### 참고 및 한계" in messages[0]["content"] or "## (질문의 주제" in messages[0]["content"]
    picked, seen = [], set()
    for n, _label, text in sources:
        scored = []
        for order, unit in enumerate(_units(text)):
            if SKIP_RE.search(unit) or unit in seen:
                continue
            common = wanted & _terms(unit)
            words = [t for t in common if not t[0].isdigit()]
            # 숫자(연도 등)만 겹치는 문장은 질문과 상관없는 경우가 많아 내용어가 하나는 겹쳐야 고른다
            overlap = len(words) + 0.5 * (len(common) - len(words))
            if words:
                scored.append({"overlap": overlap, "n": n, "order": order, "unit": unit})
        scored.sort(key=lambda u: (-u["overlap"], u["order"]))
        for u in scored[:MAX_PER_SOURCE]:
            seen.add(u["unit"])
            picked.append(u)
    if not picked:
        return NOT_FOUND
    # 질문과 많이 겹치는 것부터 고르고, 같으면 앞 번호(최신판 우선으로 매긴 근거)를 고른다
    best = sorted(picked, key=lambda u: (-u["overlap"], u["n"], u["order"]))[:MAX_UNITS]
    lead, rest = best[0], sorted(best[1:], key=lambda u: (u["n"], u["order"]))   # 나머지는 근거·원문 순서대로
    lines = [f"{u['unit'].rstrip(' .')}. [{u['n']}]" for u in [lead, *rest]]
    if not report:
        return lines[0] + ("\n\n" + "\n".join("- " + line for line in lines[1:]) if len(lines) > 1 else "")
    topic = re.sub(r"[?？.!]+$", "", question).strip()
    parts = [f"## {topic}", "", f"**핵심 요약** {lines[0]}", ""]
    if len(lines) > 1:
        parts += ["### 근거에서 찾은 내용"] + ["- " + line for line in lines[1:]] + [""]
    parts += ["### 참고 및 한계",
              "- 오프라인 데모 모드의 답이다. 생성 모델 없이 근거의 문장과 표 행을 그대로 발췌해 구성했다.",
              "- 근거 자료는 시연용 합성데이터이며 실제 국방 정책·통계와 무관하다."]
    return "\n".join(parts)


def chat(route: dict, messages: list[dict], max_tokens: int) -> dict:
    return {"model": route["model"], "choices": [{"message": {"content": compose(messages)}, "finish_reason": "stop"}],
            "usage": None}


def chat_stream(route: dict, messages: list[dict], max_tokens: int, outcome: dict | None = None) -> Iterator[str]:
    text = compose(messages)
    for i in range(0, len(text), 24):
        time.sleep(0.015)       # 실시간 출력이 화면에 보이도록 조금씩 내보낸다
        yield text[i:i + 24]
    if outcome is not None:
        outcome["truncated"] = False

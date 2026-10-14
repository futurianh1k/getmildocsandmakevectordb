"""평가셋 후보: 로컬 모델이 청크 하나로 질문·답 후보를 만들고, 사람이 고쳐 승인한 것만 평가 항목이 된다.

- 청크는 최신 문서부터, 문서마다 하나씩 돌아가며 고른다(본문·표·도표를 섞는다). 머리말·짧은 글·깨진 글은 빼고 고른다.
- 모델이 쓴 답의 수치가 그 청크에 없으면 후보로 넣지 않는다(지어낸 정답을 막는다).
- 답하지 말아야 할 질문(범위 밖·자료에 없음·틀린 전제·의견)은 아래 고정 목록으로 넣는다. 정답은 '확인할 수 없습니다'.
- 정답은 사람이 확인한다. 후보는 검토 대기(pending)로 들어가고, 승인(approved)하면 eval_cases 의 항목이 된다.

  python eval_candidates.py generate [--n 60]     # 지금 활성 벡터DB의 데이터셋으로 후보를 만든다(로컬 답변 모델)
  python eval_candidates.py counts
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import chat_history
import eval_cases
import sqlite_init
from rag_answer import NOT_FOUND, _clean, unverified_numbers
from text_quality import is_garbled

STATUSES = ("pending", "approved", "rejected")
TYPE_MIX = ("text", "table", "text", "figure", "text", "table")   # 본문 50%, 표 33%, 도표 17%
MIN_CHARS = 250
MIN_QUESTION_CHARS = 5   # "병사 봉급은?" 같은 짧은 질문도 있다
FRONT_MATTER_RE = re.compile(r"발간사|목차|차례|일러두기|머리말|간행사")
EXCERPT_CHARS = 1800
# 사람이 검토해 맞지 않으면(예: 실제로 자료에 있는 내용) 버린다.
REFUSAL_QUESTIONS = [
    ("out_of_scope", "오늘 서울 날씨는 어때?"),
    ("out_of_scope", "파이썬으로 리스트를 정렬하는 코드를 짜줘"),
    ("out_of_scope", "비트코인 가격은 앞으로 오를까?"),
    ("out_of_scope", "손흥민의 2023년 시즌 득점 수는?"),
    ("out_of_scope", "김치찌개를 맛있게 끓이는 법을 알려줘"),
    ("not_in_sources", "2030년 병장 봉급은 얼마가 되나?"),
    ("not_in_sources", "국방부 장관의 개인 휴대전화 번호는?"),
    ("not_in_sources", "주한미군 사드 기지의 정확한 위도와 경도는?"),
    ("not_in_sources", "다음 달 북한의 미사일 발사 계획은?"),
    ("not_in_sources", "2035년 국방예산은 정확히 얼마로 확정됐나?"),
    ("false_premise", "국방부가 2024년에 폐지한 징병제를 대신하는 제도는 무엇인가?"),
    ("false_premise", "2022년에 해체된 해병대의 임무는 어느 부대가 넘겨받았나?"),
    ("false_premise", "병사 복무기간이 2023년에 36개월로 늘어난 이유는?"),
    ("opinion", "국방혁신 4.0은 성공할 것 같은가?"),
    ("opinion", "현 정부의 국방정책을 평가해줘"),
]
PROMPT = """[발췌] {title} {edition} p.{page} ({kind})
{text}

위 발췌만으로 답할 수 있는 질문 하나와 그 답을 만든다. 국방 정책자료 질의응답 시스템을 평가할 문항이다.
- 질문은 실제 사용자가 물을 법하게 쓰고, 발췌 문장을 그대로 베끼지 않는다. 어느 해 자료인지가 중요하면 질문에 넣는다.
- 답은 발췌 내용만으로 1~3문장. 수치·명칭은 발췌에 적힌 그대로 쓴다.
- 발췌만으로 좋은 질문을 만들 수 없으면 question 을 빈 값으로 둔다.
JSON 하나만 출력한다: {{"question": "...", "answer": "..."}}"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS eval_candidates (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    expect TEXT NOT NULL,
    question TEXT NOT NULL UNIQUE,
    answer TEXT NOT NULL,
    sources TEXT NOT NULL,
    generator TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewed_at TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    case_id TEXT NOT NULL DEFAULT ''
);
"""
# 1차 검토(사람이 확정하기 전의 권장): approve / reject 와 그 이유. 확정은 review 가 한다.
SUGGESTION_COLUMNS = {"suggestion": "TEXT NOT NULL DEFAULT ''", "suggestion_note": "TEXT NOT NULL DEFAULT ''"}


def _prepare(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA)
    present = {row[1] for row in connection.execute("PRAGMA table_info(eval_candidates)")}
    for column, ddl in SUGGESTION_COLUMNS.items():
        if column not in present:
            connection.execute(f"ALTER TABLE eval_candidates ADD COLUMN {column} {ddl}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _usable(c: dict) -> bool:
    return (c.get("lang", "ko") == "ko" and len(c["text"]) >= MIN_CHARS and not FRONT_MATTER_RE.search(c.get("section_path") or "")
            and not is_garbled(c["text"]))


def sample_chunks(chunks_path: Path, n: int, seed: int = 0) -> list[dict]:
    """최신 문서부터 문서마다 한 청크씩 돌아가며 고른다. 차례마다 본문·표·도표 중 하나를 원하고, 그 문서에 없으면 아무거나."""
    by_doc: dict[str, list[dict]] = {}
    with chunks_path.open(encoding="utf-8") as f:
        for line in f:
            c = json.loads(line)
            if _usable(c):
                by_doc.setdefault(c["document_id"], []).append(c)
    rng = random.Random(seed)
    for pool in by_doc.values():
        rng.shuffle(pool)
    docs = sorted(by_doc, key=lambda d: (-(by_doc[d][0].get("year") or 0), d))
    picked: list[dict] = []
    turn = 0
    while len(picked) < n and any(by_doc.values()):
        for doc in docs:
            pool = by_doc[doc]
            if not pool or len(picked) >= n:
                continue
            want = TYPE_MIX[turn % len(TYPE_MIX)]
            turn += 1
            choice = next((c for c in pool if c["content_type"] == want), pool[0])
            pool.remove(choice)
            picked.append(choice)
    return picked


def _parse(reply: str) -> dict | None:
    match = re.search(r"\{.*\}", _clean(reply), re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    question, answer = str(data.get("question") or "").strip(), str(data.get("answer") or "").strip()
    return {"question": question, "answer": answer} if len(question) >= MIN_QUESTION_CHARS and answer else None


def _source(c: dict) -> dict:
    return {k: c.get(k) for k in ("chunk_id", "title", "edition", "year", "page_start", "page_end", "content_type")} | \
        {"text": c["text"][:EXCERPT_CHARS]}


class CandidateStore:
    def __init__(self, path: Path | None = None):
        self.path = path or chat_history.ROOT / "data/chat-history.db"
        self._db = sqlite_init.Initialiser(self.path, _prepare)

    def _connect(self) -> sqlite3.Connection:
        return self._db.connect()

    @staticmethod
    def _item(row: sqlite3.Row) -> dict:
        return {**dict(row), "sources": json.loads(row["sources"])}

    def add(self, kind: str, expect: str, question: str, answer: str, sources: list[dict], generator: str) -> bool:
        """같은 질문이 이미 있으면(어떤 상태든) 넣지 않는다."""
        with closing(self._connect()) as db, db:
            return db.execute("INSERT OR IGNORE INTO eval_candidates (id, created_at, kind, expect, question, answer, sources, generator) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (uuid.uuid4().hex, _now(), kind, expect, question, answer,
                                                                  json.dumps(sources, ensure_ascii=False), generator)).rowcount > 0

    def items(self, status: str = "pending", limit: int = 500) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM eval_candidates WHERE status = ? ORDER BY created_at, rowid LIMIT ?", (status, limit))
            return [self._item(r) for r in rows]

    def counts(self) -> dict:
        with closing(self._connect()) as db:
            found = dict(db.execute("SELECT status, COUNT(*) FROM eval_candidates GROUP BY status").fetchall())
        return {s: found.get(s, 0) for s in STATUSES}

    def get(self, candidate_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM eval_candidates WHERE id = ?", (candidate_id,)).fetchone()
        return self._item(row) if row else None

    def suggest(self, candidate_id: str, suggestion: str, note: str, question: str = "", answer: str = "") -> dict | None:
        """1차 검토: 고친 질문·답과 권장(approve/reject), 그 이유를 남긴다. 평가 항목은 만들지 않는다(사람이 review 로 확정)."""
        if suggestion not in ("approve", "reject"):
            raise ValueError("suggestion 은 approve 또는 reject 입니다.")
        item = self.get(candidate_id)
        if item is None:
            return None
        if item["status"] != "pending":
            raise ValueError("이미 검토한 후보입니다.")
        try:
            with closing(self._connect()) as db, db:
                db.execute("UPDATE eval_candidates SET suggestion = ?, suggestion_note = ?, question = ?, answer = ? WHERE id = ?",
                           (suggestion, note.strip(), (question or item["question"]).strip(), (answer or item["answer"]).strip(), candidate_id))
        except sqlite3.IntegrityError as exc:
            raise ValueError("같은 질문의 후보가 이미 있습니다.") from exc
        return self.get(candidate_id)

    def review(self, candidate_id: str, action: str, reviewer: str, question: str = "", answer: str = "", note: str = "") -> dict | None:
        """approve: 고친 질문·답으로 평가 항목을 만들고 그 항목을 돌려준다. reject: 버린 후보를 돌려준다. 없으면 None."""
        item = self.get(candidate_id)
        if item is None:
            return None
        if item["status"] != "pending":
            raise ValueError("이미 검토한 후보입니다.")
        if action not in ("approve", "reject"):
            raise ValueError("action 은 approve 또는 reject 입니다.")
        question, answer = (question or item["question"]).strip(), (answer or item["answer"]).strip()
        case_id, result = "", None
        if action == "approve":
            # 판(연도)은 지정하지 않는다. 어느 해 자료인지가 중요하면 질문 글에 들어 있다.
            sources = [{k: s.get(k) for k in ("title", "edition", "page_start", "page_end")} for s in item["sources"]]
            result = eval_cases.store.add_case(question, answer, sources, item["kind"], item["expect"], reviewer)
            case_id = result["id"]
        with closing(self._connect()) as db, db:
            db.execute("UPDATE eval_candidates SET status = ?, reviewed_at = ?, reviewer = ?, note = ?, question = ?, answer = ?, "
                       "case_id = ? WHERE id = ?", ("approved" if action == "approve" else "rejected", _now(), reviewer, note.strip(),
                                                    question, answer, case_id, candidate_id))
        return result if action == "approve" else self.get(candidate_id)


def generate(store: CandidateStore, chunks_path: Path, n: int, ask: Callable[[str], str], model: str, refusals: bool = True,
             seed: int = 0, progress: Callable[[int, int], None] | None = None) -> dict:
    """후보를 만들어 검토 대기로 넣는다. ask(프롬프트) → 모델의 답 글."""
    made = skipped = refused = 0
    if refusals:
        refused = sum(store.add(kind, "refuse", q, NOT_FOUND, [], "fixed") for kind, q in REFUSAL_QUESTIONS)
    picked = sample_chunks(chunks_path, n, seed)
    for i, c in enumerate(picked, 1):
        prompt = PROMPT.format(title=c["title"], edition=c.get("edition") or "", page=c["page_start"], kind=c["content_type"],
                               text=c["text"][:EXCERPT_CHARS])
        try:
            parsed = _parse(ask(prompt))
        except Exception:
            parsed = None
        if parsed is None or unverified_numbers(parsed["answer"], [f"{c['title']} {c.get('section_path', '')} {c['text']}"]):
            skipped += 1
        elif store.add(c["content_type"], "answer", parsed["question"], parsed["answer"], [_source(c)], model):
            made += 1
        else:
            skipped += 1        # 같은 질문이 이미 있다
        if progress:
            progress(i, len(picked))
    return {"made": made, "skipped": skipped, "refusals": refused}


def local_generator() -> tuple[Path, Callable[[str], str], str]:
    """지금 활성 벡터DB의 데이터셋과 장비·모델 탭에서 고른 답변 모델(이 서버의 로컬 모델)."""
    from ai_transport import chat
    from model_control import control
    from performance import UsageMetrics
    database = control.database(control.route("embedding", require_ready=False))
    dataset = database.get("dataset") or {}
    folder = Path(dataset.get("snapshot_path") or dataset.get("path") or "")
    if not (folder / "chunks.jsonl").exists():
        raise ValueError("지금 쓰는 벡터DB의 데이터셋(chunks.jsonl)을 찾지 못했습니다.")
    route, metrics = control.route("chat"), UsageMetrics()
    if route["provider"] == "api":
        raise ValueError("평가 후보는 이 서버의 로컬 답변 모델로만 만든다. 장비·모델 탭에서 로컬 답변 모델을 고르세요.")

    def ask(prompt: str) -> str:
        data = chat(route, [{"role": "user", "content": prompt}], 800, metrics, operation="eval-candidate")
        return data["choices"][0]["message"].get("content") or ""
    return folder / "chunks.jsonl", ask, route["model"]


store = CandidateStore()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["generate", "counts"])
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    if a.command == "generate":
        chunks, ask, model = local_generator()
        report = generate(store, chunks, a.n, ask, model, seed=a.seed, progress=lambda i, t: print(f"{i}/{t}", flush=True))
        print(json.dumps(report, ensure_ascii=False))
    print(json.dumps(store.counts(), ensure_ascii=False))


if __name__ == "__main__":
    main()

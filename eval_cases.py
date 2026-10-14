"""평가셋: 대화 기록에서 고른 질문을 기준 답과 함께 모아 두고, 모델·벡터DB·설정을 바꾼 뒤 다시 물어 비교한다.

- 평가 항목(case): 질문, 기준 답(고친 답이 있으면 그것, 없으면 그때의 답), 기준 근거(그 답이 인용한 문서와 쪽)
- 실행(run): 그 시점의 설정으로 모든 항목에 다시 답하게 한 결과와, 기준 답과 비교한 값

비교는 글자 대조로 하는 어림이다. 기준 답의 수치가 새 답에도 있는지, 기준 근거의 쪽이 다시 검색됐는지를 보고
사람이 볼 항목(verdict=check)을 골라 줄 뿐, 새 답이 옳은지는 판정하지 않는다.
대화 기록과 같은 SQLite 파일(data/chat-history.db)을 쓴다. 재실행한 질문은 대화 기록에 남기지 않는다.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import chat_history
import sqlite_init

logger = logging.getLogger(__name__)
SOURCE_RECALL_MIN = 0.5   # 기준 근거의 쪽이 이 비율보다 적게 다시 잡히면 사람이 볼 항목으로 표시한다
ANSWER_FAILED = "답변 생성에 실패했습니다."
SCHEMA = """
CREATE TABLE IF NOT EXISTS eval_cases (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    turn_id TEXT UNIQUE,
    question TEXT NOT NULL,
    year INTEGER,
    style TEXT NOT NULL,
    reference_answer TEXT NOT NULL,
    reference_sources TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_runs (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    runtime TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS eval_results (
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    record TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id)
);
"""
# 나중에 더한 열. kind: history(대화 기록에서 올림) 또는 후보의 종류(text·table·figure·out_of_scope 등),
# expect: answer(기준 답과 견준다) / refuse('확인할 수 없습니다'로 답해야 통과), approved_by: 후보를 승인한 사람.
CASE_COLUMNS = {"kind": "TEXT NOT NULL DEFAULT 'history'", "expect": "TEXT NOT NULL DEFAULT 'answer'",
                "approved_by": "TEXT NOT NULL DEFAULT ''"}
EXPECTS = ("answer", "refuse")


def _prepare(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA)
    present = {row[1] for row in connection.execute("PRAGMA table_info(eval_cases)")}
    for column, ddl in CASE_COLUMNS.items():
        if column not in present:
            connection.execute(f"ALTER TABLE eval_cases ADD COLUMN {column} {ddl}")


# 이 프로세스가 돌리고 있는 실행. 여기 없는데 '진행 중'으로 남은 실행은 서버가 꺼지며 끊긴 것이다.
ACTIVE: set[str] = set()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _numbers(text: str) -> list[str]:
    """글에 나온 수치(두 자리 이상이거나 쉼표·소수점이 있는 것). 근거 번호 [n]과 한 자리 숫자(목록 번호 등)는 뺀다."""
    found: list[str] = []
    for number in re.findall(r"(?<![\d.,])\d(?:[\d,]*\d)?(?:\.\d+)?", re.sub(r"\[\d+\]", "", text)):
        if (len(number) >= 2) and number not in found:
            found.append(number)
    return found


def compare(reference_answer: str, reference_sources: list[dict], result: dict | None, expect: str = "answer") -> dict:
    """새 답을 기준 답과 견준다. result 가 None 이면 답을 내지 못한 것이다.
    number_recall: 기준 답의 수치 가운데 새 답에도 있는 비율. source_recall: 기준 근거(문서·쪽) 가운데 다시 검색된 비율.
    견줄 것이 없으면 None. expect=refuse 인 항목은 '확인할 수 없습니다'로 답했을 때만 통과한다."""
    if result is None:
        return {"status": "error", "number_recall": None, "source_recall": None, "missing_numbers": [], "verdict": "check"}
    status = chat_history._status(result)
    if expect == "refuse":
        return {"status": status, "number_recall": None, "source_recall": None, "missing_numbers": [],
                "verdict": "ok" if status == "not_found" else "check"}
    answer = result.get("answer") or ""
    wanted = _numbers(reference_answer)
    missing = [n for n in wanted if not re.search(r"(?<![\d.,])" + re.escape(n) + r"(?!\d)", answer)]
    number_recall = 1 - len(missing) / len(wanted) if wanted else None
    found_pages = {(s.get("title"), s.get("page_start")) for s in result.get("sources", [])}
    hits = sum((s.get("title"), s.get("page_start")) in found_pages for s in reference_sources)
    source_recall = hits / len(reference_sources) if reference_sources else None
    check = (status != "answered" or (number_recall is not None and number_recall < 1)
             or (source_recall is not None and source_recall < SOURCE_RECALL_MIN))
    return {"status": status, "number_recall": number_recall, "source_recall": source_recall,
            "missing_numbers": missing, "verdict": "check" if check else "ok"}


def _average(values: list[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return round(sum(known) / len(known), 3) if known else None


def summarise(results: list[dict]) -> dict:
    by_status = {s: sum(r["status"] == s for r in results) for s in chat_history.STATUSES}
    refuse = [r for r in results if r.get("expect") == "refuse"]
    return {"total": len(results), **by_status, "check": sum(r["verdict"] == "check" for r in results),
            # 답하지 말아야 할 항목 가운데 실제로 '확인할 수 없습니다'라고 답한 수
            "refuse_total": len(refuse), "refused": sum(r["verdict"] == "ok" for r in refuse),
            "number_recall": _average([r["number_recall"] for r in results]),
            "source_recall": _average([r["source_recall"] for r in results]),
            "average_seconds": _average([r.get("seconds") for r in results])}


class EvalStore:
    def __init__(self, path: Path | None = None):
        self.path = path or chat_history.ROOT / "data/chat-history.db"
        self._db = sqlite_init.Initialiser(self.path, _prepare)

    def _connect(self) -> sqlite3.Connection:
        return self._db.connect()

    # ---- 평가 항목 ------------------------------------------------------

    @staticmethod
    def _case(row: sqlite3.Row) -> dict:
        return {**dict(row), "reference_sources": json.loads(row["reference_sources"])}

    def promote(self, turn: dict) -> dict:
        """대화 기록 한 건을 평가 항목으로 올린다. 이미 올린 기록이면 기준 답과 근거를 지금 것으로 고친다."""
        reference = turn.get("corrected_answer") or (turn["answer"] if turn["status"] == "answered" else "")
        if not reference:
            raise ValueError("기준으로 삼을 답이 없습니다. 답을 낸 기록이거나 고친 답이 있어야 합니다.")
        cited = set(turn.get("cited") or [])
        sources = [{k: s.get(k) for k in ("title", "edition", "page_start", "page_end")}
                   for s in turn.get("sources", []) if s.get("n") in cited]
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO eval_cases (id, created_at, turn_id, question, year, style, reference_answer, reference_sources) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(turn_id) DO UPDATE SET "
                       "reference_answer = excluded.reference_answer, reference_sources = excluded.reference_sources",
                       (uuid.uuid4().hex, _now(), turn["id"], turn["question"], turn.get("year"), turn.get("style") or "report",
                        reference, json.dumps(sources, ensure_ascii=False)))
            return self._case(db.execute("SELECT * FROM eval_cases WHERE turn_id = ?", (turn["id"],)).fetchone())

    def add_case(self, question: str, reference_answer: str, reference_sources: list[dict], kind: str, expect: str,
                 approved_by: str, year: int | None = None, style: str = "report") -> dict:
        """사람이 승인한 후보를 평가 항목으로 넣는다(대화 기록과 이어지지 않는다)."""
        if expect not in EXPECTS:
            raise ValueError(f"expect 는 {', '.join(EXPECTS)} 중 하나입니다.")
        case_id = uuid.uuid4().hex
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO eval_cases (id, created_at, question, year, style, reference_answer, reference_sources, kind, expect, "
                       "approved_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (case_id, _now(), question, year, style, reference_answer, json.dumps(reference_sources, ensure_ascii=False),
                        kind, expect, approved_by))
            return self._case(db.execute("SELECT * FROM eval_cases WHERE id = ?", (case_id,)).fetchone())

    def cases(self) -> list[dict]:
        with closing(self._connect()) as db:
            return [self._case(r) for r in db.execute("SELECT * FROM eval_cases ORDER BY created_at, rowid")]

    def case_for_turn(self, turn_id: str) -> str:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id FROM eval_cases WHERE turn_id = ?", (turn_id,)).fetchone()
        return row["id"] if row else ""

    def delete_case(self, case_id: str) -> bool:
        with closing(self._connect()) as db, db:
            return db.execute("DELETE FROM eval_cases WHERE id = ?", (case_id,)).rowcount > 0

    # ---- 실행 -----------------------------------------------------------

    def create_run(self, name: str) -> str:
        run_id = uuid.uuid4().hex
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO eval_runs (id, created_at, name, status) VALUES (?, ?, ?, 'running')", (run_id, _now(), name.strip()))
        ACTIVE.add(run_id)
        return run_id

    def save_result(self, run_id: str, position: int, case: dict, record: dict) -> None:
        # 항목을 나중에 고치거나 지워도 이 실행이 무엇과 견줬는지 남도록 질문과 기준 답을 함께 둔다.
        record = {"question": case["question"], "year": case["year"], "style": case["style"], "expect": case.get("expect", "answer"),
                  "reference_answer": case["reference_answer"], "reference_sources": case["reference_sources"], **record}
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO eval_results VALUES (?, ?, ?, ?)",
                       (run_id, case["id"], position, json.dumps(record, ensure_ascii=False)))

    def finish_run(self, run_id: str, status: str, runtime: dict) -> None:
        results = self._results(run_id)
        with closing(self._connect()) as db, db:
            db.execute("UPDATE eval_runs SET status = ?, finished_at = ?, total = ?, runtime = ?, summary = ? WHERE id = ?",
                       (status, _now(), len(results), json.dumps(runtime, ensure_ascii=False),
                        json.dumps(summarise(results), ensure_ascii=False), run_id))
        ACTIVE.discard(run_id)

    def _results(self, run_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT case_id, record FROM eval_results WHERE run_id = ? ORDER BY position", (run_id,)).fetchall()
        return [{"case_id": r["case_id"], **json.loads(r["record"])} for r in rows]

    @staticmethod
    def _run(row: sqlite3.Row, active: frozenset[str]) -> dict:
        """active 는 행을 읽기 전에 떠 둔 진행 중 목록이다. 읽은 뒤에 보면, 그 사이 끝난 실행이
        '진행 중인데 목록에 없다'로 보여 중단된 것으로 잘못 표시된다."""
        run = {**dict(row), "runtime": json.loads(row["runtime"]), "summary": json.loads(row["summary"])}
        if run["status"] == "running" and run["id"] not in active:
            run["status"] = "interrupted"
        return run

    def runs(self) -> list[dict]:
        active = frozenset(ACTIVE)
        with closing(self._connect()) as db:
            return [self._run(r, active) for r in db.execute("SELECT * FROM eval_runs ORDER BY created_at DESC, rowid DESC")]

    def run(self, run_id: str) -> dict | None:
        active = frozenset(ACTIVE)
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM eval_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        results = self._results(run_id)
        return {**self._run(row, active), "done": len(results), "results": results}

    def delete_run(self, run_id: str) -> bool:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM eval_results WHERE run_id = ?", (run_id,))
            return db.execute("DELETE FROM eval_runs WHERE id = ?", (run_id,)).rowcount > 0


def run_cases(evals: EvalStore, run_id: str, cases: list[dict], answer: Callable[[dict], tuple[dict, dict]]) -> None:
    """항목마다 answer(case) → (답변 결과, 실행 조건)을 받아 기준 답과 견줘 저장한다. 한 항목의 실패가 실행을 멈추지 않는다."""
    runtime: dict = {}
    status = "complete"
    try:
        for position, case in enumerate(cases):
            try:
                result, used = answer(case)
                runtime = runtime or chat_history._runtime_view(used)
            except Exception:
                logger.exception("평가 항목 실행 실패: %s", case["id"])
                evals.save_result(run_id, position, case, {**compare(case["reference_answer"], case["reference_sources"], None,
                                                                   case.get("expect", "answer")),
                                                           "answer": "", "error": ANSWER_FAILED, "sources": [], "seconds": None})
                continue
            timing = result.get("timing") or {}
            sources = [{k: s.get(k) for k in ("n", "title", "edition", "page_start", "page_end", "content_type")}
                       for s in result.get("sources", [])]
            evals.save_result(run_id, position, case, {
                **compare(case["reference_answer"], case["reference_sources"], result, case.get("expect", "answer")),
                "answer": result.get("answer") or "", "error": "", "sources": sources, "cited": result.get("cited") or [],
                "model": result.get("model") or "", "unverified": result.get("unverified") or [],
                "truncated": bool(result.get("truncated")),
                "seconds": round(sum(timing.get(k) or 0 for k in ("search", "generate")), 2) if timing else None})
    except Exception:
        logger.exception("평가 실행 실패: %s", run_id)
        status = "failed"
    finally:
        evals.finish_run(run_id, status, runtime)


store = EvalStore()

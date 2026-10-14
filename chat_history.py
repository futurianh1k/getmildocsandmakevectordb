"""질의응답 기록 보존: 재학습 자료와 대화 분석을 위해 질문·답변·근거·실행 조건을 SQLite 에 남긴다.

한 번의 질문과 답이 기록 한 건(turn)이다. 목록·검색·통계에 쓰는 값은 열로, 나머지(근거 원문, 검증 경고, 실행 조건)는
record 열의 JSON 으로 둔다. 근거 원문을 함께 남기는 이유는 데이터셋을 다시 만들면 청크가 바뀌어, 나중에는
그 답이 무엇을 보고 쓰였는지 되찾을 수 없기 때문이다. API 키와 엔드포인트는 남기지 않는다.

CHAT_HISTORY=off 로 기록을 끈다.
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import sqlite_init

ROOT = Path(__file__).resolve().parent
SCHEMA_VERSION = 5
RATINGS = {"up": 1, "down": -1}
STATUSES = ("answered", "not_found", "error")
EXPORT_FORMATS = ("records", "training")
SOURCE_FIELDS = ("n", "chunk_id", "title", "edition", "year", "page_start", "page_end", "section_path", "content_type",
                 "visual_type", "score", "text", "label", "source_url", "figure_id")
RESULT_FIELDS = ("cited", "used_images", "unverified", "weak_citations", "uncited", "speculative", "refusal", "withheld",
                 "context_trimmed", "unreadable_sources",
                 "truncated", "trend", "timing")
SUMMARY_COLUMNS = ("id", "created_at", "session_id", "question", "year", "style", "status", "model", "seconds",
                   "n_sources", "n_cited", "n_unverified", "n_weak", "truncated", "rating", "username", "user_id", "user_rating")
FEEDBACK_COLUMNS = ("feedback_note", "corrected_answer", "feedback_at", "user_note", "user_feedback_at")
# 목록·통계·학습용 내보내기가 쓰는 평가: 관리자의 검수가 있으면 그것, 없으면 질문한 사람의 평가.
EFFECTIVE_RATING = "COALESCE(rating, user_rating)"
SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL,
    year INTEGER,
    style TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    seconds REAL,
    n_sources INTEGER NOT NULL DEFAULT 0,
    n_cited INTEGER NOT NULL DEFAULT 0,
    n_unverified INTEGER NOT NULL DEFAULT 0,
    n_weak INTEGER NOT NULL DEFAULT 0,
    truncated INTEGER NOT NULL DEFAULT 0,
    record TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_created ON turns (created_at);
CREATE INDEX IF NOT EXISTS turns_session ON turns (session_id);
"""
# 2: 사람의 평가. rating 은 1(좋은 답) / -1(아쉬운 답) / NULL(평가 없음).
MIGRATIONS = {2: ("ALTER TABLE turns ADD COLUMN rating INTEGER", "ALTER TABLE turns ADD COLUMN feedback_note TEXT NOT NULL DEFAULT ''",
                  "ALTER TABLE turns ADD COLUMN corrected_answer TEXT NOT NULL DEFAULT ''",
                  "ALTER TABLE turns ADD COLUMN feedback_at TEXT NOT NULL DEFAULT ''"),
              # 3: 질문한 계정(로그인을 쓰지 않는 설치에서는 빈 값)
              3: ("ALTER TABLE turns ADD COLUMN username TEXT NOT NULL DEFAULT ''",),
              # 4: 계정 id. 이름은 지운 뒤 다시 만들 수 있어 소유자 확인에는 id 를 쓴다.
              4: ("ALTER TABLE turns ADD COLUMN user_id TEXT NOT NULL DEFAULT ''",),
              # 5: 질문한 사람의 평가. rating·feedback_note·corrected_answer 는 관리자의 검수로만 쓴다.
              #    이전 기록의 평가는 누가 남겼는지 알 수 없어 그대로 관리자 칸에 둔다.
              5: ("ALTER TABLE turns ADD COLUMN user_rating INTEGER", "ALTER TABLE turns ADD COLUMN user_note TEXT NOT NULL DEFAULT ''",
                  "ALTER TABLE turns ADD COLUMN user_feedback_at TEXT NOT NULL DEFAULT ''")}


def enabled() -> bool:
    return os.getenv("CHAT_HISTORY", "on").strip().lower() not in {"0", "off", "false", "no"}


def _runtime_view(runtime: dict) -> dict:
    """답을 만든 조건 중 재현·비교에 쓰는 것만 고른다(키·주소는 남기지 않는다)."""
    def route(role: str, field: str) -> str:
        return (runtime.get(role) or {}).get(field, "")
    return {"chat_model": route("chat", "model"), "chat_provider": route("chat", "provider"),
            "vision_model": route("vision", "model"), "embedding_model": route("embedding", "model"),
            "reranker": route("rerank", "model"), "database": runtime.get("database", ""),
            "context_chars": runtime.get("context_chars"), "max_tokens": runtime.get("max_tokens"), "k": runtime.get("k")}


def _status(result: dict | None) -> str:
    from rag_answer import NOT_FOUND
    if result is None:
        return "error"
    return "not_found" if result.get("answer") == NOT_FOUND or not result.get("sources") else "answered"


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class ChatHistoryStore:
    def __init__(self, path: Path | None = None):
        self.path = path or ROOT / "data/chat-history.db"
        self._db = sqlite_init.Initialiser(self.path, self._prepare)

    def _prepare(self, connection: sqlite3.Connection) -> None:
        connection.executescript(SCHEMA_V1)
        version = max(1, connection.execute("PRAGMA user_version").fetchone()[0])
        for target in range(version + 1, SCHEMA_VERSION + 1):
            for statement in MIGRATIONS[target]:
                connection.execute(statement)
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _connect(self) -> sqlite3.Connection:
        # 처음 한 번만, 한 스레드만 준비한다(동시에 준비하면 스키마 이전이 두 번 돌거나 WAL 전환이 잠금에 걸린다).
        return self._db.connect()

    def record(self, request: dict, result: dict | None, runtime: dict, error: str = "") -> str:
        """질문 한 건을 남기고 id 를 돌려준다. result 가 None 이면 실패한 질문이다. 기록을 껐으면 빈 문자열."""
        if not enabled():
            return ""
        result = result or {}
        status = _status(result or None)
        timing = result.get("timing") or {}
        seconds = round(sum(timing.get(k) or 0 for k in ("search", "generate")), 2) if timing else None
        sources = [{k: s[k] for k in SOURCE_FIELDS if k in s} for s in result.get("sources", [])]
        detail = {"k": request.get("k"), "sources": sources, "error": error, "runtime": _runtime_view(runtime),
                  **{k: result[k] for k in RESULT_FIELDS if k in result}}
        turn_id = uuid.uuid4().hex
        row = (turn_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), request.get("session_id") or "",
               request["question"], request.get("year"), request.get("style") or "", status, result.get("answer") or "",
               result.get("model") or "", seconds, len(sources), len(result.get("cited") or []),
               len(result.get("unverified") or []), len(result.get("weak_citations") or []), int(bool(result.get("truncated"))),
               json.dumps(detail, ensure_ascii=False), request.get("username") or "", request.get("user_id") or "")
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO turns (id, created_at, session_id, question, year, style, status, answer, model, seconds, "
                       f"n_sources, n_cited, n_unverified, n_weak, truncated, record, username, user_id) VALUES ({', '.join('?' * len(row))})", row)
        return turn_id

    def feedback(self, turn_id: str, rating: int | None, note: str = "", corrected_answer: str = "") -> bool:
        """관리자의 검수를 남긴다. rating 이 None 이면 검수를 지운다(사유와 고친 답도 함께). 질문자 평가는 그대로 둔다."""
        if rating is None:
            values = (None, "", "", "")
        else:
            values = (rating, note.strip(), corrected_answer.strip(), datetime.now(timezone.utc).isoformat(timespec="seconds"))
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE turns SET rating = ?, feedback_note = ?, corrected_answer = ?, feedback_at = ? WHERE id = ?",
                              (*values, turn_id)).rowcount > 0

    def rate(self, turn_id: str, rating: int | None, note: str = "") -> bool:
        """질문한 사람의 평가(좋은 답/아쉬운 답과 사유). 관리자의 검수 칸은 건드리지 않는다."""
        stamp = "" if rating is None else datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE turns SET user_rating = ?, user_note = ?, user_feedback_at = ? WHERE id = ?",
                              (rating, "" if rating is None else note.strip(), stamp, turn_id)).rowcount > 0

    @staticmethod
    def _full(row: sqlite3.Row) -> dict:
        turn = {k: row[k] for k in (*SUMMARY_COLUMNS, "answer", *FEEDBACK_COLUMNS)}
        return {**turn, "truncated": bool(turn["truncated"]), **json.loads(row["record"])}

    def get(self, turn_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM turns WHERE id = ?", (turn_id,)).fetchone()
        return self._full(row) if row else None

    def list(self, limit: int = 50, offset: int = 0, query: str = "", status: str = "", rating: str = "", user_id: str = "") -> dict:
        """최신순 목록(요약). query 는 질문과 답변 글에서 찾는다. rating: up / down / unrated(관리자 검수가 우선)."""
        where, values = [], []
        if user_id:   # 한 계정의 질문만(내 기록)
            where.append("user_id = ?")
            values.append(user_id)
        if query.strip():
            where.append("(question LIKE ? ESCAPE '\\' OR answer LIKE ? ESCAPE '\\')")
            values += [_like(query.strip())] * 2
        if status:
            where.append("status = ?")
            values.append(status)
        if rating == "unrated":
            where.append(f"{EFFECTIVE_RATING} IS NULL")
        elif rating:
            where.append(f"{EFFECTIVE_RATING} = ?")
            values.append(RATINGS[rating])
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        with closing(self._connect()) as db:
            total = db.execute(f"SELECT COUNT(*) FROM turns{clause}", values).fetchone()[0]
            rows = db.execute(f"SELECT {', '.join(SUMMARY_COLUMNS)}, corrected_answer != '' AS corrected FROM turns{clause} "
                              "ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?", [*values, limit, offset]).fetchall()
        return {"total": total, "items": [{**dict(r), "truncated": bool(r["truncated"]), "corrected": bool(r["corrected"])}
                                          for r in rows]}

    def delete(self, turn_id: str) -> bool:
        with closing(self._connect()) as db, db:
            return db.execute("DELETE FROM turns WHERE id = ?", (turn_id,)).rowcount > 0

    def stats(self) -> dict:
        with closing(self._connect()) as db:
            total, sessions, unverified, weak, truncated, seconds, up, down, corrected, user_up, user_down = db.execute(
                "SELECT COUNT(*), COUNT(DISTINCT NULLIF(session_id, '')), COALESCE(SUM(n_unverified > 0), 0), "
                "COALESCE(SUM(n_weak > 0), 0), COALESCE(SUM(truncated), 0), AVG(seconds), "
                f"COALESCE(SUM({EFFECTIVE_RATING} = 1), 0), "
                f"COALESCE(SUM({EFFECTIVE_RATING} = -1), 0), COALESCE(SUM(corrected_answer != ''), 0), "
                "COALESCE(SUM(user_rating = 1), 0), COALESCE(SUM(user_rating = -1), 0) FROM turns").fetchone()
            by_status = dict(db.execute("SELECT status, COUNT(*) FROM turns GROUP BY status").fetchall())
            by_model = dict(db.execute("SELECT model, COUNT(*) FROM turns WHERE model != '' GROUP BY model ORDER BY 2 DESC").fetchall())
            by_day = db.execute("SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS count FROM turns GROUP BY day "
                                "ORDER BY day DESC LIMIT 30").fetchall()
        return {"total": total, "sessions": sessions, "by_status": {s: by_status[s] for s in STATUSES if s in by_status},
                "by_model": by_model, "with_unverified_numbers": unverified, "with_weak_citations": weak, "truncated": truncated,
                "average_seconds": round(seconds, 2) if seconds is not None else None,
                "rated_up": up, "rated_down": down, "corrected": corrected, "user_rated_up": user_up, "user_rated_down": user_down,
                "by_day": [dict(r) for r in by_day], "recording": enabled()}

    def export(self, kind: str = "records", approved_only: bool = False) -> Iterator[str]:
        """JSONL 한 줄씩, 시간순. records: 기록 전체(분석용). training: 학습용 messages.
        training 은 고친 답이 있으면 그것을 정답으로 쓰고, 아쉬운 답인데 고친 답이 없는 기록은 뺀다.
        approved_only: 사람이 확인한 것(좋은 답이거나 고친 답이 있는 것)만."""
        if kind not in EXPORT_FORMATS:
            raise ValueError(f"내보내기 형식은 {', '.join(EXPORT_FORMATS)} 중 하나입니다.")
        return self._export(kind, approved_only)

    def _export(self, kind: str, approved_only: bool) -> Iterator[str]:
        with closing(self._connect()) as db:
            for row in db.execute("SELECT * FROM turns ORDER BY created_at, rowid"):
                turn = self._full(row)
                if kind == "training":
                    if not usable_for_training(turn, approved_only):
                        continue
                    turn = training_example(turn)
                yield json.dumps(turn, ensure_ascii=False) + "\n"


def usable_for_training(turn: dict, approved_only: bool = False) -> bool:
    if turn["corrected_answer"]:
        return bool(turn["sources"])
    rating = effective_rating(turn)
    if turn["status"] != "answered" or rating == -1:
        return False
    return rating == 1 or not approved_only


def effective_rating(turn: dict) -> int | None:
    return turn["rating"] if turn["rating"] is not None else turn.get("user_rating")


def training_example(turn: dict) -> dict[str, Any]:
    """기록 한 건을 모델이 실제로 받은 입력(지시문, 근거+질문)과 출력(답변)의 messages 로 만든다.
    지시문은 지금의 것을 쓰므로, 기록 이후 지시문을 고쳤다면 그때의 입력과 다를 수 있다."""
    from rag_answer import fit_context, system_prompt
    sources = turn["sources"]
    limit = turn["runtime"].get("context_chars") or max((len(s["text"]) for s in sources), default=0)
    texts = fit_context([s["text"] for s in sources], limit)
    context = "\n\n".join(f"{s['label']}\n{text}" for s, text in zip(sources, texts))
    return {"id": turn["id"], "created_at": turn["created_at"], "model": turn["model"],
            "rating": effective_rating(turn), "corrected": bool(turn["corrected_answer"]),
            "messages": [{"role": "system", "content": system_prompt(turn["style"])},
                         {"role": "user", "content": f"[근거]\n{context}\n\n[질문]\n{turn['question']}"},
                         {"role": "assistant", "content": turn["corrected_answer"] or turn["answer"]}]}


store = ChatHistoryStore()

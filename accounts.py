"""계정과 로그인 세션. 관리자는 모든 기능을, 일반 유저는 질의응답만 쓴다(권한 판정은 security.py).

- 비밀번호는 scrypt 해시(계정마다 다른 소금)로만 저장한다.
- 세션 토큰은 쿠키에만 있고, 서버에는 그 SHA-256 만 둔다. 정지·비밀번호 변경·로그아웃하면 세션이 끝난다.
- 마지막 남은 활성 관리자는 지우거나 강등·정지할 수 없다.
- 로그인·로그인 실패·계정 변경은 감사 기록(audit 표)에 남는다. 비밀번호는 남기지 않는다. AUDIT_DAYS(기본 365일)가 지나면 지운다.

첫 관리자는 명령줄에서 만든다(비밀번호는 화면에 찍히지 않게 입력받는다):
    python accounts.py add <이름> --admin
    python accounts.py list | passwd <이름> | disable <이름> | enable <이름>
계정이 하나라도 생기면 그때부터 웹은 로그인을 요구한다.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import sqlite_init

ROOT = Path(__file__).resolve().parent
ROLES = ("admin", "user")
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
PASSWORD_MIN, PASSWORD_MAX = 10, 128
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
LOGIN_FAILURE_LIMIT = 5        # 한 주소에서 한 이름으로 이 횟수만큼 틀리면
LOGIN_FAILURE_WINDOW = 600     # 이 시간(초) 동안 그 주소에서는 그 이름으로 로그인할 수 없다
LOGIN_CLIENT_LIMIT = 30        # 한 주소에서 이름을 바꿔 가며 틀릴 수 있는 횟수(같은 시간 동안)
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_login_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
"""
# 감사 기록의 action: login, login_failed, logout, password_changed, user_created, user_changed, user_deleted
PUBLIC_COLUMNS = "id, username, role, active, created_at, last_login_at"


def session_hours() -> int:
    return max(1, int(os.getenv("SESSION_HOURS", "12")))


def audit_days() -> int:
    return max(1, int(os.getenv("AUDIT_DAYS", "365")))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def password_matches(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, expected = stored.split("$")
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), expected)


# 없는 이름으로 로그인해도 해시 한 번을 계산해, 응답 시간으로 계정이 있는지 알 수 없게 한다.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def normalize_username(username: str) -> str:
    return username.strip().lower()


def check_username(username: str) -> str:
    name = normalize_username(username)
    if not USERNAME_RE.match(name):
        raise ValueError("이름은 영문 소문자·숫자로 시작하는 3~32자여야 합니다(영문 소문자, 숫자, . _ - 사용 가능).")
    return name


def check_password(password: str) -> str:
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        raise ValueError(f"비밀번호는 {PASSWORD_MIN}자 이상 {PASSWORD_MAX}자 이하여야 합니다.")
    return password


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AccountStore:
    def __init__(self, path: Path | None = None):
        self.path = path or ROOT / "data/users.db"
        self._db = sqlite_init.Initialiser(self.path, self._prepare)
        # '있다'만 기억한다. '없다'를 기억하면 서버가 도는 동안 명령줄로 만든 첫 계정을 모른 채 계속 열려 있게 된다.
        self._has_users = False

    def _prepare(self, connection: sqlite3.Connection) -> None:
        connection.executescript(SCHEMA)
        os.chmod(self.path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        return self._db.connect()

    @staticmethod
    def _user(row: sqlite3.Row | None) -> dict | None:
        return {**dict(row), "active": bool(row["active"])} if row else None

    # ---- 계정 -----------------------------------------------------------

    def has_users(self) -> bool:
        if not self._has_users:
            with closing(self._connect()) as db:
                self._has_users = db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None
        return self._has_users

    def users(self) -> list[dict]:
        with closing(self._connect()) as db:
            return [self._user(r) for r in db.execute(f"SELECT {PUBLIC_COLUMNS} FROM users ORDER BY username")]

    def get(self, user_id: str) -> dict | None:
        with closing(self._connect()) as db:
            return self._user(db.execute(f"SELECT {PUBLIC_COLUMNS} FROM users WHERE id = ?", (user_id,)).fetchone())

    def by_name(self, username: str) -> dict | None:
        with closing(self._connect()) as db:
            return self._user(db.execute(f"SELECT {PUBLIC_COLUMNS} FROM users WHERE username = ?",
                                         (normalize_username(username),)).fetchone())

    def create(self, username: str, password: str, role: str = "user") -> dict:
        name, password = check_username(username), check_password(password)
        if role not in ROLES:
            raise ValueError("역할은 admin 또는 user 입니다.")
        user_id = uuid.uuid4().hex
        try:
            with closing(self._connect()) as db, db:
                db.execute("INSERT INTO users (id, username, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
                           (user_id, name, hash_password(password), role, _stamp(_now())))
        except sqlite3.IntegrityError as exc:
            raise ValueError("이미 있는 이름입니다.") from exc
        self._has_users = True
        return self.get(user_id)

    def _other_active_admins(self, db: sqlite3.Connection, user_id: str) -> int:
        return db.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1 AND id != ?", (user_id,)).fetchone()[0]

    def update(self, user_id: str, role: str | None = None, active: bool | None = None) -> dict | None:
        """역할·사용 여부를 바꾼다. 정지하면 그 계정의 세션을 모두 끝낸다."""
        if role is not None and role not in ROLES:
            raise ValueError("역할은 admin 또는 user 입니다.")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")   # 마지막 관리자 확인과 변경 사이에 다른 변경이 끼어들지 못하게 한다
            row = db.execute("SELECT role, active FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                return None
            new_role = role or row["role"]
            new_active = bool(row["active"]) if active is None else active
            was_admin = row["role"] == "admin" and row["active"]
            if was_admin and not (new_role == "admin" and new_active) and not self._other_active_admins(db, user_id):
                raise ValueError("마지막 관리자는 강등하거나 정지할 수 없습니다.")
            db.execute("UPDATE users SET role = ?, active = ? WHERE id = ?", (new_role, int(new_active), user_id))
            if not new_active:
                db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return self.get(user_id)

    def set_password(self, user_id: str, password: str, keep_session: str = "") -> bool:
        """비밀번호를 바꾸고 그 계정의 다른 세션을 끝낸다(keep_session 은 남긴다)."""
        check_password(password)
        with closing(self._connect()) as db, db:
            changed = db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), user_id)).rowcount > 0
            db.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, _token_hash(keep_session)))
        return changed

    def delete(self, user_id: str) -> bool:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT role, active FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                return False
            if row["role"] == "admin" and row["active"] and not self._other_active_admins(db, user_id):
                raise ValueError("마지막 관리자는 지울 수 없습니다.")
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        self._has_users = False
        return True

    def verify(self, username: str, password: str) -> dict | None:
        """이름과 비밀번호가 맞는 사용 중인 계정. 아니면 None(무엇이 틀렸는지는 구분하지 않는다)."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT id, password_hash, active FROM users WHERE username = ?",
                             (normalize_username(username),)).fetchone()
        matches = password_matches(password, row["password_hash"] if row else _DUMMY_HASH)
        return self.get(row["id"]) if row and matches and row["active"] else None

    # ---- 감사 기록 -------------------------------------------------------

    def audit(self, action: str, actor: str = "", target: str = "", address: str = "", detail: str = "") -> None:
        """한 건을 남기고 보존 기간이 지난 기록을 지운다. actor 는 한 사람(계정 이름, cli, api-token), target 은 대상 계정 이름."""
        now = _now()
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO audit (at, action, actor, target, address, detail) VALUES (?, ?, ?, ?, ?, ?)",
                       (_stamp(now), action, actor[:64], target[:64], address[:64], detail[:200]))
            db.execute("DELETE FROM audit WHERE at < ?", (_stamp(now - timedelta(days=audit_days())),))

    def audit_log(self, limit: int = 200) -> list[dict]:
        """최신순."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT at, action, actor, target, address, detail FROM audit ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]

    # ---- 세션 -----------------------------------------------------------

    def open_session(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        now = _now()
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM sessions WHERE expires_at < ?", (_stamp(now),))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                       (_token_hash(token), user_id, _stamp(now), _stamp(now + timedelta(hours=session_hours()))))
            db.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (_stamp(now), user_id))
        return token

    def session_user(self, token: str) -> dict | None:
        if not token:
            return None
        with closing(self._connect()) as db:
            row = db.execute(f"SELECT {', '.join('u.' + c.strip() for c in PUBLIC_COLUMNS.split(','))} FROM sessions s "
                             "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > ? AND u.active = 1",
                             (_token_hash(token), _stamp(_now()))).fetchone()
        return self._user(row)

    def close_session(self, token: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


class LoginThrottle:
    """연달아 틀리면 잠시 로그인을 막는다(비밀번호 대입 방지). 서버 메모리에만 둔다.
    시도는 비밀번호를 확인하기 전에 센다. 확인한 뒤에 세면 동시에 보낸 요청이 모두 한도를 통과한다."""

    def __init__(self, limit: int = LOGIN_FAILURE_LIMIT, window: float = LOGIN_FAILURE_WINDOW,
                 clock: Callable[[], float] = time.monotonic, capacity: int = 10000):
        self.limit, self.window, self.clock, self.capacity = limit, window, clock, capacity
        self.failures: dict[str, list[float]] = {}

    def _recent(self, key: str) -> list[float]:
        recent = [t for t in self.failures.get(key, []) if self.clock() - t < self.window]
        if recent:
            self.failures[key] = recent
        else:
            self.failures.pop(key, None)
        return recent

    def allowed(self, key: str, limit: int | None = None) -> bool:
        return len(self._recent(key)) < (limit or self.limit)

    def fail(self, key: str) -> None:
        recent = self._recent(key)
        self.failures.pop(key, None)
        self.failures[key] = [*recent, self.clock()]   # 방금 쓴 키를 맨 뒤로
        while len(self.failures) > self.capacity:      # 넘치면 가장 오래 안 쓴 것부터 버린다(한꺼번에 비우면 남의 기록까지 지워진다)
            self.failures.pop(next(iter(self.failures)))

    def attempt(self, key: str, limit: int | None = None) -> bool:
        """한도 안이면 시도 한 번으로 세고 True. 맞았으면 succeed 로 지운다."""
        if not self.allowed(key, limit):
            return False
        self.fail(key)
        return True

    def succeed(self, key: str) -> None:
        self.failures.pop(key, None)

    def undo(self, key: str) -> None:
        """방금 센 시도 한 번을 무른다(맞았을 때, 남은 실패 기록은 그대로 둔다)."""
        recent = self._recent(key)[:-1]
        if recent:
            self.failures[key] = recent
        else:
            self.failures.pop(key, None)


store = AccountStore()
throttle = LoginThrottle()


def _ask_password() -> str:
    password = getpass.getpass("비밀번호: ")
    if password != getpass.getpass("비밀번호 확인: "):
        raise ValueError("두 번 입력한 비밀번호가 다릅니다.")
    return password


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="계정 만들기")
    add.add_argument("username")
    add.add_argument("--admin", action="store_true", help="관리자로 만든다")
    commands.add_parser("list", help="계정 목록")
    for name, text in (("passwd", "비밀번호 바꾸기"), ("disable", "계정 정지"), ("enable", "계정 다시 사용")):
        commands.add_parser(name, help=text).add_argument("username")
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            for u in store.users():
                print(f"{u['username']}\t{'관리자' if u['role'] == 'admin' else '일반'}\t{'사용 중' if u['active'] else '정지'}"
                      f"\t마지막 로그인 {u['last_login_at'] or '없음'}")
            return
        if args.command == "add":
            check_username(args.username)
            if not args.admin and not store.has_users():
                raise ValueError("첫 계정은 관리자여야 합니다(--admin). 관리자가 없으면 웹에서 회원을 관리할 수 없습니다.")
            user = store.create(args.username, _ask_password(), "admin" if args.admin else "user")
            store.audit("user_created", actor="cli", target=user["username"])
            print(f"계정을 만들었습니다: {user['username']} ({'관리자' if user['role'] == 'admin' else '일반'})")
            return
        user = store.by_name(args.username)
        if user is None:
            raise ValueError("그런 계정이 없습니다.")
        if args.command == "passwd":
            store.set_password(user["id"], _ask_password())
            store.audit("user_changed", actor="cli", target=user["username"], detail="비밀번호 재설정")
            print("비밀번호를 바꿨습니다. 그 계정의 로그인은 모두 끝났습니다.")
        else:
            store.update(user["id"], active=args.command == "enable")
            store.audit("user_changed", actor="cli", target=user["username"], detail="다시 사용" if args.command == "enable" else "정지")
            print("계정을 다시 사용합니다." if args.command == "enable" else "계정을 정지했습니다.")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()

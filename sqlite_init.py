"""SQLite 저장소의 첫 연결 준비. 여러 요청이 동시에 처음 열어도 한 번만, 다른 연결의 잠금이 풀릴 때까지 기다려 준비한다.

WAL 전환(PRAGMA journal_mode=WAL)은 다른 연결이 잠금을 쥐고 있으면 바쁨 대기(timeout) 없이 바로
'database is locked' 로 실패한다. 첫 화면은 API 를 여러 개 동시에 부르므로 그대로 두면 서버를 켠 직후 요청이 실패한다.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

RETRY_SECONDS = 0.05


def enable_wal(connection: sqlite3.Connection, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(RETRY_SECONDS)


class Initialiser:
    """저장소 하나의 준비 상태. connect() 는 준비를 마친 연결을 돌려준다(준비는 처음 한 번, 한 스레드만)."""

    def __init__(self, path: Path, prepare: Callable[[sqlite3.Connection], None], timeout: float = 10.0):
        self.path, self.prepare, self.timeout = path, prepare, timeout
        self.ready = False
        self._lock = threading.Lock()

    def connect(self) -> sqlite3.Connection:
        if not self.ready:
            with self._lock:
                if not self.ready:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with sqlite3.connect(self.path, timeout=self.timeout) as first:
                        enable_wal(first, timeout=self.timeout)
                        self.prepare(first)
                    first.close()
                    self.ready = True
        connection = sqlite3.connect(self.path, timeout=self.timeout)
        connection.row_factory = sqlite3.Row
        return connection

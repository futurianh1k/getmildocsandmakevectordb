"""백업: 상태(계정·대화 기록·설정)는 매일, 원본 문서·데이터셋·벡터DB는 매주. 이 서버 안에서만 한다."""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import backup  # noqa: E402


@pytest.fixture
def site(tmp_path):
    """서비스 폴더 흉내: 계정·대화 기록 DB(WAL), 설정, 작업 기록, 원본 문서, 벡터DB."""
    root = tmp_path / "app"
    (root / "data/crawl-jobs").mkdir(parents=True)
    (root / "config").mkdir()
    for name in ("users.db", "chat-history.db"):
        db = sqlite3.connect(root / "data" / name)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t (x)")
        db.execute("INSERT INTO t VALUES ('kept')")
        db.commit()
        db.close()
    (root / "data/rag-settings.json").write_text('{"report_k": 8}')
    (root / "data/crawl-jobs/a.json").write_text("{}")
    (root / "config/agencies.json").write_text("[]")
    (root / ".env").write_text("LLM_API_KEY=secret\n")
    (root / "data/runs/job1").mkdir(parents=True)
    (root / "data/runs/job1/doc.pdf").write_bytes(b"%PDF original")
    (root / "vectordb/v1").mkdir(parents=True)
    (root / "vectordb/v1/points.bin").write_bytes(b"vectors")
    (root / "dataset/model-cache").mkdir(parents=True)
    (root / "dataset/model-cache/huge.bin").write_bytes(b"re-downloadable")
    (root / "dataset/chunks.jsonl").write_text("{}\n")
    return root, tmp_path / "backups"


def test_state_backup_copies_databases_settings_and_secrets_privately(site):
    root, dest = site
    snap = backup.backup_state(root, dest)
    assert snap.parent == dest / "state" and not snap.name.endswith(".partial")
    for name in ("users.db", "chat-history.db"):
        db = sqlite3.connect(snap / "data" / name)
        assert db.execute("SELECT x FROM t").fetchall() == [("kept",)]
    assert (snap / "data/rag-settings.json").read_text() == '{"report_k": 8}'
    assert (snap / "data/crawl-jobs/a.json").exists() and (snap / "config/agencies.json").exists() and (snap / ".env").exists()
    assert (snap.stat().st_mode & 0o077) == 0                      # 비밀번호 해시·API 키가 들어 있다
    manifest = json.loads((snap / "manifest.json").read_text())
    assert manifest["kind"] == "state" and "data/users.db" in manifest["files"]
    assert backup.verify(snap) == []


def test_verify_finds_a_damaged_copy(site):
    root, dest = site
    snap = backup.backup_state(root, dest)
    (snap / "data/rag-settings.json").write_text("changed")
    assert any("rag-settings.json" in problem for problem in backup.verify(snap))


def test_old_snapshots_are_pruned_and_unfinished_ones_never_count(site):
    root, dest = site
    (dest / "state" / "20200101-000000.partial").mkdir(parents=True)
    snaps = [backup.backup_state(root, dest, stamp=f"2026101{i}-030000") for i in range(5)]
    backup.prune(dest / "state", keep=3)
    assert sorted(p.name for p in (dest / "state").iterdir()) == [s.name for s in snaps[2:]]
    assert [s.name for s in backup.snapshots(dest / "state")] == [s.name for s in snaps[2:]]


def test_archive_keeps_only_changed_files_and_skips_downloadable_caches(site):
    if not shutil.which("rsync"):
        pytest.skip("rsync 가 없다")
    root, dest = site
    first = backup.backup_archive(root, dest, stamp="20261011-033000")
    (root / "data/runs/job1/new.pdf").write_bytes(b"%PDF new")
    second = backup.backup_archive(root, dest, stamp="20261018-033000")
    assert (second / "data/runs/job1/new.pdf").exists() and not (first / "data/runs/job1/new.pdf").exists()
    same = "data/runs/job1/doc.pdf"
    assert (first / same).stat().st_ino == (second / same).stat().st_ino      # 바뀌지 않은 파일은 하드링크(공간을 더 쓰지 않는다)
    assert (second / "vectordb/v1/points.bin").exists() and (second / "dataset/chunks.jsonl").exists()
    assert not (second / "dataset/model-cache").exists()
    assert backup.verify(second) == []


def test_restore_goes_to_a_separate_folder_by_default(site):
    root, dest = site
    snap = backup.backup_state(root, dest)
    out = backup.restore(snap, root)
    assert out != root and sqlite3.connect(out / "data/users.db").execute("SELECT x FROM t").fetchall() == [("kept",)]
    assert (root / "data/users.db").exists()


def test_restoring_in_place_needs_the_web_server_stopped_and_backs_up_first(site, monkeypatch):
    root, dest = site
    snap = backup.backup_state(root, dest, stamp="20261013-030000")
    (root / "data/rag-settings.json").write_text('{"report_k": 3}')     # 백업 뒤에 바뀐 값
    monkeypatch.setattr(backup, "web_running", lambda: True)
    with pytest.raises(SystemExit, match="웹 서버"):
        backup.restore(snap, root, in_place=True, dest=dest)
    monkeypatch.setattr(backup, "web_running", lambda: False)
    assert backup.restore(snap, root, in_place=True, dest=dest) == root
    assert (root / "data/rag-settings.json").read_text() == '{"report_k": 8}'
    before = [s for s in backup.snapshots(dest / "state") if s.name != snap.name]
    assert len(before) == 1 and (before[0] / "data/rag-settings.json").read_text() == '{"report_k": 3}'   # 되돌리기 전 상태도 남는다


def test_each_run_leaves_a_status_record_for_monitoring(site):
    root, dest = site
    backup.main(["state", "--root", str(root), "--dest", str(dest)])
    status = json.loads((root / "data/backup-status.json").read_text())
    assert status["state"]["ok"] is True and status["state"]["path"].startswith(str(dest))

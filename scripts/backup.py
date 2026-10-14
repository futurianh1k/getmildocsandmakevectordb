"""백업과 복원. 이 서버 안에서만 한다(외부 저장소를 쓰지 않는다).

  python scripts/backup.py state             # 계정·대화 기록·평가셋 DB, 설정, 작업 기록, .env (매일, 14개 보관)
  python scripts/backup.py archive           # 원본 수집 문서, 데이터셋, 벡터DB (매주, 바뀐 파일만, 8개 보관)
  python scripts/backup.py list              # 백업 목록
  python scripts/backup.py verify [폴더]      # 파일 해시·DB 무결성 확인(폴더를 안 주면 가장 최근 것)
  python scripts/backup.py restore <폴더> [--in-place]
      기본은 백업을 별도 폴더로 꺼낸다. --in-place 는 웹 서버를 멈춘 뒤에만 되고, 되돌리기 전 상태를 먼저 백업한다.

저장 위치는 BACKUP_DIR(기본 ~/backups/mnd-rag)이다. 원본 문서와 같은 디스크면 실수로 지운 것은 되살리지만
디스크 고장은 막지 못한다. 다른 디스크에 마운트한 경로를 BACKUP_DIR 로 쓰는 것이 좋다.
끝까지 성공한 백업만 정식 이름을 얻는다(진행 중에는 .partial). 결과는 data/backup-status.json 에 남는다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DEST = Path(os.getenv("BACKUP_DIR") or Path.home() / "backups/mnd-rag")
KEEP = {"state": 14, "archive": 8}
STATE_DATABASES = ("data/users.db", "data/chat-history.db")
STATE_PATHS = ("data/rag-settings.json", "data/model-settings.json", "data/vectordb-registry.json",
               "data/crawl-jobs", "data/model-jobs", "data/manifest", "config", ".env")
# 원본 수집 문서는 다시 받을 수 없다(국방부 robots.txt 가 새 수집을 막는다). 모델 캐시는 다시 내려받을 수 있어 뺀다.
ARCHIVE_PATHS = ("data/runs*", "data/dataset-versions", "dataset", "vectordb")
ARCHIVE_EXCLUDE = ("dataset/model-cache", "dataset/ocr-models")
WEB_HEALTH = "http://127.0.0.1:{port}/health"


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _copy_database(source: Path, target: Path) -> None:
    """서버가 쓰는 중에도 일관된 사본을 만든다(SQLite 온라인 백업). 사본이 온전한지 확인한다."""
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")    # 사본은 -wal/-shm 없는 한 파일로 둔다
        result = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        src.close()
        dst.close()
    if result != "ok":
        raise RuntimeError(f"{source.name} 사본의 무결성 검사 실패: {result}")


def _files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file() and p.name != "manifest.json")


def _finish(work: Path, kind: str, root: Path, extra: dict) -> Path:
    """manifest 를 쓰고 .partial 을 떼어 정식 백업으로 만든다."""
    manifest = {"kind": kind, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "root": str(root), **extra}
    (work / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    final = work.with_name(work.name.removesuffix(".partial"))
    work.rename(final)
    return final


def _start(dest: Path, kind: str, stamp: str | None) -> Path:
    folder = dest / kind
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    os.chmod(folder, 0o700)
    work = folder / f"{stamp or _stamp()}.partial"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(mode=0o700)
    return work


def backup_state(root: Path = ROOT, dest: Path = DEFAULT_DEST, stamp: str | None = None) -> Path:
    work = _start(dest, "state", stamp)
    for rel in STATE_DATABASES:
        if (root / rel).exists():
            _copy_database(root / rel, work / rel)
    for rel in STATE_PATHS:
        source = root / rel
        if source.is_dir():
            shutil.copytree(source, work / rel)
        elif source.is_file():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, work / rel)
    files = {str(p.relative_to(work)): _sha256(p) for p in _files(work)}
    return _finish(work, "state", root, {"files": files})


def backup_archive(root: Path = ROOT, dest: Path = DEFAULT_DEST, stamp: str | None = None) -> Path:
    """rsync 로 복사하되, 직전 백업과 같은 파일은 하드링크로 둔다(바뀐 파일만 새로 자리를 쓴다)."""
    if not shutil.which("rsync"):
        raise RuntimeError("rsync 가 없다.")
    previous = snapshots(dest / "archive")
    work = _start(dest, "archive", stamp)
    sources = sorted({f"./{p.relative_to(root)}" for pattern in ARCHIVE_PATHS for p in root.glob(pattern) if p.exists()})
    command = ["rsync", "-a", "--relative", *[f"--exclude=/{e}" for e in ARCHIVE_EXCLUDE]]
    if previous:
        command.append(f"--link-dest={previous[-1]}")
    subprocess.run([*command, *sources, f"{work}/"], cwd=root, check=True)
    files = _files(work)
    return _finish(work, "archive", root, {"file_count": len(files), "bytes": sum(p.stat().st_size for p in files),
                                           "sources": [s[2:] for s in sources]})


def snapshots(folder: Path) -> list[Path]:
    """끝까지 성공한 백업만, 오래된 것부터."""
    if not folder.exists():
        return []
    return sorted(p for p in folder.iterdir() if p.is_dir() and not p.name.endswith(".partial") and (p / "manifest.json").exists())


def prune(folder: Path, keep: int) -> list[Path]:
    """최근 keep 개만 남긴다. 실패해 남은 .partial 도 지운다."""
    complete = snapshots(folder)
    doomed = complete[:-keep] if keep else complete
    doomed += [p for p in folder.iterdir() if p.name.endswith(".partial")] if folder.exists() else []
    for path in doomed:
        shutil.rmtree(path)
    return doomed


def verify(snapshot: Path) -> list[str]:
    """문제 목록. 비어 있으면 온전하다."""
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    problems = []
    if manifest["kind"] == "state":
        for rel, digest in manifest["files"].items():
            path = snapshot / rel
            if not path.exists():
                problems.append(f"없음: {rel}")
            elif _sha256(path) != digest:
                problems.append(f"내용이 바뀜: {rel}")
        for rel in STATE_DATABASES:
            if (snapshot / rel).exists():
                # immutable: 검사하면서 백업 폴더에 부속 파일을 만들지 않는다
                db = sqlite3.connect(f"file:{snapshot / rel}?mode=ro&immutable=1", uri=True)
                result = db.execute("PRAGMA integrity_check").fetchone()[0]
                db.close()
                if result != "ok":
                    problems.append(f"DB 무결성 실패: {rel} ({result})")
    elif len(_files(snapshot)) != manifest["file_count"]:
        problems.append(f"파일 수가 다름: {len(_files(snapshot))} / {manifest['file_count']}")
    return problems


def web_running(port: int = int(os.getenv("PORT", "8000"))) -> bool:
    try:
        return urllib.request.urlopen(WEB_HEALTH.format(port=port), timeout=3).status == 200
    except OSError:
        return False


def restore(snapshot: Path, root: Path = ROOT, in_place: bool = False, dest: Path = DEFAULT_DEST) -> Path:
    """상태 백업을 되돌린다. 기본은 snapshot 옆의 restore-<이름> 폴더로 꺼낸다(지금 데이터는 그대로)."""
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    if manifest["kind"] != "state":
        raise SystemExit("원본 문서·데이터셋·벡터DB 백업은 rsync 로 필요한 폴더만 되돌린다(docs/operations.md).")
    problems = verify(snapshot)
    if problems:
        raise SystemExit("백업이 온전하지 않아 되돌리지 않는다: " + "; ".join(problems))
    if not in_place:
        target = snapshot.parent.parent / f"restore-{snapshot.name}"
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(snapshot, target, ignore=shutil.ignore_patterns("manifest.json"))
        return target
    if web_running():
        raise SystemExit("웹 서버가 돌고 있다. ./scripts/server.sh stop web 으로 멈춘 뒤 다시 실행한다.")
    backup_state(root, dest)        # 되돌리기 전 상태도 남긴다(잘못 되돌렸을 때를 위해)
    for rel in manifest["files"]:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(snapshot / rel, target)
        for suffix in ("-wal", "-shm"):          # 예전 DB 의 WAL 이 남아 있으면 되돌린 DB 에 섞인다
            Path(f"{target}{suffix}").unlink(missing_ok=True)
    return root


def _record(root: Path, kind: str, result: dict) -> None:
    path = root / "data/backup-status.json"
    try:
        status = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError:
        status = {}
    status[kind] = {**result, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")


def _run(kind: str, root: Path, dest: Path) -> int:
    try:
        snap = (backup_state if kind == "state" else backup_archive)(root, dest)
        problems = verify(snap)
        removed = prune(dest / kind, KEEP[kind])
    except Exception as exc:   # 실패도 기록해야 감시에서 알 수 있다
        _record(root, kind, {"ok": False, "error": str(exc)})
        print(f"{kind} 백업 실패: {exc}", file=sys.stderr)
        return 1
    _record(root, kind, {"ok": not problems, "path": str(snap), "problems": problems, "pruned": len(removed)})
    print(f"{kind} 백업: {snap}" + (f" (문제: {'; '.join(problems)})" if problems else " (확인 완료)"))
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["state", "archive", "list", "verify", "restore"])
    ap.add_argument("snapshot", nargs="?")
    ap.add_argument("--in-place", action="store_true")
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    a = ap.parse_args(argv)
    if a.command in ("state", "archive"):
        return _run(a.command, a.root, a.dest)
    if a.command == "list":
        for kind in KEEP:
            for snap in snapshots(a.dest / kind):
                print(f"{kind:8} {snap}")
        return 0
    snap = Path(a.snapshot) if a.snapshot else next(iter(reversed(snapshots(a.dest / "state"))), None)
    if snap is None:
        raise SystemExit("백업이 없다.")
    if a.command == "verify":
        problems = verify(snap)
        print("\n".join(problems) or f"온전함: {snap}")
        return 1 if problems else 0
    print(f"되돌림: {restore(snap, a.root, a.in_place, a.dest)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""전역 문서 매니페스트. data/runs*/ 아래 모든 수집 작업의 첨부파일을 SHA-256 기준으로 합쳐
중복 사본과 개정판 관계를 기록한다. 원본과 작업 기록은 건드리지 않고, 언제든 다시 만들 수 있다.

사용: python manifest.py build [--data data]
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import threading
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

from agency_registry import Agency, agency_for_url, load_registry
from storage import GENERIC_LABELS, jsonl_rows, resolve_job_path

OUT_DIR = "manifest"
CSV_FIELDS = ("file_id", "sha256", "document_title", "file_title", "issuing_agency", "publishing_agency", "category",
              "publication_date", "source_page_url", "download_url", "original_name", "file_format", "file_size",
              "page_count", "language", "discovered_at", "last_verified_at", "access_status", "extraction_status",
              "license_status", "sensitivity_review", "revision_of", "superseded_by", "duplicate_count", "copy_count",
              "document_ids")
_write_lock = threading.Lock()
SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _occurrences(data_dir: Path) -> tuple[list[dict], dict]:
    """모든 작업의 documents.jsonl 을 읽어 (첨부 1건 = 1행) 목록과 읽기 통계를 돌려준다."""
    rows: list[dict] = []
    stats = {"jobs": 0, "documents": 0, "documents_without_files": 0, "unreadable_lines": 0, "invalid_attachments": 0}
    # data/<출력 폴더>/<작업>/documents.jsonl. output_root 는 data/ 바로 아래 폴더라고 가정한다.
    for path in sorted(p for p in data_dir.glob("*/*/documents.jsonl") if p.parent.parent.name != OUT_DIR):
        job_dir = path.parent
        stats["jobs"] += 1
        for line in jsonl_rows(path.read_text(encoding="utf-8", errors="replace")):
            if not line.strip():
                continue
            try:
                doc = json.loads(line)
                listed = doc.get("attachments") or []
                if not isinstance(listed, list):
                    raise ValueError("attachments")
            except (ValueError, AttributeError):
                stats["unreadable_lines"] += 1
                continue
            attachments = [a for a in listed if isinstance(a, dict) and SHA256_RE.fullmatch(str(a.get("sha256") or ""))
                           and isinstance(a.get("local_path") or "", str)]
            stats["documents"] += 1
            stats["invalid_attachments"] += len(listed) - len(attachments)
            if not attachments:
                stats["documents_without_files"] += 1
            seen_at = doc.get("downloaded_at") if isinstance(doc.get("downloaded_at"), str) else ""
            for att in attachments:
                stored = att.get("local_path") or ""
                rows.append({"doc": doc, "att": att, "run_root": job_dir.parent.name, "job_id": job_dir.name,
                             "local_path": stored, "exists": bool(stored) and resolve_job_path(job_dir, stored).is_file(),
                             "seen_at": seen_at})
    # 수집 시각이 없는 행은 뒤로 보낸다(대표 메타데이터나 '이전 판'이 되지 않게).
    rows.sort(key=lambda r: (not r["seen_at"], r["seen_at"], r["run_root"], r["job_id"], r["local_path"]))
    return rows, stats


def _entry(sha: str, group: list[dict], registry: tuple[Agency, ...]) -> dict:
    first = group[0]   # 가장 먼저 수집한 사본의 메타데이터를 대표값으로 쓴다
    doc, att = first["doc"], first["att"]
    agency = agency_for_url(registry, doc.get("source_url") or "")
    copies = [{k: r[k] for k in ("run_root", "job_id", "local_path", "exists", "seen_at")} for r in group]
    return {
        "file_id": sha[:16], "sha256": sha,
        "document_title": doc.get("title") or "", "file_title": att.get("display_title") or "",
        "document_ids": sorted({r["doc"].get("document_id") or "" for r in group} - {""}),
        "issuing_agency": doc.get("department") or None, "publishing_agency": agency.id if agency else None,
        "category": doc.get("category") or None, "publication_date": doc.get("publication_date") or None,
        "source_page_url": doc.get("source_url") or None, "download_url": att.get("source_url") or None,
        "original_name": att.get("original_name") or None,
        "file_format": (att.get("extension") or "").lstrip(".").lower() or None, "file_size": att.get("size_bytes"),
        # 아래 값은 아직 확인 절차가 없다. 추정으로 채우지 않는다.
        "page_count": None, "language": None, "license_status": None, "sensitivity_review": None,
        "discovered_at": group[0]["seen_at"] or None,
        "last_verified_at": max((r["seen_at"] for r in group), default="") or None,
        "access_status": "downloaded" if any(c["exists"] for c in copies) else "missing_local",
        "extraction_status": att.get("extraction_status") or None,
        "revision_of": None, "superseded_by": None,
        "duplicate_count": len(copies) - 1, "copies": copies,
    }


def _link_revisions(entries: dict[str, dict], rows: list[dict]) -> dict[str, dict]:
    """같은 게시물의 같은 이름 첨부가 수집 시점에 따라 내용이 달라졌으면 개정판으로 잇는다.
    확실할 때만 잇는다. 아래 경우는 서로 다른 파일일 수 있어 잇지 않는다.
    - 첨부 이름이 '다운로드' 같은 일반 문구이거나 수집 시각이 없다
    - 한 작업 안에 두 내용이 함께 있다
    - 내용이 A→B→A 처럼 되돌아갔다(어느 쪽이 최신인지 단정할 수 없다)"""
    places: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        title = str(row["att"].get("display_title") or "").strip()
        key = (str(row["doc"].get("source_url") or ""), title)
        if all(key) and row["seen_at"] and title.lower().strip(" :[]()") not in GENERIC_LABELS:
            places.setdefault(key, []).append(row)
    links: dict[str, dict] = {}
    for group in places.values():
        sequence = [r["att"]["sha256"] for r in group]
        changes = [sha for i, sha in enumerate(sequence) if i == 0 or sha != sequence[i - 1]]
        jobs_of = {sha: {(r["run_root"], r["job_id"]) for r in group if r["att"]["sha256"] == sha} for sha in changes}
        if (len(changes) < 2 or len(changes) != len(set(changes))
                or any(jobs_of[a] & jobs_of[b] for i, a in enumerate(changes) for b in changes[i + 1:])):
            continue
        for older, newer in zip(changes, changes[1:]):
            links.setdefault(older, {}).setdefault("superseded_by", newer)
            links.setdefault(newer, {}).setdefault("revision_of", older)
    return {sha: {**entry, **links.get(sha, {})} for sha, entry in entries.items()}


def _scan(data_dir: Path, registry: tuple[Agency, ...] | None) -> tuple[list[dict], dict]:
    rows, stats = _occurrences(data_dir)
    agencies = load_registry() if registry is None else registry
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row["att"]["sha256"], []).append(row)
    entries = _link_revisions({sha: _entry(sha, group, agencies) for sha, group in groups.items()}, rows)
    ordered = sorted(entries.values(), key=lambda e: (e["discovered_at"] or "", e["sha256"]))
    return ordered, stats


def _summary(entries: list[dict], stats: dict) -> dict:
    return {**stats, "unique_files": len(entries),
            "duplicate_copies": sum(e["duplicate_count"] for e in entries),
            "revisions": sum(1 for e in entries if e["revision_of"]),
            "missing_local": sum(1 for e in entries if e["access_status"] != "downloaded"),
            "total_bytes": sum(e["file_size"] or 0 for e in entries),
            "by_agency": dict(Counter(e["publishing_agency"] or "미확인" for e in entries)),
            "by_format": dict(Counter(e["file_format"] or "미확인" for e in entries))}


def build_manifest(data_dir: Path, registry: tuple[Agency, ...] | None = None) -> list[dict]:
    return _scan(data_dir, registry)[0]


def summarize(data_dir: Path, registry: tuple[Agency, ...] | None = None) -> dict:
    return _summary(*_scan(data_dir, registry))


def _csv_cell(value):
    """수집한 제목이 =, +, -, @ 로 시작하면 스프레드시트가 수식으로 실행하지 않게 작은따옴표를 붙인다."""
    return "'" + value if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def _csv_text(entries: list[dict]) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for entry in entries:
        row = {**entry, "copy_count": len(entry["copies"]), "document_ids": ";".join(entry["document_ids"])}
        writer.writerow({k: _csv_cell(v) for k, v in row.items()})
    return buffer.getvalue()


def write_manifest(data_dir: Path, registry: tuple[Agency, ...] | None = None) -> dict:
    """세 파일을 임시 이름으로 모두 쓴 뒤 교체한다. 동시에 끝난 작업들이 같은 임시 파일을 쓰지 않게 잠근다."""
    with _write_lock:
        entries, stats = _scan(data_dir, registry)
        summary = {**_summary(entries, stats), "generated_at": datetime.now().astimezone().isoformat(timespec="seconds")}
        out = data_dir / OUT_DIR
        out.mkdir(parents=True, exist_ok=True)
        outputs = {"files.jsonl": ("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries), "utf-8"),
                   "files.csv": (_csv_text(entries), "utf-8-sig"),
                   "summary.json": (json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")}
        token = uuid.uuid4().hex   # 다른 프로세스(CLI)와도 임시 이름이 겹치지 않게 한다
        staged = []
        try:
            for name, (text, encoding) in outputs.items():
                tmp = out / f".{name}.{token}.tmp"
                staged.append((tmp, out / name))
                tmp.write_text(text, encoding=encoding, newline="")
            for tmp, final in staged:
                tmp.replace(final)
        finally:
            for tmp, _ in staged:
                tmp.unlink(missing_ok=True)
        return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["build"])
    ap.add_argument("--data", default=str(Path(__file__).resolve().parent / "data"))
    args = ap.parse_args()
    print(json.dumps(write_manifest(Path(args.data)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

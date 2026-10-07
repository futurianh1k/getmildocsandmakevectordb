from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Iterable

from models import DocumentRecord

INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WHITESPACE_RE = re.compile(r"\s+")
CSV_TEXT_LIMIT = 30_000


def sanitize_filename(text: str, max_len: int = 150) -> str:
    text = WHITESPACE_RE.sub(" ", (text or "").strip())
    text = INVALID_FS_CHARS.sub("_", text).rstrip(" .")
    if not text:
        text = "untitled"
    stem = text.split(".")[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"COM[1-9]|LPT[1-9]", stem):
        text = "_" + text
    return text[:max_len].rstrip(" .") or "untitled"


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 10000):
        p = path.with_name(f"{path.stem}_{i}{path.suffix}")
        if not p.exists():
            return p
    raise RuntimeError("고유 파일명을 만들 수 없다.")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _flat_doc(doc: DocumentRecord) -> dict:
    att = [asdict(a) for a in doc.attachments]
    return {
        "document_id": doc.document_id,
        "list_page": doc.list_page,
        "title": doc.title,
        "department": doc.department,
        "publication_date": doc.publication_date,
        "category": doc.category,
        "toc": doc.toc,
        "source_url": doc.source_url,
        "list_url": doc.list_url,
        "attachment_count": len(att),
        "attachments_json": json.dumps(att, ensure_ascii=False),
        # 전문은 original_text.txt / documents.jsonl에 있다. CSV에는 Excel 셀 한도(32,767자) 안의 앞부분만 둔다.
        "original_text": doc.original_text[:CSV_TEXT_LIMIT],
        "original_text_chars": len(doc.original_text),
        "original_text_path": doc.original_text_path,
        "rag_chunks_path": doc.rag_chunks_path,
        "status": doc.status,
        "error": doc.error,
        "downloaded_at": doc.downloaded_at,
    }


def save_document(folder: Path, doc: DocumentRecord) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "metadata.json").write_text(json.dumps(doc.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    if doc.original_text:
        (folder / "original_text.txt").write_text(doc.original_text, encoding="utf-8")


def append_global(root: Path, doc: DocumentRecord) -> None:
    row = _flat_doc(doc)
    csv_path = root / "documents.csv"
    jsonl_path = root / "documents.jsonl"
    exists = csv_path.exists()
    fieldnames = list(row.keys())
    if exists:
        # 이전 버전으로 만든 CSV에 이어 쓸 때는 기존 헤더(열 순서)를 따른다.
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            header = next(csv.reader(f), None)
        if header:
            fieldnames = header
    with csv_path.open("a", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        if not exists:
            w.writeheader()
        w.writerow(row)
    with jsonl_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(doc.to_dict(), ensure_ascii=False) + "\n")


def load_completed_urls(root: Path) -> set[str]:
    path = root / "documents.jsonl"
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            x = json.loads(line)
            if x.get("status") in {"OK", "PARTIAL"} and x.get("source_url"):
                atts = x.get("attachments") or []
                if atts and all(Path(a.get("local_path", "")).exists() for a in atts if a.get("local_path")):
                    out.add(x["source_url"])
        except Exception:
            continue
    return out


def load_completed_urls_in_runs(output_root: Path) -> dict[str, str]:
    """출력 폴더 아래 모든 작업(<output_root>/<job_id>/)의 완료 문서 URL -> 작업 ID."""
    out: dict[str, str] = {}
    if not output_root.is_dir():
        return out
    for jsonl in sorted(output_root.glob("*/documents.jsonl")):
        for url in load_completed_urls(jsonl.parent):
            out.setdefault(url, jsonl.parent.name)
    return out

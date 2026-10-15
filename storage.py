from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path

from models import DocumentRecord

INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WHITESPACE_RE = re.compile(r"\s+")
CSV_TEXT_LIMIT = 30_000
# 무엇을 가리키는지 알 수 없는 첨부 링크 이름. 파일 이름·개정판 판정의 근거로 쓰지 않는다.
GENERIC_LABELS = frozenset({"pdf", "pdf 다운로드", "hwp", "hwp 다운로드", "다운로드", "첨부파일", "원문", "파일", "새창", "새 창"})
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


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


# json.dumps(ensure_ascii=False) 는 U+0085·U+2028·U+2029 를 그대로 쓴다. JSON 으로는 맞지만 str.splitlines() 가
# 이 문자에서 줄을 나눠 JSONL 한 줄이 쪼개진다(깨진 PDF 글자에서 실제로 나왔다). 쓸 때 이스케이프한다.
_LINE_BREAKS = {"\x85": "\\u0085", "\u2028": "\\u2028", "\u2029": "\\u2029"}


def jsonl_line(obj) -> str:
    text = json.dumps(obj, ensure_ascii=False)
    for raw, escaped in _LINE_BREAKS.items():
        text = text.replace(raw, escaped)
    return text + "\n"


def jsonl_rows(text: str) -> list[str]:
    """JSONL 의 줄. '\n' 으로만 나눈다(예전에 이스케이프 없이 쓴 파일도 읽는다)."""
    return [line for line in text.split("\n") if line.strip()]


def to_job_relative(path: Path, job_dir: Path) -> str:
    """documents.jsonl/metadata.json에 저장할 경로. job_dir 기준 상대경로로 적어 두면
    작업 폴더를 통째로 옮기거나(Windows → Linux, 호스트 ↔ 컨테이너 마운트 경로 변경) 경로가
    깨지지 않는다. job_dir 밖의 경로는(원래 나올 수 없지만 방어적으로) 절대경로 그대로 둔다."""
    try:
        return str(path.resolve().relative_to(job_dir.resolve()))
    except ValueError:
        return str(path.resolve())


def resolve_job_path(job_dir: Path, stored: str) -> Path:
    """documents.jsonl/metadata.json에 적힌 경로를 현재 머신 기준으로 다시 계산한다.

    새로 쓰는 경로는 job_dir 기준 상대경로다(to_job_relative). 이전 버전이 남긴 절대경로
    (이 머신의 경로, 또는 다른 머신·Windows의 경로)도 다음 순서로 시도해 호환한다.
    1) job_dir 기준 상대경로로 해석
    2) 그대로 써서 존재하면 사용(같은 머신에 쓴 절대경로)
    3) 경로 문자열에서 작업 폴더 이름(job_dir.name) 또는 'documents/' 뒤쪽만 잘라
       현재 job_dir에 이어붙인다. 예: 'C:\\Users\\a\\project\\data\\runs\\JOBID\\documents\\x.pdf'나
       '/home/old/project/data/runs/JOBID/documents/x.pdf'도, 데이터를 옮길 때 그 구조가
       유지됐다면 찾아낸다. (Path는 POSIX에서 백슬래시를 구분자로 보지 않으므로 직접 문자열을 다룬다.)
    못 찾으면 상대경로로 해석한 값을 그대로 반환한다. 존재하지 않을 수 있으며 호출부의
    Path.exists() 검사가 걸러낸다.
    """
    if not stored:
        return job_dir
    is_win_abs = bool(_WIN_DRIVE_RE.match(stored))
    is_posix_abs = stored.startswith("/")
    if not (is_win_abs or is_posix_abs):
        return job_dir / stored.replace("\\", "/")
    if is_posix_abs:
        direct = Path(stored)
        if direct.exists():
            return direct
    norm = stored.replace("\\", "/")
    for marker in (f"/{job_dir.name}/", "/documents/"):
        idx = norm.rfind(marker)
        if idx != -1:
            tail = norm[idx + len(marker):]
            if marker == "/documents/":
                tail = "documents/" + tail
            return job_dir / tail
    return job_dir / Path(norm).name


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
        f.write(jsonl_line(doc.to_dict()))


def load_completed_urls(root: Path) -> set[str]:
    path = root / "documents.jsonl"
    if not path.exists():
        return set()
    out = set()
    for line in jsonl_rows(path.read_text(encoding="utf-8", errors="ignore")):
        try:
            x = json.loads(line)
            if x.get("status") in {"OK", "PARTIAL"} and x.get("source_url"):
                atts = x.get("attachments") or []
                if atts and all(resolve_job_path(root, a.get("local_path", "")).exists()
                                 for a in atts if a.get("local_path")):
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

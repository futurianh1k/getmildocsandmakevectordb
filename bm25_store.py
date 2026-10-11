"""BM25 코퍼스 저장·로드. 새 색인은 JSON으로 쓰고, 기존 bm25.pkl은 전역 객체를 거부하는 로더로만 읽는다."""
from __future__ import annotations

import io
import json
import pickle
from pathlib import Path

JSON_NAME = "bm25.json"
LEGACY_NAME = "bm25.pkl"


class _DataOnlyUnpickler(pickle.Unpickler):
    """list/dict/str 같은 기본 자료형만 허용한다. 클래스·함수 참조(코드 실행 경로)는 모두 거부한다."""

    def find_class(self, module: str, name: str):
        raise ValueError(f"bm25.pkl에 허용되지 않은 객체가 있습니다: {module}.{name}")


def exists(db_dir: Path) -> bool:
    return (db_dir / JSON_NAME).exists() or (db_dir / LEGACY_NAME).exists()


def save(db_dir: Path, chunk_ids: list[str], corpus: list[list[str]]) -> None:
    tmp = db_dir / (JSON_NAME + ".tmp")
    tmp.write_text(json.dumps({"chunk_ids": chunk_ids, "corpus": corpus}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(db_dir / JSON_NAME)


def _validate(data: object) -> dict:
    if (not isinstance(data, dict) or not isinstance(data.get("chunk_ids"), list)
            or not isinstance(data.get("corpus"), list) or len(data["chunk_ids"]) != len(data["corpus"])):
        raise ValueError("BM25 색인 형식이 올바르지 않습니다.")
    return {"chunk_ids": data["chunk_ids"], "corpus": data["corpus"]}


def load(db_dir: Path) -> dict:
    json_path = db_dir / JSON_NAME
    if json_path.exists():
        return _validate(json.loads(json_path.read_text(encoding="utf-8")))
    legacy = db_dir / LEGACY_NAME
    if not legacy.exists():
        raise FileNotFoundError(f"BM25 색인이 없습니다: {db_dir}")
    return _validate(_DataOnlyUnpickler(io.BytesIO(legacy.read_bytes())).load())

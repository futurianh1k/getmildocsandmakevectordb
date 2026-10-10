import json
import sys
from argparse import Namespace
from types import SimpleNamespace

import pymupdf
import pytest

import ocr_local as ocr


def test_paddle_korean_is_explicit_when_custom_detector_disables_language_selection(tmp_path, monkeypatch):
    options = []
    monkeypatch.setitem(sys.modules, "paddle", SimpleNamespace(__version__="test", is_compiled_with_cuda=lambda: True,
                          device=SimpleNamespace(cuda=SimpleNamespace(device_count=lambda: 2))))
    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(
        __version__="3.7.0", PaddleOCR=lambda **kw: options.append(kw)))
    monkeypatch.setenv("PADDLE_PDX_CACHE_HOME", str(tmp_path / "old-cache"))
    engine = ocr.PaddleEngine("gpu:1", "korean", tmp_path / "models")
    # In 3.7, supplying a detector ignores lang=korean and otherwise picks a Chinese default.
    assert options[0]["text_recognition_model_name"] == "korean_PP-OCRv5_mobile_rec"
    assert options[0]["device"] == "gpu:1"
    assert engine.info["recognizer"] == "korean_PP-OCRv5_mobile_rec"


def manifest_fixture(tmp_path):
    path = tmp_path / "scan.pdf"
    with pymupdf.open() as doc:
        for _ in range(4):
            doc.new_page()
        doc.save(path)
    manifest = tmp_path / "manifest.json"
    ocr.prepare([path, path], [1, 2, 3, 4], 72, manifest)
    return path, manifest


def test_prepare_deduplicates_and_rejects_nonexistent_pages(tmp_path):
    path, manifest = manifest_fixture(tmp_path)
    value = json.loads(manifest.read_text())
    assert len(value["pages"]) == 4
    assert {j["sha256"] for j in value["pages"]} == {ocr.file_hash(path)}
    with pytest.raises(ValueError, match="초과"):
        ocr.prepare([path], [5], 72, tmp_path / "invalid.json")
    assert not (tmp_path / "invalid.json").exists()


def test_two_shards_cover_manifest_and_resume_validates_cache(tmp_path, monkeypatch):
    _, manifest = manifest_fixture(tmp_path)
    calls = []

    class Engine:
        def __init__(self, device, language, cache):
            self.info = {"backend": "paddle", "device": device, "language": language}

        def recognize(self, pix, dpi):
            calls.append(dpi)
            return [{"text": "국방 정책", "confidence": 0.9, "polygon": [[0, 0], [10, 10]]}]

    monkeypatch.setattr(ocr, "PaddleEngine", Engine)
    args = Namespace(manifest=manifest, backend="paddle", language="korean", cache=tmp_path / "models",
                     device="gpu:0", out=tmp_path / "ocr", shards=2, shard_index=0,
                     overwrite=False, previews=None)
    first = ocr.run(args)
    args.shard_index = 1
    args.device = "gpu:1"
    second = ocr.run(args)
    assert [r["page"] for r in first["records"]] == [1, 3]
    assert [r["page"] for r in second["records"]] == [2, 4]
    assert len(calls) == 4 and len(list(args.out.glob("*/p*.md"))) == 4
    resumed = ocr.run(args)
    assert len(calls) == 4 and all(r["status"] == "cached" for r in resumed["records"])
    args.language = "ch"
    with pytest.raises(ValueError, match="캐시 설정"):
        ocr.run(args)


def test_changed_source_is_rejected_before_loading_engine(tmp_path, monkeypatch):
    path, manifest = manifest_fixture(tmp_path)
    path.write_bytes(path.read_bytes() + b"\nchanged")
    monkeypatch.setattr(ocr, "PaddleEngine", lambda *_: pytest.fail("changed PDF must fail before loading GPU model"))
    args = Namespace(manifest=manifest, shards=1, shard_index=0)
    with pytest.raises(ValueError, match="PDF가 바뀌었다"):
        ocr.run(args)

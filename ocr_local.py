"""동일 PDF 페이지를 PaddleOCR(GPU) / Tesseract(CPU)로 비교한다.

prepare로 고정 manifest를 만든 후 run을 백엔드별로 실행한다.
출력은 dataset_builder --ocr-dir에 넘길 수 있는 <sha16>/pNNNN.md 구조다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from pathlib import Path


def save_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def prepare(pdfs: list[Path], pages: list[int], dpi: int, manifest: Path) -> dict:
    import pymupdf

    jobs = []
    seen = set()
    for path in pdfs:
        path = path.resolve()
        sha = file_hash(path)
        with pymupdf.open(path) as doc:
            for page in pages:
                if page > len(doc):
                    raise ValueError(f"{path.name}: {page}쪽은 전체 {len(doc)}쪽을 초과한다.")
                identity = (sha, page)
                if identity in seen:
                    continue
                seen.add(identity)
                jobs.append({"path": str(path), "name": path.name, "sha256": sha,
                             "key": sha[:16], "page": page, "n_pages": len(doc)})
    result = {"version": 1, "dpi": dpi, "pages": jobs}
    save_json(manifest, result)
    return result


class PaddleEngine:
    def __init__(self, device: str, language: str, cache: Path):
        os.environ["PADDLE_PDX_CACHE_HOME"] = str(cache.resolve())
        os.environ.setdefault("HF_HOME", str((cache / "huggingface").resolve()))
        from paddleocr import PaddleOCR
        import paddle
        import paddleocr
        if not device.startswith("gpu:") or not paddle.is_compiled_with_cuda() or paddle.device.cuda.device_count() == 0:
            raise ValueError("PaddleOCR은 GPU로 실행합니다. GPU 없는 장비는 웹 UI의 OCR API 모델을 사용하세요.")

        recognition_models = {"korean": "korean_PP-OCRv5_mobile_rec",
                              "ch": "PP-OCRv5_server_rec", "chinese_cht": "PP-OCRv5_server_rec"}
        if language not in recognition_models:
            raise ValueError("Paddle 비교 언어: korean, ch, chinese_cht")
        recognizer = recognition_models[language]
        self.info = {"backend": "paddle", "device": device, "language": language,
                     "paddle_version": paddle.__version__, "paddleocr_version": paddleocr.__version__,
                     "ocr_version": "PP-OCRv5", "detector": "PP-OCRv5_server_det", "recognizer": recognizer}
        # PaddleOCR 3.7 ignores lang/version when *any* model name is supplied.
        # Set both names explicitly so the default PP-OCRv6 recognizer cannot replace Korean.
        self.engine = PaddleOCR(device=device,
                                text_detection_model_name="PP-OCRv5_server_det",
                                text_recognition_model_name=recognizer,
                                use_doc_orientation_classify=False, use_doc_unwarping=False,
                                use_textline_orientation=False)
        self.info["model_hashes"] = {
            name: {p.name: file_hash(p) for p in sorted((cache / "official_models" / name).glob("inference.*"))}
            for name in ("PP-OCRv5_server_det", recognizer)}

    def recognize(self, pix, dpi: int) -> list[dict]:
        import numpy as np

        # PyMuPDF RGB -> Paddle/OpenCV BGR; copy avoids negative strides.
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        result = list(self.engine.predict(arr[:, :, ::-1].copy()))
        lines = []
        for page in result:
            value = page["res"] if "res" in page else page
            for text, score, poly in zip(value["rec_texts"], value["rec_scores"], value["rec_polys"]):
                lines.append({"text": text, "confidence": float(score), "polygon": poly.tolist()})
        return lines


class TesseractEngine:
    def __init__(self, language: str, tessdata: Path):
        import tesserocr

        self.info = {"backend": "tesseract", "device": "cpu", "language": language,
                     "version": tesserocr.tesseract_version(), "psm": "AUTO",
                     "traineddata": {lang: file_hash(tessdata / f"{lang}.traineddata")
                                     for lang in language.split("+")}}
        self.engine = tesserocr.PyTessBaseAPI(path=str(tessdata.resolve()), lang=language,
                                             psm=tesserocr.PSM.AUTO, oem=tesserocr.OEM.LSTM_ONLY)

    def recognize(self, pix, dpi: int) -> list[dict]:
        import tesserocr

        self.engine.SetImageBytes(pix.samples, pix.width, pix.height, 3, pix.stride)
        self.engine.SetSourceResolution(dpi)
        self.engine.Recognize()
        it = self.engine.GetIterator()
        if it is None:
            return []
        lines = []
        for item in tesserocr.iterate_level(it, tesserocr.RIL.TEXTLINE):
            text = (item.GetUTF8Text(tesserocr.RIL.TEXTLINE) or "").strip()
            if not text:
                continue
            box = item.BoundingBox(tesserocr.RIL.TEXTLINE)
            lines.append({"text": text, "confidence": item.Confidence(tesserocr.RIL.TEXTLINE) / 100,
                          "box": list(box) if box else None})
        return lines

    def close(self):
        self.engine.End()


def download_tessdata(out: Path, languages: list[str]):
    import httpx

    for lang in languages:
        if lang not in {"kor", "chi_tra", "chi_sim", "eng"}:
            raise ValueError(f"지원 다운로드 언어: kor, chi_tra, chi_sim, eng ({lang})")
        path = out / f"{lang}.traineddata"
        if path.exists():
            print(f"기존 모델: {path}", flush=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/main/{lang}.traineddata"
        tmp = path.with_suffix(".tmp")
        with httpx.stream("GET", url, timeout=180, follow_redirects=True) as r:
            r.raise_for_status()
            with tmp.open("wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
        tmp.replace(path)
        print(f"저장: {path} ({path.stat().st_size:,} bytes)", flush=True)


def run(args) -> dict:
    import pymupdf

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    jobs = manifest["pages"][args.shard_index::args.shards]
    # Ensure the manifest still describes these exact source PDFs.
    for path, sha in {(j["path"], j["sha256"]) for j in jobs}:
        if file_hash(Path(path)) != sha:
            raise ValueError(f"manifest 작성 후 PDF가 바뀌었다: {path}")
    started = time.perf_counter()
    engine = (PaddleEngine(args.device, args.language, args.cache) if args.backend == "paddle"
              else TesseractEngine(args.language, args.tessdata))
    init_seconds = time.perf_counter() - started
    records = []
    try:
        for job in jobs:
            base = args.out / job["key"] / f'p{job["page"]:04d}'
            settings = {**engine.info, "dpi": manifest["dpi"], "sha256": job["sha256"], "page": job["page"]}
            if base.with_suffix(".json").exists() and base.with_suffix(".md").exists() and not args.overwrite:
                old = json.loads(base.with_suffix(".json").read_text(encoding="utf-8"))
                if old.get("settings") != settings:
                    raise ValueError(f"캐시 설정이 다르다. 새 --out 또는 --overwrite 사용: {base}")
                records.append({**job, "status": "cached"})
                continue
            t0 = time.perf_counter()
            try:
                with pymupdf.open(job["path"]) as doc:
                    pix = doc[job["page"] - 1].get_pixmap(dpi=manifest["dpi"], colorspace=pymupdf.csRGB, alpha=False)
                render_seconds = time.perf_counter() - t0
                if args.previews:
                    args.previews.mkdir(parents=True, exist_ok=True)
                    pix.save(str(args.previews / f'{job["key"]}_p{job["page"]:04d}.png'))
                t1 = time.perf_counter()
                lines = engine.recognize(pix, manifest["dpi"])
                ocr_seconds = time.perf_counter() - t1
                text_value = "\n".join(line["text"] for line in lines).strip()
                record = {**job, "status": "ok" if text_value else "empty", "render_seconds": render_seconds,
                          "ocr_seconds": ocr_seconds, "characters": len(text_value), "lines": len(lines)}
                save_json(base.with_suffix(".json"), {"settings": settings, "metrics": record, "lines": lines})
                tmp = base.with_suffix(".md.tmp")
                tmp.write_text(text_value + "\n", encoding="utf-8")
                tmp.replace(base.with_suffix(".md"))
                records.append(record)
                print(f'{job["name"]} p{job["page"]}: {len(text_value)}자, OCR {ocr_seconds:.2f}s', flush=True)
            except Exception as exc:
                records.append({**job, "status": "failed", "error": str(exc)})
                print(f'{job["name"]} p{job["page"]}: 실패 {exc}', flush=True)
    finally:
        if hasattr(engine, "close"):
            engine.close()
    measured = [r for r in records if "ocr_seconds" in r]
    report = {"engine": engine.info, "manifest_sha256": file_hash(args.manifest), "dpi": manifest["dpi"],
              "shard_index": args.shard_index, "shards": args.shards, "initialization_seconds": init_seconds,
              "wall_seconds": time.perf_counter() - started,
              "ocr_seconds": sum(r["ocr_seconds"] for r in measured), "records": records}
    save_json(args.out / f"report-{args.shard_index}.json", report)
    if any(r["status"] == "failed" for r in records):
        raise SystemExit(1)
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    commands = ap.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare")
    p.add_argument("--pdf", type=Path, action="append", required=True)
    p.add_argument("--pages", default="5,20,50", help="PDF의 1부터 시작하는 페이지 번호")
    p.add_argument("--dpi", type=int, default=200)
    p.add_argument("--manifest", type=Path, default=Path("dataset/ocr-bench/manifest.json"))
    p = commands.add_parser("download-tessdata")
    p.add_argument("--out", type=Path, default=Path("dataset/ocr-models/tessdata"))
    p.add_argument("--languages", default="kor,chi_tra,eng")
    p = commands.add_parser("run")
    p.add_argument("--backend", choices=["paddle", "tesseract"], required=True)
    p.add_argument("--manifest", type=Path, default=Path("dataset/ocr-bench/manifest.json"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--language", help="Paddle: korean/ch/chinese_cht; Tesseract: kor+chi_tra+eng")
    p.add_argument("--device", default="gpu:0")
    p.add_argument("--cache", type=Path, default=Path("dataset/ocr-models/paddle"))
    p.add_argument("--tessdata", type=Path, default=Path("dataset/ocr-models/tessdata"))
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--shard-index", type=int, default=0)
    p.add_argument("--previews", type=Path)
    p.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()
    if args.command == "prepare":
        pages = list(dict.fromkeys(int(s) for s in args.pages.split(",")))
        if args.dpi < 1 or not pages or min(pages) < 1:
            ap.error("dpi와 페이지 번호는 양수여야 한다.")
        result = prepare(args.pdf, pages, args.dpi, args.manifest)
        print(f'{args.manifest}: {len(result["pages"])}페이지')
    elif args.command == "download-tessdata":
        download_tessdata(args.out, args.languages.split(","))
    else:
        if args.shards < 1 or not 0 <= args.shard_index < args.shards:
            ap.error("0 <= shard-index < shards 조건이 필요하다.")
        args.language = args.language or ("korean" if args.backend == "paddle" else "kor+chi_tra+eng")
        run(args)


if __name__ == "__main__":
    main()

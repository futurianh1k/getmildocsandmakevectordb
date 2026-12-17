# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 빌드 설정: 오프라인 데모를 Windows 실행 파일 1개(dist/MND-RAG-Demo.exe)로 묶는다.

Windows 의 Python 3.11 에서 실행한다(저장소 루트에서):
    py -3.11 -m pip install -r requirements.txt pyinstaller==6.16.0
    py -3.11 scripts/make_synthetic_data.py
    py -3.11 -m PyInstaller --noconfirm packaging/windows/mnd_rag_demo.spec

구성
- 진입점은 windows_launcher.py 하나다. 프로그램 모듈(*.py)·static/·config/·demo/ 는 컴파일하지 않고 app/ 폴더로
  넣는다. 실행기가 이것을 %LOCALAPPDATA%\\MND-RAG-Demo\\app 에 풀고 그 폴더에서 서버를 띄운다.
- 프로그램 모듈을 hiddenimports 로 분석에 넣어, 모듈이 쓰는 외부 패키지(fastapi·qdrant·kiwipiepy 등)는 exe 에 묶인다.
"""
import hashlib
import shutil
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).resolve().parents[1]
STAGE = Path(workpath) / "stage" / "app"
# 데모 실행에 쓰지 않는 서버 측 스크립트. 넣어도 되지만 GPU 패키지를 찾느라 분석만 느려진다.
SKIP = {"windows_launcher.py", "local_llm_server.py", "local_vlm_server.py", "local_embedding_server.py",
        "local_rerank_server.py", "serve_models.py", "ocr_local.py", "benchmark_llm.py", "benchmark_vlm.py"}
MODULES = sorted(p for p in ROOT.glob("*.py") if p.name not in SKIP)
FOLDERS = ["static", "config", "demo"]

if not (ROOT / "demo" / "vectordb" / "index_metadata.json").exists():
    raise SystemExit("demo/vectordb 가 없습니다. 먼저 scripts/make_synthetic_data.py 를 실행하세요.")

# 프로그램 파일을 모으고 내용으로 BUILD_ID 를 만든다(바뀐 빌드만 다시 풀게).
if STAGE.exists():
    shutil.rmtree(STAGE)
STAGE.mkdir(parents=True)
digest = hashlib.sha256()
for path in MODULES:
    shutil.copy2(path, STAGE / path.name)
for folder in FOLDERS:
    shutil.copytree(ROOT / folder, STAGE / folder,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".lock"))
for path in sorted(p for p in STAGE.rglob("*") if p.is_file()):
    digest.update(path.relative_to(STAGE).as_posix().encode())
    digest.update(path.read_bytes())
(STAGE / "BUILD_ID").write_text(digest.hexdigest()[:16], encoding="utf-8")

project = {p.stem for p in ROOT.glob("*.py")}
hiddenimports = sorted(p.stem for p in MODULES)
hiddenimports += collect_submodules("uvicorn") + collect_submodules("qdrant_client.local")
hiddenimports += ["kiwipiepy_model", "rank_bm25", "multipart", "python_multipart"]
datas = [(str(STAGE), "app")]
datas += collect_data_files("kiwipiepy_model") + collect_data_files("kiwipiepy")
binaries = collect_dynamic_libs("kiwipiepy")

a = Analysis(
    [str(ROOT / "windows_launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["torch", "transformers", "vllm", "paddle", "paddleocr", "tensorflow", "matplotlib", "tkinter",
              "IPython", "pytest"],
    noarchive=False,
)
# 프로그램 모듈은 app/ 의 원본 .py 를 쓴다(자기 위치 기준으로 data/·static/ 을 찾기 때문).
a.pure = [entry for entry in a.pure if entry[0].split(".")[0] not in project]
# Playwright 브라우저 드라이버(약 100MB)는 '문서 수집' 전용이다. 데모 exe 는 수집을 하지 않으므로 뺀다(모듈 import 는 된다).
def _not_driver(entry):
    return not entry[0].replace("\\", "/").startswith("playwright/driver")


a.datas = [entry for entry in a.datas if _not_driver(entry)]
a.binaries = [entry for entry in a.binaries if _not_driver(entry)]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    # UTF-8 모드: 한국어 Windows(cp949)에서도 파일·콘솔을 UTF-8 로 읽고 쓴다(encoding 을 적지 않은 open() 포함).
    [("X utf8_mode=1", None, "OPTION")],
    a.binaries,
    a.datas,
    [],
    name="MND-RAG-Demo",
    debug=False,
    strip=False,
    upx=False,
    console=True,
    runtime_tmpdir=None,
)

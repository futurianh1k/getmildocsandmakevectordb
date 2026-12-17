"""Windows 데모 실행 파일(MND-RAG-Demo.exe)의 진입점. PyInstaller 가 이 파일 하나를 exe 로 만든다.

하는 일
1. exe 안에 묶인 프로그램 폴더(app/)를 %LOCALAPPDATA%\\MND-RAG-Demo\\app 으로 풀어 둔다.
   프로그램 모듈이 자기 위치(Path(__file__)) 옆에 data/·config/ 를 만들고 쓰기 때문에, exe 가 실행될 때마다
   지워지는 임시 폴더가 아니라 남아 있는 폴더에서 돌아야 한다. 빌드가 바뀌었을 때만 다시 풀고,
   data/ 는 덮어쓰지 않는다(대화 기록·설정 유지).
2. 오프라인 데모 모드(MND_DEMO=1)를 켜고 합성데이터 벡터DB로 웹 서버를 띄운 뒤 브라우저를 연다.

GPU·모델 서버·API 키·인터넷 없이 질의응답(검색 → 발췌형 답변 → 근거 검증)을 시연한다.
명령행: MND-RAG-Demo.exe [--port 8000] [--no-browser] [--reset]
"""
from __future__ import annotations

import argparse
import os
import runpy
import shutil
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

APP_NAME = "MND-RAG-Demo"
KEEP = {"data"}          # 다시 풀 때 남겨 두는 사용자 데이터


def bundle_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def install_dir() -> Path:
    base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME / "app"


def unpack(reset: bool = False) -> Path:
    """묶인 프로그램을 설치 폴더로 푼다. BUILD_ID 가 같으면 건너뛴다."""
    src = bundle_dir() / "app"
    if not src.exists():                      # 개발 중(묶이지 않은 상태)에는 저장소 폴더를 그대로 쓴다
        return Path(__file__).resolve().parent
    dst = install_dir()
    build_id = (src / "BUILD_ID").read_text(encoding="utf-8").strip()
    stamp = dst / "BUILD_ID"
    if reset and dst.exists():
        shutil.rmtree(dst)
    if stamp.exists() and stamp.read_text(encoding="utf-8").strip() == build_id:
        return dst
    print(f"프로그램 파일을 준비합니다: {dst}")
    dst.mkdir(parents=True, exist_ok=True)
    for item in dst.iterdir():
        if item.name in KEEP:
            continue
        shutil.rmtree(item) if item.is_dir() else item.unlink()
    for item in src.iterdir():
        target = dst / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)
    return dst


def free_port(preferred: int) -> int:
    for port in [preferred, *range(preferred + 1, preferred + 50)]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def open_browser_when_ready(url: str, port: int) -> None:
    def wait():
        for _ in range(240):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.5)
        webbrowser.open(url)
    threading.Thread(target=wait, daemon=True).start()


def run_script(app_dir: Path, script: str, args: list[str]) -> None:
    """프로그램이 하위 작업을 'sys.executable 스크립트.py' 로 띄우면 exe 가 다시 불린다. 그 스크립트를 실행한다."""
    path = Path(script)
    if not path.is_absolute():
        path = app_dir / path
    sys.argv = [str(path), *args]
    runpy.run_path(str(path), run_name="__main__")


def safe_console() -> None:
    """콘솔이 한글을 못 쓰는 코드 페이지여도 출력 때문에 멈추지 않게 한다."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> None:
    safe_console()
    if len(sys.argv) > 1 and sys.argv[1].lower().endswith(".py"):
        app_dir = unpack()
        sys.path.insert(0, str(app_dir))
        os.chdir(app_dir)
        os.environ.setdefault("MND_DEMO", "1")
        run_script(app_dir, sys.argv[1], sys.argv[2:])
        return

    parser = argparse.ArgumentParser(prog=f"{APP_NAME}.exe", description="국방 정책문서 RAG 오프라인 데모")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    parser.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않는다")
    parser.add_argument("--reset", action="store_true", help="설치 폴더를 지우고 처음 상태로 다시 푼다")
    args = parser.parse_args()

    app_dir = unpack(reset=args.reset)
    sys.path.insert(0, str(app_dir))
    os.chdir(app_dir)
    os.environ["MND_DEMO"] = "1"
    os.environ.setdefault("PYTHONUTF8", "1")
    port = free_port(args.port)
    url = f"http://127.0.0.1:{port}/"

    print("=" * 64)
    print(" 국방 정책문서 RAG - 오프라인 데모 (합성데이터)")
    print(f" 주소: {url}")
    print(f" 설치 폴더: {app_dir}")
    print(" GPU·모델 서버·인터넷 없이 동작합니다. 자료는 시연용 합성데이터이며 실제 정책과 무관합니다.")
    print(" 끝내려면 이 창을 닫거나 Ctrl+C 를 누르세요.")
    print("=" * 64)
    if not args.no_browser:
        open_browser_when_ready(url, port)

    import uvicorn
    import app as web_app
    uvicorn.run(web_app.app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:                   # 콘솔이 바로 닫히지 않게 오류를 보여 주고 기다린다
        import traceback
        traceback.print_exc()
        print(f"\n실행 중 오류가 발생했습니다: {exc}")
        if sys.stdin and sys.stdin.isatty():
            input("Enter 를 누르면 창을 닫습니다.")
        sys.exit(1)

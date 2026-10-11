"""웹 API 보호: 토큰 인증, 쓰기 경로·크롤 URL·LLM 엔드포인트 검증."""
from __future__ import annotations

import hmac
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse

COOKIE_NAME = "api_token"
PUBLIC_API_PATHS = frozenset({"/api/auth/login"})
DEFAULT_CRAWL_HOSTS = ("mnd.go.kr",)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def configured_token() -> str:
    return os.getenv("APP_API_TOKEN", "").strip()


def token_matches(candidate: str) -> bool:
    expected = configured_token()
    return bool(expected) and hmac.compare_digest(candidate.encode(), expected.encode())


def request_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-token") or request.cookies.get(COOKIE_NAME, "")


def is_authorized(request: Request) -> bool:
    return not configured_token() or token_matches(request_token(request))


async def auth_middleware(request: Request, call_next):
    """/api/* 는 토큰이 설정되어 있으면 인증을 요구한다. 페이지·정적 파일·/health 는 공개한다."""
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS and not is_authorized(request):
        return JSONResponse({"detail": "인증이 필요합니다."}, status_code=401)
    return await call_next(request)


def is_loopback(host: str) -> bool:
    return host in LOOPBACK_HOSTS


def check_bind(host: str) -> None:
    if not is_loopback(host) and not configured_token():
        sys.exit(f"{host} 로 열려면 APP_API_TOKEN 을 설정해야 합니다. 인증 없이 외부에 노출하지 않습니다.")


def resolve_output_root(value: str, data_dir: Path) -> Path:
    """수집 결과 경로를 data_dir 안으로 제한한다(.. 와 심볼릭 링크 우회 포함)."""
    base = data_dir.resolve()
    path = Path(value).expanduser()
    resolved = (path if path.is_absolute() else base.parent / path).resolve()
    if resolved != base and base not in resolved.parents:
        raise ValueError(f"output_root는 {base} 아래여야 합니다.")
    return resolved


def _hostnames(env: str, defaults: tuple[str, ...] = ()) -> set[str]:
    extra = {h.strip().lower() for h in os.getenv(env, "").split(",") if h.strip()}
    return {*defaults, *extra}


def validate_start_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    allowed = _hostnames("CRAWL_ALLOWED_HOSTS", DEFAULT_CRAWL_HOSTS)
    if (parts.scheme != "https" or parts.username or parts.password or not host
            or not any(host == a or host.endswith("." + a) for a in allowed)):
        raise ValueError("start_url은 허용된 사이트의 https 주소여야 합니다. (허용 호스트 추가: CRAWL_ALLOWED_HOSTS)")
    return url


def allowed_llm_endpoints() -> set[str]:
    """기본 엔드포인트, 모델 카탈로그의 엔드포인트, ALLOWED_LLM_ENDPOINTS 로 추가한 주소."""
    from model_control import base_catalog
    from models import DEFAULT_LLM_ENDPOINT
    found = {DEFAULT_LLM_ENDPOINT, *(m["endpoint"] for m in base_catalog() if m.get("endpoint"))}
    found.update(e for e in os.getenv("ALLOWED_LLM_ENDPOINTS", "").split(",") if e.strip())
    return {e.strip().rstrip("/") for e in found}


def validate_llm_endpoint(endpoint: str, allowed: set[str]) -> str:
    if endpoint.strip().rstrip("/") not in allowed:
        raise ValueError("허용되지 않은 LLM 엔드포인트입니다. 서버의 ALLOWED_LLM_ENDPOINTS 에 등록하세요.")
    return endpoint

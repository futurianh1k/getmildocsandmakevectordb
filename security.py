"""웹 API 보호: 토큰 인증, 쓰기 경로·크롤 URL·LLM 엔드포인트 검증."""
from __future__ import annotations

import asyncio
import hmac
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse

COOKIE_NAME = "api_token"
SESSION_COOKIE = "session"
PUBLIC_API_PATHS = frozenset({"/api/auth/login", "/api/auth/me"})
# 일반 유저에게 허용하는 API. 여기에 없는 /api/* 는 모두 관리자 전용이다(새 API 도 기본은 관리자 전용).
USER_API_PATHS = frozenset({"/api/ask", "/api/ask/stream", "/api/rag/status", "/api/auth/logout", "/api/auth/password", "/api/my/history"})
USER_API_PATTERNS = (re.compile(r"^/api/figures/[^/]+$"), re.compile(r"^/api/history/[^/]+/feedback$"), re.compile(r"^/api/my/history/[^/]+$"))
OPEN_ADMIN = {"id": "", "username": "", "role": "admin"}          # 계정도 토큰도 없는 설치(로컬 단독 사용)
# 프록시·터널이 붙이는 머리글. 이것이 있으면 이 기기에서 직접 연 요청이 아니다.
FORWARDED_HEADERS = ("cf-connecting-ip", "cf-ray", "x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded")
TOKEN_ADMIN = {"id": "", "username": "api-token", "role": "admin"}  # APP_API_TOKEN 으로 들어온 스크립트
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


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


def auth_mode() -> str:
    """accounts: 계정이 있어 로그인이 필요하다. token: 토큰만 설정됐다. open: 둘 다 없어 누구나 관리자다."""
    import accounts
    return "accounts" if accounts.store.has_users() else "token" if configured_token() else "open"


def is_local_request(request: Request) -> bool:
    """이 기기에서 브라우저로 직접 연 요청인가. 서버가 127.0.0.1 에만 열려 있어도 터널·프록시는 그 주소로 들어오고,
    다른 사이트가 이름을 바꿔치기해(DNS rebinding) 부를 수도 있으므로 전달 머리글과 Host 를 함께 본다."""
    host = (request.url.hostname or "").lower()
    client = request.client.host if request.client else ""
    return is_loopback(host) and is_loopback(client) and not any(h in request.headers for h in FORWARDED_HEADERS)


def trusted_proxies() -> set[str]:
    """전달 머리글을 믿어도 되는 연결 상대: 이 기기(cloudflared 등)와 TRUSTED_PROXIES 에 적은 프록시 주소."""
    return LOOPBACK_HOSTS | {p.strip() for p in os.getenv("TRUSTED_PROXIES", "").split(",") if p.strip()}


def client_address(request: Request) -> str:
    """로그인 시도를 세는 단위. 전달 머리글은 믿는 프록시가 보낸 것만 쓴다(아무나 보낸 것을 믿으면
    요청마다 주소를 바꿔 적어 한도를 피한다). 터널 뒤에서는 Cloudflare 가 넣어 주는 접속 주소를 쓴다."""
    peer = request.client.host if request.client else ""
    trusted = trusted_proxies()
    if peer not in trusted:
        return peer[:64]
    # X-Forwarded-For 는 프록시가 뒤에 덧붙인다. 앞쪽은 보낸 쪽이 적을 수 있으므로 뒤에서부터 믿는 프록시를 건너뛴다.
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    forwarded = request.headers.get("cf-connecting-ip", "").strip() or next((h for h in reversed(hops) if h not in trusted), "")
    return (forwarded or peer)[:64]


def same_origin(request: Request) -> bool:
    """브라우저가 다른 사이트의 지시로 보낸 요청이 아닌가. 브라우저가 아닌 호출(스크립트)은 출처 머리글이 없다."""
    site = request.headers.get("sec-fetch-site", "").lower()
    if site:
        return site in {"same-origin", "none"}
    origin = request.headers.get("origin")
    return origin is None or urlsplit(origin).netloc.lower() == request.headers.get("host", "").lower()


def principal(request: Request) -> dict | None:
    """요청을 보낸 주체({id, username, role}). 인증되지 않았으면 None."""
    import accounts
    if token_matches(request_token(request)):
        return TOKEN_ADMIN
    user = accounts.store.session_user(request.cookies.get(SESSION_COOKIE, "")) if accounts.store.has_users() else None
    if user:
        return {"id": user["id"], "username": user["username"], "role": user["role"]}
    # 계정도 토큰도 없으면 이 기기에서 직접 연 사람만 관리자다. 밖에서 들어온 요청은 아무것도 못 한다.
    return OPEN_ADMIN if auth_mode() == "open" and is_local_request(request) else None


def user_may_call(path: str) -> bool:
    return path in USER_API_PATHS or any(p.match(path) for p in USER_API_PATTERNS)


async def auth_middleware(request: Request, call_next):
    """/api/* 는 로그인(또는 토큰)을 요구하고, 일반 유저에게는 질의응답에 필요한 것만 연다.
    페이지·정적 파일·/health 는 공개한다."""
    path = request.url.path
    if path.startswith("/api/"):
        # 쿠키는 SameSite=Strict 라 따라오지 않지만, 계정 없는 로컬 설치는 쿠키 없이도 관리자다.
        if request.method not in SAFE_METHODS and not same_origin(request):
            return JSONResponse({"detail": "다른 사이트에서 보낸 요청은 받지 않습니다."}, status_code=403)
        # 세션 확인은 SQLite 를 읽는다. 이벤트 루프에서 돌리면 스트리밍 답변 등 다른 요청이 그동안 멈춘다.
        who = await asyncio.to_thread(principal, request)
        request.state.principal = who
        if path not in PUBLIC_API_PATHS:
            if who is None:
                return JSONResponse({"detail": "로그인이 필요합니다."}, status_code=401)
            if who["role"] != "admin" and not user_may_call(path):
                return JSONResponse({"detail": "관리자만 쓸 수 있는 기능입니다."}, status_code=403)
    return await call_next(request)


def is_loopback(host: str) -> bool:
    return host in LOOPBACK_HOSTS


def check_bind(host: str) -> None:
    if not is_loopback(host) and auth_mode() == "open":
        sys.exit(f"{host} 로 열려면 관리자 계정(python accounts.py add <이름> --admin)을 만들거나 APP_API_TOKEN 을 "
                 "설정해야 합니다. 인증 없이 외부에 노출하지 않습니다.")


def resolve_output_root(value: str, data_dir: Path) -> Path:
    """수집 결과 경로를 data_dir 안으로 제한한다(.. 와 심볼릭 링크 우회 포함)."""
    base = data_dir.resolve()
    path = Path(value).expanduser()
    resolved = (path if path.is_absolute() else base.parent / path).resolve()
    if resolved != base and base not in resolved.parents:
        raise ValueError(f"output_root는 {base} 아래여야 합니다.")
    return resolved


def allowed_crawl_hosts() -> set[str]:
    """기관 레지스트리에서 켜진 기관의 도메인과 CRAWL_ALLOWED_HOSTS 로 추가한 호스트."""
    from agency_registry import crawl_hosts, load_registry
    return set(crawl_hosts(load_registry()))


def validate_start_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    allowed = allowed_crawl_hosts()
    if (parts.scheme != "https" or parts.username or parts.password or not host
            or not any(host == a or host.endswith("." + a) for a in allowed)):
        raise ValueError("start_url은 기관 레지스트리(config/agencies.json)에 켜진 기관의 https 주소여야 합니다.")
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

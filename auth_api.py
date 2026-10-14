"""로그인·로그아웃·내 정보·비밀번호 변경과, 관리자의 회원 관리 API."""
from __future__ import annotations

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

import accounts
import security

logger = logging.getLogger(__name__)
router = APIRouter()
LOGIN_FAILED = "이름 또는 비밀번호가 올바르지 않습니다."
TOO_MANY = "로그인 시도가 너무 많습니다. 잠시 뒤에 다시 시도하세요."


class LoginRequest(BaseModel):
    username: str = Field("", max_length=64)
    password: str = Field("", max_length=accounts.PASSWORD_MAX)
    token: str = Field("", max_length=512)   # 계정을 쓰지 않는 설치의 APP_API_TOKEN 로그인


class PasswordChange(BaseModel):
    current: str = Field(max_length=accounts.PASSWORD_MAX)
    new: str = Field(min_length=accounts.PASSWORD_MIN, max_length=accounts.PASSWORD_MAX)


class NewUser(BaseModel):
    username: str = Field(pattern=accounts.USERNAME_RE.pattern.replace("a-z", "A-Za-z"), max_length=32)
    password: str = Field(min_length=accounts.PASSWORD_MIN, max_length=accounts.PASSWORD_MAX)
    role: Literal["admin", "user"] = "user"


class UserChange(BaseModel):
    role: Literal["admin", "user"] | None = None
    active: bool | None = None
    password: str | None = Field(None, min_length=accounts.PASSWORD_MIN, max_length=accounts.PASSWORD_MAX)


async def _audit(request: Request, action: str, target: str = "", detail: str = "", actor: str | None = None) -> None:
    """감사 기록. 남기지 못해도 요청은 그대로 처리한다(서버 로그에는 남는다)."""
    who = getattr(request.state, "principal", None) or {}
    try:
        await asyncio.to_thread(accounts.store.audit, action, who.get("username", "") if actor is None else actor, target,
                                security.client_address(request), detail)
    except Exception:
        logger.exception("감사 기록 실패: %s", action)


def _secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https"


def _me(who: dict | None, request: Request | None = None) -> dict:
    mode = security.auth_mode()
    if mode == "open" and request is not None and not security.is_local_request(request):
        mode = "setup"   # 계정이 없는데 밖에서 열었다: 서버에서 첫 관리자를 만들어야 쓸 수 있다
    named = who if who and who["username"] else None
    return {"mode": mode, "auth_required": mode != "open",
            "user": {"username": named["username"], "role": named["role"]} if named else None}


@router.post("/api/auth/login")
async def login(req: LoginRequest, request: Request, response: Response):
    """맞으면 HttpOnly 쿠키를 심는다(<img>·다운로드 링크도 인증된다)."""
    address = security.client_address(request)
    if req.username:
        name = accounts.normalize_username(req.username)
        # 주소+이름으로 센다(이름만으로 세면 남이 일부러 틀려 주인을 잠글 수 있다). 주소 전체로도 한 번 더 센다.
        pair, anyone = f"{address}|{name}", f"{address}|*"
        # 둘 다 비밀번호를 확인하기 전에 센다(확인을 기다리는 사이 동시에 온 요청이 한도를 넘지 못하게).
        if not (accounts.throttle.allowed(anyone, accounts.LOGIN_CLIENT_LIMIT) and accounts.throttle.allowed(pair)):
            raise HTTPException(429, TOO_MANY)
        accounts.throttle.fail(pair)
        accounts.throttle.fail(anyone)
        user = await asyncio.to_thread(accounts.store.verify, name, req.password)
        if user is None:
            logger.warning("로그인 실패: %r (%s)", name[:32], address)
            await _audit(request, "login_failed", name[:32], actor="")
            raise HTTPException(401, LOGIN_FAILED)
        accounts.throttle.succeed(pair)
        accounts.throttle.undo(anyone)
        token = await asyncio.to_thread(accounts.store.open_session, user["id"])
        response.set_cookie(security.SESSION_COOKIE, token, httponly=True, samesite="strict", secure=_secure(request),
                            max_age=accounts.session_hours() * 3600)
        logger.info("로그인: %s", user["username"])
        await _audit(request, "login", user["username"], actor=user["username"])
        return {"ok": True, **_me(user)}
    if security.configured_token():
        if not accounts.throttle.attempt(f"{address}|token"):
            raise HTTPException(429, TOO_MANY)
        if not security.token_matches(req.token):
            raise HTTPException(401, "토큰이 올바르지 않습니다.")
        accounts.throttle.succeed(f"{address}|token")
        await _audit(request, "login", actor=security.TOKEN_ADMIN["username"])
        response.set_cookie(security.COOKIE_NAME, req.token, httponly=True, samesite="strict", secure=_secure(request),
                            max_age=86400 * 7)
        return {"ok": True, **_me(security.TOKEN_ADMIN)}
    if security.auth_mode() == "accounts":
        raise HTTPException(401, LOGIN_FAILED)
    return {"ok": True, **_me(None, request)}


@router.post("/api/auth/logout")
async def logout(request: Request, response: Response):
    who = request.state.principal or {}
    if who.get("id"):
        await _audit(request, "logout", who["username"])
    await asyncio.to_thread(accounts.store.close_session, request.cookies.get(security.SESSION_COOKIE, ""))
    response.delete_cookie(security.SESSION_COOKIE)
    response.delete_cookie(security.COOKIE_NAME)
    return {"ok": True}


@router.get("/api/auth/me")
async def me(request: Request):
    return _me(request.state.principal, request)


@router.post("/api/auth/password")
async def change_password(req: PasswordChange, request: Request):
    who = request.state.principal
    if not who.get("id"):
        raise HTTPException(400, "계정으로 로그인했을 때만 바꿀 수 있습니다.")
    if await asyncio.to_thread(accounts.store.verify, who["username"], req.current) is None:
        raise HTTPException(400, "지금 비밀번호가 올바르지 않습니다.")
    await asyncio.to_thread(accounts.store.set_password, who["id"], req.new, request.cookies.get(security.SESSION_COOKIE, ""))
    logger.info("비밀번호 변경: %s", who["username"])
    await _audit(request, "password_changed", who["username"])
    return {"ok": True}


# ---- 회원 관리(관리자 전용: security.USER_API_PATHS 에 없으므로 일반 유저는 403) ----

@router.get("/api/users")
async def list_users():
    return await asyncio.to_thread(accounts.store.users)


@router.get("/api/users/audit")
async def audit_log(limit: int = Query(200, ge=1, le=1000)):
    return await asyncio.to_thread(accounts.store.audit_log, limit)


@router.post("/api/users")
async def create_user(req: NewUser, request: Request):
    try:
        if req.role != "admin" and not await asyncio.to_thread(accounts.store.has_users):
            raise ValueError("첫 계정은 관리자여야 합니다.")
        user = await asyncio.to_thread(accounts.store.create, req.username, req.password, req.role)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    logger.info("계정 생성: %s (%s) by %s", user["username"], user["role"], request.state.principal["username"] or "-")
    await _audit(request, "user_created", user["username"], f"역할 {user['role']}" if user["role"] == "admin" else "")
    return user


def _not_self(user_id: str, request: Request, action: str) -> None:
    if user_id and user_id == request.state.principal.get("id"):
        raise HTTPException(400, f"자기 계정은 {action}할 수 없습니다. 다른 관리자에게 요청하세요.")


@router.patch("/api/users/{user_id}")
async def change_user(user_id: str, req: UserChange, request: Request):
    if req.role is not None or req.active is not None:
        _not_self(user_id, request, "역할을 바꾸거나 정지")
    try:
        user = await asyncio.to_thread(accounts.store.update, user_id, req.role, req.active)
        if user is None:
            raise HTTPException(404, "계정이 없습니다.")
        if req.password is not None:
            keep = request.cookies.get(security.SESSION_COOKIE, "") if user_id == request.state.principal.get("id") else ""
            await asyncio.to_thread(accounts.store.set_password, user_id, req.password, keep)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    logger.info("계정 변경: %s by %s", user["username"], request.state.principal["username"] or "-")
    changes = [f"역할 {req.role}" if req.role is not None else "", ("다시 사용" if req.active else "정지") if req.active is not None else "",
               "비밀번호 재설정" if req.password is not None else ""]
    await _audit(request, "user_changed", user["username"], ", ".join(c for c in changes if c))
    return user


@router.delete("/api/users/{user_id}")
async def delete_user(user_id: str, request: Request):
    _not_self(user_id, request, "삭제")
    target = await asyncio.to_thread(accounts.store.get, user_id)
    try:
        if not await asyncio.to_thread(accounts.store.delete, user_id):
            raise HTTPException(404, "계정이 없습니다.")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    logger.info("계정 삭제: %s by %s", user_id, request.state.principal["username"] or "-")
    await _audit(request, "user_deleted", target["username"] if target else user_id)
    return {"ok": True}

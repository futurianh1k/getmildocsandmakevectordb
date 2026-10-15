"""수집 예절: 허용 호스트, robots.txt 준수, 정체를 밝히는 User-Agent, 호스트별 요청 간격."""
from __future__ import annotations

import asyncio
import html
import os
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Mapping
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from protego import Protego

from agency_registry import MAX_DELAY, Agency, crawl_hosts, host_in, load_registry

DEFAULT_PRODUCT = "MndPolicyArchiveBot/1.0"
ROBOTS_TIMEOUT = 10.0
ROBOTS_MAX_BYTES = 512 * 1024
MAX_REDIRECTS = 5
FETCH_TIMEOUT_MS = 60_000
BROWSER_INTERNAL_SCHEMES = frozenset({"about", "blob", "data", "chrome-error"})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
RENDER_ASSETS = {"script": {"js", "mjs"}, "stylesheet": {"css"}, "font": {"woff", "woff2", "ttf", "otf", "eot"},
                 "image": {"png", "jpg", "jpeg", "gif", "webp", "svg", "ico", "bmp", "avif"}}

Fetch = Callable[[str, str], Awaitable[tuple[int, str]]]


class CrawlBlocked(Exception):
    """수집 정책이 접근을 막았다. 우회하지 않고 사유를 남긴다."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


def user_agent() -> str:
    """브라우저로 위장하지 않는다. CRAWL_CONTACT 로 연락처를 덧붙일 수 있다."""
    custom = os.getenv("CRAWL_USER_AGENT", "").strip()
    if custom:
        return custom
    contact = os.getenv("CRAWL_CONTACT", "").strip()
    return f"{DEFAULT_PRODUCT} (+{contact})" if contact else DEFAULT_PRODUCT


def _site(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


async def _fetch_robots(url: str, agent: str) -> tuple[int, str]:
    """리다이렉트는 같은 사이트 안(http→https, www 유무)에서만 따라간다. 다른 호스트로 넘기면 '확인 불가'로 본다."""
    async with httpx.AsyncClient(timeout=ROBOTS_TIMEOUT, follow_redirects=False, headers={"User-Agent": agent}) as http:
        for _ in range(MAX_REDIRECTS + 1):
            response = await http.get(url)
            location = response.headers.get("location")
            if response.status_code not in REDIRECT_STATUSES or not location:
                return response.status_code, response.text[:ROBOTS_MAX_BYTES]
            target = urljoin(url, location)
            if _site(target) != _site(url):
                break
            url = target
    return 599, ""


@dataclass(frozen=True)
class PathException:
    """기관 레지스트리의 경로 단위 robots.txt 예외(agency_registry.RobotsException)."""
    prefixes: tuple[str, ...]
    subresources: bool = False

    def covers(self, path: str) -> bool:
        """'/'로 끝나는 항목은 그 아래 전부, 아니면 정확히 그 경로만. '*'는 경로 한 마디(예: /bbs/mnd/*/*/download.do)."""
        return any(re.fullmatch(_path_pattern(p), path) for p in self.prefixes)


def _path_pattern(entry: str) -> str:
    pattern = "/".join("[^/]+" if part == "*" else re.escape(part) for part in entry.split("/"))
    return pattern + ".*" if entry.endswith("/") else pattern


class CrawlPolicy:
    """allowed_hosts 가 None 이면 호스트 제한 없이 robots.txt 만 본다(시험용). 운영은 build_policy 를 쓴다."""

    def __init__(self, user_agent: str, min_delay: float = 1.0, host_delays: Mapping[str, float] | None = None,
                 robots_exempt_hosts: frozenset[str] = frozenset(), allowed_hosts: frozenset[str] | None = None,
                 robots_path_exceptions: Mapping[str, tuple[PathException, ...]] | None = None,
                 fetch: Fetch = _fetch_robots, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.user_agent = user_agent
        self.min_delay = min_delay
        self.host_delays = dict(host_delays or {})
        self.robots_exempt_hosts = robots_exempt_hosts
        self.robots_path_exceptions = dict(robots_path_exceptions or {})
        self.allowed_hosts = allowed_hosts
        self._fetch, self._sleep, self._clock = fetch, sleep, clock
        self._robots: dict[str, Protego | None] = {}   # origin -> 규칙. None 은 '확인 불가라 전부 금지'
        self._robots_lock = asyncio.Lock()
        self._next_slot: dict[str, float] = {}

    async def _rules(self, origin: str) -> Protego | None:
        async with self._robots_lock:   # 같은 호스트의 robots.txt 를 동시에 여러 번 받지 않는다
            if origin not in self._robots:
                try:
                    status, text = await self._fetch(origin + "/robots.txt", self.user_agent)
                except Exception:  # 네트워크 오류 종류와 무관하게 '확인 불가'로 본다
                    status, text = 599, ""
                # RFC 9309: 404 같은 4xx 는 robots.txt 없음(허용). 5xx·접속 실패·429·다른 호스트로의 리다이렉트는 확인 불가(전부 금지).
                unavailable = 400 <= status < 500 and status != 429
                usable = status == 200 or unavailable
                self._robots[origin] = Protego.parse("" if unavailable else text) if usable else None
            return self._robots[origin]

    async def check(self, url: str, subresource: bool = False, *, resource_type: str = "", document_url: str = "") -> Decision:
        """하위 리소스 예외는 허용 화면의 정적 자산에만 적용한다. Fetch/XHR·문서는 대상 경로의 robots 검사를 받는다."""
        try:
            parts = urlsplit(url)
            host, port = (parts.hostname or "").lower(), parts.port
            parent = urlsplit(document_url)
        except ValueError:
            return Decision(False, f"주소를 해석할 수 없습니다: {url}")
        asset = (subresource and unquote(parts.path).rsplit(".", 1)[-1].lower() in RENDER_ASSETS.get(resource_type, set())
                 and parent.scheme in {"http", "https"})
        if parts.scheme in BROWSER_INTERNAL_SCHEMES:
            return Decision(True, "브라우저 내부 주소")
        if parts.scheme not in {"http", "https"} or not host:
            return Decision(False, f"http(s) 주소가 아닙니다: {url}")
        if self.allowed_hosts is not None and not host_in(host, self.allowed_hosts):
            if asset and host_in(parent.hostname or "", self.allowed_hosts):
                return Decision(True, "등록되지 않은 호스트의 하위 리소스")
            return Decision(False, f"{host} 는 기관 레지스트리에 켜진 호스트가 아닙니다.")
        if host_in(host, self.robots_exempt_hosts):
            return Decision(True, "기관 레지스트리에 기록된 robots.txt 예외")
        for domain, rules in self.robots_path_exceptions.items():
            if host_in(host, (domain,)):
                for rule in rules:
                    if rule.covers(parts.path or "/"):
                        return Decision(True, "운영자가 기록한 경로 단위 robots.txt 예외")
                    if (asset and rule.subresources and host_in((parent.hostname or "").lower(), (domain,))
                            and rule.covers(parent.path or "/")):
                        return Decision(True, "운영자가 기록한 예외 경로의 화면을 그리는 하위 리소스")
        rules = await self._rules(f"{parts.scheme}://{host}" + (f":{port}" if port else ""))
        if rules is None:
            return Decision(False, f"{host} 의 robots.txt 를 확인할 수 없어 수집하지 않습니다.")
        if not rules.can_fetch(url, self.user_agent):
            return Decision(False, f"{host} 의 robots.txt 가 허용하지 않는 경로입니다: {parts.path or '/'}")
        return Decision(True)

    def _bucket(self, host: str) -> str:
        """www·file 같은 하위 호스트가 기관 도메인 하나의 간격을 함께 쓰게 한다."""
        return max((d for d in self.host_delays if host_in(host, (d,))), key=len, default=host)

    def delay_for(self, host: str) -> float:
        floor = self.host_delays.get(self._bucket(host), 0.0)
        rules = next((r for origin, r in self._robots.items() if r and urlsplit(origin).hostname == host), None)
        requested = float(rules.crawl_delay(self.user_agent) or 0) if rules else 0.0
        return min(max(self.min_delay, floor, requested), MAX_DELAY)   # 비정상적으로 큰 Crawl-delay 로 멈추지 않게 한다

    async def throttle(self, url: str) -> None:
        """같은 기관으로 가는 요청 사이에 최소 간격을 둔다. 동시 호출은 각자 다음 순번을 받는다."""
        host = (urlsplit(url).hostname or "").lower()
        bucket = self._bucket(host)
        now = self._clock()
        slot = max(now, self._next_slot.get(bucket, now))
        self._next_slot[bucket] = slot + self.delay_for(host)   # await 전에 예약해 동시 호출이 같은 순번을 쓰지 않게 한다
        if slot > now:
            await self._sleep(slot - now)

    async def require(self, url: str) -> None:
        decision = await self.check(url)
        if not decision.allowed:
            raise CrawlBlocked(decision.reason)
        await self.throttle(url)


def build_policy(delay_sec: float, registry: tuple[Agency, ...] | None = None) -> CrawlPolicy:
    agencies = load_registry() if registry is None else registry
    return CrawlPolicy(
        user_agent=user_agent(), min_delay=delay_sec,
        host_delays={d: a.min_delay_sec for a in agencies for d in a.domains},
        robots_exempt_hosts=frozenset(d for a in agencies if a.robots == "ignore" for d in a.domains),
        robots_path_exceptions={d: tuple(PathException(r.paths, r.subresources) for r in a.robots_exceptions)
                                for a in agencies if a.robots_exceptions for d in a.domains},
        allowed_hosts=crawl_hosts(agencies))


async def get_checked(request_context, url: str, policy: CrawlPolicy, **kwargs):
    """Playwright APIRequestContext.get 의 정책 적용판. 리다이렉트를 직접 따라가며 매 단계 주소를 검사한다."""
    for _ in range(MAX_REDIRECTS + 1):
        await policy.require(url)
        response = await request_context.get(url, max_redirects=0, **kwargs)
        location = response.headers.get("location")
        if response.status not in REDIRECT_STATUSES or not location:
            return response
        url = urljoin(url, location)
    raise CrawlBlocked(f"리다이렉트가 {MAX_REDIRECTS}회를 넘었습니다: {url}")


def route_handler(policy: CrawlPolicy, on_blocked: Callable[[str], None]):
    """Playwright context.route 용.

    - 모든 요청: 등록된 호스트면 robots.txt 를 적용한다.
    - 문서 이동(다운로드 포함): 호스트 허용 목록과 요청 간격도 적용한다.
    - 리다이렉트: 브라우저가 따라가는 리다이렉트는 다시 가로챌 수 없다. 그래서 응답을 직접 받아(max_redirects=0)
      3xx 면 목적지를 검사하고, 통과하면 그 주소로 가는 새 이동(meta refresh)으로 바꿔 다음 단계도 이 처리기를 거치게 한다.
    - 처리 중 오류가 나면 요청을 끊는다(통과시키지 않는다).
    """
    async def refuse(route, message: str) -> None:
        on_blocked(message)
        try:
            await route.abort("blockedbyclient")
        except Exception:  # 페이지가 이미 닫힌 경우
            pass

    async def subresource(route, request, document_url: str) -> None:
        # continue_ 는 브라우저의 리다이렉트를 재검사하지 않는다. 자산의 목적지도 매 단계 확인한다.
        url = request.url
        for _ in range(MAX_REDIRECTS + 1):
            response = await route.fetch(url=url, max_redirects=0, timeout=FETCH_TIMEOUT_MS)
            location = response.headers.get("location")
            if response.status not in REDIRECT_STATUSES or not location:
                await route.fulfill(response=response)
                return
            target = urljoin(url, location)
            onward = await policy.check(target, subresource=True, resource_type=request.resource_type, document_url=document_url)
            if not onward.allowed:
                await refuse(route, f"하위 리소스 리다이렉트 목적지 차단: {onward.reason} ({target})")
                return
            if request.method not in {"GET", "HEAD"}:
                await refuse(route, f"하위 리소스의 본문을 동반한 리다이렉트는 지원하지 않습니다 ({target})")
                return
            url = target
        await refuse(route, f"하위 리소스 리다이렉트가 {MAX_REDIRECTS}회를 넘었습니다 ({url})")

    async def handle(route, request) -> None:
        try:
            navigation = request.is_navigation_request()
            frame = request.frame
            decision = await policy.check(request.url, subresource=not navigation, resource_type=request.resource_type,
                                          document_url=frame.url if frame else "")
            if not decision.allowed:
                await refuse(route, f"{decision.reason} ({request.url})")
                return
            if not navigation:
                await subresource(route, request, frame.url if frame else "")
                return
            await policy.throttle(request.url)
            response = await route.fetch(max_redirects=0, timeout=FETCH_TIMEOUT_MS)
            location = response.headers.get("location")
            if response.status not in REDIRECT_STATUSES or not location:
                await route.fulfill(response=response)
                return
            target = urljoin(request.url, location)
            onward = await policy.check(target)
            if not onward.allowed:
                await refuse(route, f"리다이렉트 목적지 차단: {onward.reason} ({target})")
            elif response.status in {307, 308} and request.method not in {"GET", "HEAD"}:
                await refuse(route, f"본문을 유지하는 리다이렉트는 지원하지 않습니다 ({target})")
            else:
                await route.fulfill(status=200, content_type="text/html; charset=utf-8",
                                    body=f'<meta http-equiv="refresh" content="0;url={html.escape(target, quote=True)}">')
        except Exception as exc:
            await refuse(route, f"수집 정책 처리 오류로 요청을 중단했습니다: {exc!r} ({request.url})")
    return handle

"""수집 정책: robots.txt 준수, 정직한 User-Agent, 호스트별 속도 제한."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import crawl_policy as cp

MND_ROBOTS = "User-agent:*\nDisallow: /\nAllow: /$\nAllow: /mnd/index.do\n"


def make(robots=None, status=200, **kwargs):
    calls, sleeps, now = [], [], [0.0]

    async def fetch(url, user_agent):
        calls.append((url, user_agent))
        if isinstance(robots, Exception):
            raise robots
        return status, robots or ""

    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    policy = cp.CrawlPolicy(user_agent="TestBot/1.0", fetch=fetch, sleep=sleep, clock=lambda: now[0], **kwargs)
    return policy, calls, sleeps, now


def run(coro):
    return asyncio.run(coro)


def test_user_agent_is_honest_and_configurable(monkeypatch):
    monkeypatch.delenv("CRAWL_USER_AGENT", raising=False)
    monkeypatch.delenv("CRAWL_CONTACT", raising=False)
    assert cp.user_agent() == cp.DEFAULT_PRODUCT and "Mozilla" not in cp.user_agent()
    monkeypatch.setenv("CRAWL_CONTACT", "ops@example.org")
    assert cp.user_agent() == f"{cp.DEFAULT_PRODUCT} (+ops@example.org)"
    monkeypatch.setenv("CRAWL_USER_AGENT", "CustomBot/2.0")
    assert cp.user_agent() == "CustomBot/2.0"


def test_robots_disallow_blocks_and_explains():
    policy, calls, _, _ = make(MND_ROBOTS)
    blocked = run(policy.check("https://www.mnd.go.kr/mnd/173/subview.do"))
    assert not blocked.allowed and "robots.txt" in blocked.reason
    assert run(policy.check("https://www.mnd.go.kr/mnd/index.do")).allowed
    assert run(policy.check("https://www.mnd.go.kr/")).allowed
    assert calls == [("https://www.mnd.go.kr/robots.txt", "TestBot/1.0")]  # 호스트당 한 번만 받는다


def test_robots_fetched_per_origin():
    policy, calls, _, _ = make("")
    run(policy.check("https://a.example/x"))
    run(policy.check("https://b.example/x"))
    run(policy.check("http://a.example/x"))
    assert [c[0] for c in calls] == ["https://a.example/robots.txt", "https://b.example/robots.txt", "http://a.example/robots.txt"]


def test_missing_robots_allows_but_server_error_blocks():
    assert run(make(status=404)[0].check("https://a.example/x")).allowed
    assert run(make(status=403)[0].check("https://a.example/x")).allowed
    assert not run(make(status=503)[0].check("https://a.example/x")).allowed
    assert not run(make(robots=OSError("down"))[0].check("https://a.example/x")).allowed


def test_non_http_urls_are_blocked():
    policy, calls, _, _ = make("")
    for url in ["file:///etc/passwd", "ftp://a.example/x", "javascript:alert(1)", ""]:
        assert not run(policy.check(url)).allowed
    assert calls == []


def test_browser_internal_urls_pass_without_robots():
    policy, calls, _, _ = make(MND_ROBOTS)
    assert run(policy.check("about:blank")).allowed
    assert calls == []


def test_recorded_exception_skips_robots_for_that_host_only():
    policy, calls, _, _ = make(MND_ROBOTS, robots_exempt_hosts=frozenset({"mnd.go.kr"}))
    decision = run(policy.check("https://www.mnd.go.kr/mnd/173/subview.do"))
    assert decision.allowed and "예외" in decision.reason
    assert not run(policy.check("https://www.other.example/x")).allowed
    assert [c[0] for c in calls] == ["https://www.other.example/robots.txt"]


def test_throttle_spaces_requests_per_host():
    policy, _, sleeps, now = make("", min_delay=2.0)
    run(policy.throttle("https://a.example/1"))
    run(policy.throttle("https://a.example/2"))
    assert sleeps == [2.0]
    run(policy.throttle("https://b.example/1"))      # 다른 호스트는 기다리지 않는다
    assert sleeps == [2.0]
    now[0] += 5
    run(policy.throttle("https://a.example/3"))      # 이미 충분히 지났다
    assert sleeps == [2.0]


def test_throttle_honours_robots_crawl_delay_and_host_floor():
    policy, _, sleeps, _ = make("User-agent: *\nCrawl-delay: 7\n", min_delay=1.0)
    run(policy.check("https://a.example/x"))
    run(policy.throttle("https://a.example/1"))
    run(policy.throttle("https://a.example/2"))
    assert sleeps == [7.0]
    policy, _, sleeps, _ = make("", min_delay=1.0, host_delays={"mnd.go.kr": 3.0})
    run(policy.throttle("https://www.mnd.go.kr/1"))
    run(policy.throttle("https://www.mnd.go.kr/2"))
    assert sleeps == [3.0]


def test_concurrent_throttle_calls_do_not_share_a_slot():
    sleeps = []

    async def sleep(seconds):   # 시계를 움직이지 않고 실행권을 넘긴다: 세 요청이 같은 순간에 도착해 서로 끼어드는 상황
        sleeps.append(seconds)
        await asyncio.sleep(0)

    policy = cp.CrawlPolicy(user_agent="TestBot/1.0", min_delay=1.0, sleep=sleep, clock=lambda: 0.0)

    async def burst():
        await asyncio.gather(*(policy.throttle("https://a.example/x") for _ in range(3)))

    run(burst())
    assert sorted(sleeps) == [1.0, 2.0]


class FakeResponse:
    def __init__(self, status=200, headers=None):
        self.status, self.headers = status, headers or {}


class FakeRequest:
    def __init__(self, url, navigation=True, method="GET", resource_type="script", document_url="https://www.mnd.go.kr/mnd/74/subview.do"):
        self.url, self._navigation, self.method = url, navigation, method
        self.resource_type, self.frame = resource_type, SimpleNamespace(url=document_url)

    def is_navigation_request(self):
        return self._navigation


class FakeRoute:
    def __init__(self, response=None, fetch_error=None):
        self.action, self.fetch_kwargs = None, None
        self._response, self._fetch_error = response or FakeResponse(), fetch_error

    async def abort(self, code="failed"):
        self.action = ("abort", code)

    async def continue_(self):
        self.action = ("continue",)

    async def fetch(self, **kwargs):
        self.fetch_kwargs = kwargs
        if self._fetch_error:
            raise self._fetch_error
        return self._response

    async def fulfill(self, response=None, **kwargs):
        self.action = ("fulfill", response if response is not None else kwargs)


def drive(policy, url, navigation=True, response=None, fetch_error=None, method="GET", **request_options):
    blocked = []
    route = FakeRoute(response, fetch_error)
    run(cp.route_handler(policy, blocked.append)(route, FakeRequest(url, navigation, method, **request_options)))
    return route, blocked


def test_route_handler_aborts_disallowed_navigation_and_reports():
    policy, _, sleeps, _ = make(MND_ROBOTS, min_delay=1.0)
    route, blocked = drive(policy, "https://www.mnd.go.kr/mnd/173/subview.do")
    assert route.action == ("abort", "blockedbyclient") and "subview.do" in blocked[0]
    assert route.fetch_kwargs is None                      # 막힌 주소로는 요청을 보내지 않는다
    route, blocked = drive(policy, "https://www.mnd.go.kr/mnd/index.do")
    assert route.action[0] == "fulfill" and not blocked
    assert route.fetch_kwargs["max_redirects"] == 0        # 리다이렉트를 브라우저가 몰래 따라가지 못하게 한다
    drive(policy, "https://www.mnd.go.kr/mnd/index.do")
    assert sleeps == [1.0]                                 # 문서 이동 사이에만 간격을 둔다


def test_route_handler_applies_robots_to_subresources_of_registered_hosts_without_delay():
    policy, calls, sleeps, _ = make(MND_ROBOTS, min_delay=1.0, allowed_hosts=frozenset({"mnd.go.kr"}))
    route, blocked = drive(policy, "https://www.mnd.go.kr/static/app.css", navigation=False)
    assert route.action == ("abort", "blockedbyclient") and blocked
    # 등록되지 않은 호스트의 스크립트·글꼴은 통과시키되, 그 호스트의 robots.txt 를 받으러 가지 않는다
    route, blocked = drive(policy, "https://cdn.example/jquery.js", navigation=False)
    assert route.action[0] == "fulfill" and not blocked
    assert [c[0] for c in calls] == ["https://www.mnd.go.kr/robots.txt"] and sleeps == []


def test_navigation_to_unregistered_host_is_blocked_without_touching_it():
    policy, calls, _, _ = make("", allowed_hosts=frozenset({"mnd.go.kr"}))
    for url in ["https://other.example/x.pdf", "http://169.254.169.254/latest/meta-data", "https://mnd.go.kr.evil.example/"]:
        route, blocked = drive(policy, url)
        assert route.action == ("abort", "blockedbyclient") and "레지스트리" in blocked[0]
    assert calls == []


def test_redirect_to_disallowed_path_is_stopped_before_the_browser_follows():
    policy, _, _, _ = make("User-agent: *\nDisallow: /secret\n")
    route, blocked = drive(policy, "https://a.example/go", response=FakeResponse(302, {"location": "/secret/page"}))
    assert route.action == ("abort", "blockedbyclient")
    assert "리다이렉트" in blocked[0] and "/secret/page" in blocked[0]


def test_redirect_to_other_host_is_stopped():
    policy, _, _, _ = make("", allowed_hosts=frozenset({"a.example"}))
    route, blocked = drive(policy, "https://a.example/go", response=FakeResponse(301, {"location": "https://evil.example/x"}))
    assert route.action == ("abort", "blockedbyclient") and blocked


def test_allowed_redirect_becomes_a_new_navigation_that_is_checked_again():
    policy, _, _, _ = make("")
    route, blocked = drive(policy, "https://a.example/go", response=FakeResponse(302, {"location": '/next?a=1&b="x"'}))
    kind, payload = route.action
    assert kind == "fulfill" and payload["status"] == 200 and not blocked
    assert 'url=https://a.example/next?a=1&amp;b=&quot;x&quot;"' in payload["body"]


def test_body_preserving_redirect_of_post_is_refused():
    policy, _, _, _ = make("")
    route, blocked = drive(policy, "https://a.example/form", method="POST", response=FakeResponse(307, {"location": "/next"}))
    assert route.action == ("abort", "blockedbyclient") and blocked


def test_route_handler_fails_closed_on_errors():
    policy, _, _, _ = make("")
    route, blocked = drive(policy, "https://a.example/x", fetch_error=RuntimeError("boom"))
    assert route.action == ("abort", "blockedbyclient") and "boom" in blocked[0]
    route, blocked = drive(policy, "https://[bad/x")           # 해석할 수 없는 주소
    assert route.action == ("abort", "blockedbyclient") and blocked


class FakeRequestContext:
    def __init__(self, responses):
        self.responses, self.calls = responses, []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses[url]


def test_get_checked_follows_redirects_one_checked_hop_at_a_time():
    policy, _, sleeps, _ = make("User-agent: *\nDisallow: /secret\n", min_delay=1.0)
    ctx = FakeRequestContext({"https://a.example/f": FakeResponse(302, {"location": "/g"}),
                              "https://a.example/g": FakeResponse(200)})
    response = run(cp.get_checked(ctx, "https://a.example/f", policy, timeout=5))
    assert response.status == 200
    assert [(u, k["max_redirects"], k["timeout"]) for u, k in ctx.calls] == [("https://a.example/f", 0, 5), ("https://a.example/g", 0, 5)]
    assert sleeps == [1.0]                                    # 리다이렉트 단계에도 간격을 둔다


def test_get_checked_refuses_redirect_to_disallowed_path_and_loops():
    policy, _, _, _ = make("User-agent: *\nDisallow: /secret\n", min_delay=0.0)
    ctx = FakeRequestContext({"https://a.example/f": FakeResponse(302, {"location": "/secret/a.pdf"})})
    with pytest.raises(cp.CrawlBlocked):
        run(cp.get_checked(ctx, "https://a.example/f", policy))
    assert [u for u, _ in ctx.calls] == ["https://a.example/f"]   # 금지된 목적지는 요청하지 않는다
    loop = FakeRequestContext({"https://a.example/l": FakeResponse(302, {"location": "/l"})})
    with pytest.raises(cp.CrawlBlocked):
        run(cp.get_checked(loop, "https://a.example/l", policy))
    assert len(loop.calls) == cp.MAX_REDIRECTS + 1


def test_rate_limited_robots_is_treated_as_unreachable():
    assert not run(make(status=429)[0].check("https://a.example/x")).allowed


def test_subdomains_share_the_agency_slot_and_absurd_crawl_delay_is_capped():
    policy, _, sleeps, _ = make("", min_delay=1.0, host_delays={"mnd.go.kr": 3.0})
    run(policy.throttle("https://www.mnd.go.kr/1"))
    run(policy.throttle("https://file.mnd.go.kr/2"))
    assert sleeps == [3.0]
    policy, _, _, _ = make("User-agent: *\nCrawl-delay: 99999\n")
    run(policy.check("https://a.example/x"))
    assert policy.delay_for("a.example") == cp.MAX_DELAY


def test_robots_fetched_once_under_concurrency():
    calls = []

    async def fetch(url, agent):
        calls.append(url)
        await asyncio.sleep(0)
        return 200, ""

    policy = cp.CrawlPolicy(user_agent="TestBot/1.0", fetch=fetch)

    async def burst():
        await asyncio.gather(*(policy.check(f"https://a.example/{i}") for i in range(5)))

    run(burst())
    assert calls == ["https://a.example/robots.txt"]


def test_build_policy_uses_registry(tmp_path, monkeypatch):
    import json
    import agency_registry as reg
    path = tmp_path / "agencies.json"
    path.write_text(json.dumps({"version": 1, "agencies": [{
        "id": "mnd", "name": "국방부", "branch": "공통", "org_type": "ministry", "domains": ["mnd.go.kr"],
        "enabled": True, "verified_at": "2026-10-11", "min_delay_sec": 4.0, "sources": []}]}), encoding="utf-8")
    policy = cp.build_policy(delay_sec=1.2, registry=reg.load_registry(path))
    assert policy.delay_for("www.mnd.go.kr") == 4.0 and policy.delay_for("localhost") == 1.2
    assert policy.robots_exempt_hosts == frozenset() and policy.allowed_hosts == frozenset({"mnd.go.kr"})
    monkeypatch.setenv("CRAWL_ALLOWED_HOSTS", "127.0.0.1")
    assert cp.build_policy(1.0, registry=()).allowed_hosts == frozenset({"127.0.0.1"})


def test_a_recorded_path_exception_opens_only_those_paths():
    exceptions = {"mnd.go.kr": (cp.PathException(("/mnd/74/subview.do", "/bbs/mnd/2/"), subresources=True),)}
    policy, calls, _, _ = make(MND_ROBOTS, robots_path_exceptions=exceptions, allowed_hosts=frozenset({"mnd.go.kr"}))
    assert run(policy.check("https://www.mnd.go.kr/mnd/74/subview.do?enc=abc")).allowed
    assert run(policy.check("https://www.mnd.go.kr/bbs/mnd/2/123/artclView.do")).allowed
    assert "운영자" in run(policy.check("https://www.mnd.go.kr/bbs/mnd/2/artclList.do")).reason
    assert not run(policy.check("https://www.mnd.go.kr/mnd/173/subview.do")).allowed          # 다른 게시판은 그대로 금지
    assert not run(policy.check("https://www.mnd.go.kr/bbs/mnd/20/artclList.do")).allowed     # 경로 앞부분만 같은 것은 아니다
    assert run(policy.check("https://www.mnd.go.kr/_res/mnd/js/common.js", subresource=True, resource_type="script",
                            document_url="https://www.mnd.go.kr/mnd/74/subview.do")).allowed
    assert not run(policy.check("https://www.mnd.go.kr/_res/mnd/js/common.js")).allowed       # 직접 이동·다운로드는 아니다


def test_a_wildcard_opens_one_path_segment_only():
    exceptions = {"mnd.go.kr": (cp.PathException(("/bbs/mnd/*/*/download.do",)),)}
    policy, _, _, _ = make(MND_ROBOTS, robots_path_exceptions=exceptions, allowed_hosts=frozenset({"mnd.go.kr"}))
    assert run(policy.check("https://www.mnd.go.kr/bbs/mnd/29525/I_12881795/download.do")).allowed
    assert not run(policy.check("https://www.mnd.go.kr/bbs/mnd/29525/I_12881795/artclView.do")).allowed
    assert not run(policy.check("https://www.mnd.go.kr/bbs/mnd/29525/a/b/download.do")).allowed


def test_build_policy_passes_path_exceptions_from_the_registry(tmp_path):
    import json
    import agency_registry as reg
    path = tmp_path / "agencies.json"
    path.write_text(json.dumps({"version": 1, "agencies": [{
        "id": "mnd", "name": "국방부", "branch": "공통", "org_type": "ministry", "domains": ["mnd.go.kr"],
        "enabled": True, "verified_at": "2026-10-11", "min_delay_sec": 5.0, "sources": [],
        "robots_exceptions": [{"paths": ["/bbs/mnd/2/"], "basis": "운영자 결정", "decided_by": "admin", "decided_at": "2026-10-14"}]}]}),
        encoding="utf-8")
    policy = cp.build_policy(delay_sec=1.2, registry=reg.load_registry(path))
    assert policy.robots_path_exceptions["mnd.go.kr"][0].prefixes == ("/bbs/mnd/2/",)
    assert policy.delay_for("www.mnd.go.kr") == 5.0


@pytest.mark.parametrize("kind", ["fetch", "xhr", "image", "script"])
def test_path_exceptions_do_not_open_an_unapproved_board_as_a_subresource(kind):
    exceptions = {"mnd.go.kr": (cp.PathException(("/mnd/74/subview.do",), subresources=True),)}
    policy, _, _, _ = make(MND_ROBOTS, robots_path_exceptions=exceptions, allowed_hosts=frozenset({"mnd.go.kr"}))
    route, blocked = drive(policy, "https://www.mnd.go.kr/mnd/173/subview.do", navigation=False,
                           resource_type=kind, document_url="https://www.mnd.go.kr/mnd/74/subview.do")
    assert route.action == ("abort", "blockedbyclient") and blocked


@pytest.mark.parametrize("parent", ["", "https://evil.example/mnd/74/subview.do", "https://www.mnd.go.kr/mnd/173/subview.do"])
def test_asset_exceptions_require_an_approved_initiating_document(parent):
    exceptions = {"mnd.go.kr": (cp.PathException(("/mnd/74/subview.do",), subresources=True),)}
    policy, _, _, _ = make(MND_ROBOTS, robots_path_exceptions=exceptions, allowed_hosts=frozenset({"mnd.go.kr"}))
    assert not run(policy.check("https://www.mnd.go.kr/common.js", subresource=True, resource_type="script", document_url=parent)).allowed


def test_route_passes_allowed_static_assets_but_not_cdn_fetch():
    exceptions = {"mnd.go.kr": (cp.PathException(("/mnd/74/subview.do",), subresources=True),)}
    policy, _, _, _ = make(MND_ROBOTS, robots_path_exceptions=exceptions, allowed_hosts=frozenset({"mnd.go.kr"}))
    for url, kind in [("https://www.mnd.go.kr/common.js", "script"), ("https://www.mnd.go.kr/style.css", "stylesheet"),
                       ("https://www.mnd.go.kr/logo.png", "image"), ("https://cdn.example/font.woff2", "font")]:
        route, blocked = drive(policy, url, navigation=False, resource_type=kind)
        assert route.action[0] == "fulfill" and not blocked
    route, blocked = drive(policy, "https://cdn.example/data.js", navigation=False, resource_type="fetch")
    assert route.action == ("abort", "blockedbyclient") and blocked


def test_asset_redirects_cannot_fetch_unapproved_documents_or_loop():
    exceptions = {"mnd.go.kr": (cp.PathException(("/mnd/74/subview.do",), subresources=True),)}
    policy, _, _, _ = make(MND_ROBOTS, robots_path_exceptions=exceptions, allowed_hosts=frozenset({"mnd.go.kr"}))
    route, blocked = drive(policy, "https://www.mnd.go.kr/common.js", navigation=False,
                           response=FakeResponse(302, {"location": "/mnd/173/subview.do"}))
    assert route.action == ("abort", "blockedbyclient") and "리다이렉트" in blocked[0]
    assert route.fetch_kwargs["url"] == "https://www.mnd.go.kr/common.js"
    route, blocked = drive(policy, "https://www.mnd.go.kr/common.js", navigation=False,
                           response=FakeResponse(302, {"location": "/common.js"}))
    assert route.action == ("abort", "blockedbyclient") and "넘었습니다" in blocked[0]

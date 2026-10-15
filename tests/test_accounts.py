"""로그인과 회원 관리: 계정 저장, 세션, 역할별 접근(관리자는 전부, 일반 유저는 질의응답만), 회원 관리 API."""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import accounts
import app as app_mod
import security
from accounts import AccountStore, LoginThrottle
from test_report_answer import StubEngine, stub  # noqa: F401  (stub 은 fixture)

PASSWORD = "correct horse battery"


@pytest.fixture
def store(tmp_path):
    return AccountStore(tmp_path / "u.db")


# ---- 계정 저장소 ----------------------------------------------------------

def test_passwords_are_stored_only_as_salted_hashes(store):
    a, b = store.create("Admin", PASSWORD, "admin"), store.create("user1", PASSWORD)
    assert (a["username"], a["role"], a["active"]) == ("admin", "admin", True) and b["role"] == "user"
    assert "password" not in json.dumps(a)
    with sqlite3.connect(store.path) as db:
        hashes = [r[0] for r in db.execute("SELECT password_hash FROM users")]
    assert all(h.startswith("scrypt$") and PASSWORD not in h for h in hashes) and hashes[0] != hashes[1]   # 소금이 다르다
    assert store.verify("ADMIN", PASSWORD)["id"] == a["id"]            # 이름은 대소문자를 가리지 않는다
    assert store.verify("admin", "wrong password") is None and store.verify("nobody", PASSWORD) is None


@pytest.mark.parametrize("username,password", [("ab", PASSWORD), ("has space", PASSWORD), ("한글이름", PASSWORD), ("ok.name", "short")])
def test_invalid_usernames_and_weak_passwords_are_rejected(store, username, password):
    with pytest.raises(ValueError):
        store.create(username, password)


def test_duplicate_username_is_rejected(store):
    store.create("user1", PASSWORD)
    with pytest.raises(ValueError):
        store.create("USER1", PASSWORD)


def test_sessions_expire_and_end_with_logout_deactivation_or_password_change(store, monkeypatch):
    user = store.create("user1", PASSWORD)
    token = store.open_session(user["id"])
    assert store.session_user(token)["username"] == "user1" and store.session_user("forged") is None and store.session_user("") is None
    with sqlite3.connect(store.path) as db:
        assert token not in [r[0] for r in db.execute("SELECT token_hash FROM sessions")]     # 토큰 원문은 저장하지 않는다
    store.close_session(token)
    assert store.session_user(token) is None
    kept, other = store.open_session(user["id"]), store.open_session(user["id"])
    store.set_password(user["id"], PASSWORD + "!", keep_session=kept)
    assert store.session_user(kept) and store.session_user(other) is None and store.verify("user1", PASSWORD + "!")
    store.update(user["id"], active=False)
    assert store.session_user(kept) is None and store.verify("user1", PASSWORD + "!") is None
    store.update(user["id"], active=True)
    expired = store.open_session(user["id"])
    monkeypatch.setattr(accounts, "_now", lambda: accounts.datetime.now(accounts.timezone.utc) + accounts.timedelta(hours=accounts.session_hours() + 1))
    assert store.session_user(expired) is None


def test_the_last_active_admin_cannot_be_removed_demoted_or_disabled(store):
    admin, second = store.create("admin", PASSWORD, "admin"), store.create("second", PASSWORD, "admin")
    store.update(second["id"], role="user")
    for change in ({"role": "user"}, {"active": False}):
        with pytest.raises(ValueError):
            store.update(admin["id"], **change)
    with pytest.raises(ValueError):
        store.delete(admin["id"])
    assert store.delete(second["id"]) is True and [u["username"] for u in store.users()] == ["admin"]


def test_repeated_failures_lock_the_account_for_a_while():
    clock = [0.0]
    throttle = LoginThrottle(limit=3, window=60, clock=lambda: clock[0])
    for _ in range(3):
        assert throttle.allowed("user1") and throttle.fail("user1") is None
    assert not throttle.allowed("user1") and throttle.allowed("other")
    clock[0] = 61
    assert throttle.allowed("user1")
    throttle.fail("user1"); throttle.succeed("user1")
    assert throttle.allowed("user1")


# ---- 접근 권한 ------------------------------------------------------------

@pytest.fixture
def site(stub, isolated_accounts, monkeypatch):
    """관리자 1명, 일반 유저 1명이 있는 서비스. login(name) 은 로그인한 클라이언트를 돌려준다."""
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    isolated_accounts.create("admin", PASSWORD, "admin")
    isolated_accounts.create("user1", PASSWORD)
    engine = StubEngine()
    stub(engine)

    def login(name=None):
        client = TestClient(app_mod.app)
        if name:
            assert client.post("/api/auth/login", json={"username": name, "password": PASSWORD}).status_code == 200
        return client

    login.engine = engine
    return login


def test_without_accounts_the_service_stays_open_as_before(stub):
    client = stub(StubEngine())
    assert client.get("/api/jobs").status_code == 200
    assert client.get("/api/auth/me").json() == {"mode": "open", "auth_required": False, "user": None}


def test_once_an_account_exists_everything_needs_a_login(site):
    anonymous = site()
    assert anonymous.get("/api/auth/me").json() == {"mode": "accounts", "auth_required": True, "user": None}
    for method, path in (("get", "/api/jobs"), ("get", "/api/rag/status"), ("post", "/api/ask"), ("get", "/api/history"),
                         ("get", "/api/users"), ("get", "/api/figures/" + "a" * 20)):
        assert getattr(anonymous, method)(path).status_code == 401, path
    assert anonymous.get("/").status_code == 200 and anonymous.get("/health").status_code == 200


def test_login_sets_a_strict_httponly_session_cookie_and_logout_ends_it(site):
    client = site()
    assert client.post("/api/auth/login", json={"username": "user1", "password": "wrong password"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "nobody", "password": PASSWORD}).status_code == 401
    r = client.post("/api/auth/login", json={"username": "User1", "password": PASSWORD})
    cookie = r.headers["set-cookie"].lower()
    assert r.json()["user"] == {"username": "user1", "role": "user"} and "httponly" in cookie and "samesite=strict" in cookie
    assert PASSWORD not in r.text and client.get("/api/auth/me").json()["user"]["username"] == "user1"
    assert client.post("/api/auth/logout").status_code == 200 and client.post("/api/ask", json={"question": "병력 규모는?"}).status_code == 401


def test_normal_user_can_only_use_question_answering(site):
    user = site("user1")
    assert user.post("/api/ask", json={"question": "병력 규모는?"}).status_code == 200
    assert user.post("/api/ask/stream", json={"question": "병력 규모는?"}).status_code == 200
    assert user.get("/api/rag/status").status_code != 403 and user.get("/api/figures/" + "a" * 20).status_code == 404
    forbidden = [("get", "/api/jobs"), ("post", "/api/jobs/start"), ("get", "/api/models"), ("put", "/api/models/settings"),
                 ("post", "/api/models/index"), ("post", "/api/ocr/start"), ("get", "/api/vector/versions"), ("get", "/api/rag/settings"),
                 ("put", "/api/rag/settings"), ("get", "/api/history"), ("get", "/api/history/export"), ("get", "/api/history/stats"),
                 ("get", "/api/eval/cases"), ("post", "/api/eval/runs"), ("get", "/api/users"), ("post", "/api/users"),
                 ("get", "/api/system/status"), ("post", "/api/llm/test"), ("get", "/api/some/future/endpoint")]
    for method, path in forbidden:
        assert getattr(user, method)(path).status_code == 403, path      # 새로 생기는 API 도 기본은 관리자 전용


@pytest.mark.parametrize("endpoint", ["/api/ask", "/api/ask/stream"])
def test_withheld_drafts_are_only_available_in_admin_history(site, monkeypatch, endpoint):
    import ai_transport
    import ask_api
    import rag_answer
    from test_report_answer import engine, frames, runtime
    user, admin = site("user1"), site("admin")
    draft = "PRIVATE_UNCITED_DRAFT"
    monkeypatch.setattr(ask_api, "_ask_runtime", lambda style: (engine(), runtime(k=6)))
    monkeypatch.setattr(ai_transport, "chat", lambda *a, **k: {"choices": [{"message": {"content": draft}}]})
    monkeypatch.setattr(ai_transport, "chat_stream", lambda *a, **k: iter([draft]))
    response = user.post(endpoint, json={"question": "병력 규모는?"})
    assert response.status_code == 200 and draft not in response.text
    result = response.json() if endpoint == "/api/ask" else frames(response.text)[-1][1]
    assert result["answer"] == rag_answer.NOT_FOUND and "withheld" not in result
    turn_id = result["history_id"]
    assert admin.get(f"/api/history/{turn_id}").json()["withheld"] == draft
    assert "withheld" not in user.get(f"/api/my/history/{turn_id}").json()


def test_admin_can_use_everything(site):
    admin = site("admin")
    for path in ("/api/jobs", "/api/history", "/api/eval/cases", "/api/users", "/api/rag/settings"):
        assert admin.get(path).status_code == 200, path
    assert admin.post("/api/ask", json={"question": "병력 규모는?"}).status_code == 200


def test_answers_remember_who_asked_and_users_rate_only_their_own(site, isolated_chat_history):
    user, admin = site("user1"), site("admin")
    mine = user.post("/api/ask", json={"question": "병력 규모는?"}).json()["history_id"]
    theirs = admin.post("/api/ask", json={"question": "국방비는?"}).json()["history_id"]
    assert isolated_chat_history.get(mine)["username"] == "user1" and isolated_chat_history.get(theirs)["username"] == "admin"
    rated = user.put(f"/api/history/{mine}/feedback", json={"rating": "up"})
    assert rated.status_code == 200 and rated.json() == {"id": mine, "rating": 1}           # 기록 전체는 돌려주지 않는다
    assert user.put(f"/api/history/{theirs}/feedback", json={"rating": "down"}).status_code == 404
    assert user.get(f"/api/history/{mine}").status_code == 403
    assert admin.put(f"/api/history/{mine}/feedback", json={"rating": "down"}).json()["question"] == "병력 규모는?"
    assert admin.get("/api/history").json()["items"][0]["username"] in {"user1", "admin"}


def test_api_token_still_works_as_admin_for_scripts(site, monkeypatch):
    monkeypatch.setenv("APP_API_TOKEN", "t" * 32)
    client = site()
    assert client.get("/api/users").status_code == 401
    assert client.get("/api/users", headers={"Authorization": "Bearer " + "t" * 32}).status_code == 200


def test_login_is_throttled_after_repeated_failures(site):
    client = site()
    for _ in range(accounts.LOGIN_FAILURE_LIMIT):
        assert client.post("/api/auth/login", json={"username": "user1", "password": "wrong password"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "user1", "password": PASSWORD}).status_code == 429


def test_user_changes_own_password_with_the_current_one(site):
    user = site("user1")
    assert user.post("/api/auth/password", json={"current": "wrong password", "new": PASSWORD + "2"}).status_code == 400
    assert user.post("/api/auth/password", json={"current": PASSWORD, "new": "short"}).status_code == 422
    assert user.post("/api/auth/password", json={"current": PASSWORD, "new": PASSWORD + "2"}).status_code == 200
    assert user.get("/api/auth/me").json()["user"]["username"] == "user1"                   # 지금 세션은 유지된다
    assert site().post("/api/auth/login", json={"username": "user1", "password": PASSWORD}).status_code == 401
    assert site().post("/api/auth/login", json={"username": "user1", "password": PASSWORD + "2"}).status_code == 200


# ---- 회원 관리 API --------------------------------------------------------

def test_admin_manages_members(site):
    admin = site("admin")
    created = admin.post("/api/users", json={"username": "newbie", "password": PASSWORD, "role": "user"})
    assert created.status_code == 200 and created.json()["username"] == "newbie" and "password" not in created.text
    assert admin.post("/api/users", json={"username": "newbie", "password": PASSWORD}).status_code == 400
    assert admin.post("/api/users", json={"username": "x", "password": PASSWORD}).status_code == 422
    uid = created.json()["id"]
    assert [u["username"] for u in admin.get("/api/users").json()] == ["admin", "newbie", "user1"]
    newbie = site("newbie")
    assert admin.patch(f"/api/users/{uid}", json={"role": "admin"}).json()["role"] == "admin" and newbie.get("/api/users").status_code == 200
    assert admin.patch(f"/api/users/{uid}", json={"active": False}).json()["active"] is False
    assert newbie.get("/api/auth/me").json()["user"] is None                                # 정지하면 바로 로그아웃된다
    assert site().post("/api/auth/login", json={"username": "newbie", "password": PASSWORD}).status_code == 401
    admin.patch(f"/api/users/{uid}", json={"active": True, "password": PASSWORD + "9"})
    assert site().post("/api/auth/login", json={"username": "newbie", "password": PASSWORD + "9"}).status_code == 200
    assert admin.delete(f"/api/users/{uid}").json() == {"ok": True} and admin.delete(f"/api/users/{uid}").status_code == 404


def test_admin_cannot_lock_themselves_out(site, isolated_accounts):
    admin = site("admin")
    me = next(u for u in admin.get("/api/users").json() if u["username"] == "admin")
    assert admin.patch(f"/api/users/{me['id']}", json={"role": "user"}).status_code == 400
    assert admin.patch(f"/api/users/{me['id']}", json={"active": False}).status_code == 400
    assert admin.delete(f"/api/users/{me['id']}").status_code == 400


def test_public_bind_needs_a_token_or_accounts(monkeypatch, isolated_accounts):
    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        security.check_bind("0.0.0.0")
    isolated_accounts.create("admin", PASSWORD, "admin")
    security.check_bind("0.0.0.0")


def test_cli_adds_an_admin_without_echoing_the_password(isolated_accounts, monkeypatch, capsys):
    monkeypatch.setattr(accounts.getpass, "getpass", lambda prompt="": PASSWORD)
    accounts.main(["add", "admin", "--admin"])
    assert isolated_accounts.verify("admin", PASSWORD)["role"] == "admin" and PASSWORD not in capsys.readouterr().out
    accounts.main(["list"])
    assert "admin" in capsys.readouterr().out


def test_first_account_is_created_from_the_open_site_and_must_be_an_admin(stub, isolated_accounts):
    client = stub(StubEngine())
    assert client.post("/api/users", json={"username": "user1", "password": PASSWORD, "role": "user"}).status_code == 400
    assert client.post("/api/users", json={"username": "admin", "password": PASSWORD, "role": "admin"}).status_code == 200
    assert client.get("/api/users").status_code == 401                 # 만든 순간부터 로그인이 필요하다


# ---- 보안 리뷰에서 나온 것 --------------------------------------------------

@pytest.mark.parametrize("headers", [{"Host": "rag.example.com"}, {"CF-Connecting-IP": "203.0.113.9"}, {"X-Forwarded-For": "203.0.113.9"},
                                     {"CF-Ray": "abc"}, {"Forwarded": "for=203.0.113.9"}, {"X-Real-IP": "203.0.113.9"}])
def test_open_site_is_not_open_through_a_proxy_or_another_hostname(stub, headers):
    """계정이 없을 때 누구나 관리자인 것은 이 기기에서 직접 열었을 때뿐이다. 터널·프록시로 들어오면 첫 관리자를 만들 수 없다."""
    client = stub(StubEngine())
    assert client.get("/api/jobs", headers=headers).status_code == 401
    assert client.post("/api/users", json={"username": "attacker", "password": PASSWORD, "role": "admin"}, headers=headers).status_code == 401
    assert client.get("/api/auth/me", headers=headers).json() == {"mode": "setup", "auth_required": True, "user": None}
    assert client.get("/api/jobs").status_code == 200


def test_account_created_while_the_server_runs_takes_effect_at_once(stub, isolated_accounts):
    client = stub(StubEngine())
    assert client.get("/api/jobs").status_code == 200                # '계정 없음'을 기억해 두지 않는다
    AccountStore(isolated_accounts.path).create("admin", PASSWORD, "admin")   # 다른 프로세스(명령줄)에서 만든 계정
    assert client.get("/api/jobs").status_code == 401


def test_wrong_passwords_from_one_address_do_not_lock_the_account_for_others(site):
    attacker, owner = {"CF-Connecting-IP": "203.0.113.9"}, {"CF-Connecting-IP": "198.51.100.7"}
    client = site()
    for _ in range(accounts.LOGIN_FAILURE_LIMIT):
        assert client.post("/api/auth/login", json={"username": "admin", "password": "wrong password"}, headers=attacker).status_code == 401
    assert client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD}, headers=attacker).status_code == 429
    assert site().post("/api/auth/login", json={"username": "admin", "password": PASSWORD}, headers=owner).status_code == 200


def test_one_address_cannot_try_many_names_without_limit(site):
    client, spray = site(), {"CF-Connecting-IP": "203.0.113.9"}
    codes = [client.post("/api/auth/login", json={"username": f"name{i}", "password": "wrong password"}, headers=spray).status_code
             for i in range(accounts.LOGIN_CLIENT_LIMIT + 1)]
    assert codes[:-1] == [401] * accounts.LOGIN_CLIENT_LIMIT and codes[-1] == 429


def test_throttle_counts_an_attempt_before_checking_and_drops_only_the_oldest_keys():
    throttle = LoginThrottle(limit=2, window=60, clock=lambda: 0.0, capacity=3)
    assert throttle.attempt("a") and throttle.attempt("a") and not throttle.attempt("a")     # 확인 전에 센다(동시 요청으로 넘지 못한다)
    for key in ("b", "c", "d"):
        assert throttle.attempt(key)
    assert set(throttle.failures) == {"b", "c", "d"}                                          # 넘치면 가장 오래된 것만 버린다


def test_token_login_is_throttled_too(site, monkeypatch):
    monkeypatch.setenv("APP_API_TOKEN", "t" * 32)
    client = site()
    codes = [client.post("/api/auth/login", json={"token": "wrong"}).status_code for _ in range(accounts.LOGIN_FAILURE_LIMIT + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {401}


def test_users_cannot_write_training_answers_and_only_see_what_asking_needs(site, isolated_chat_history):
    user, admin = site("user1"), site("admin")
    mine = user.post("/api/ask", json={"question": "병력 규모는?"}).json()["history_id"]
    admin.put(f"/api/history/{mine}/feedback", json={"rating": "down", "corrected_answer": "관리자가 고친 답"})
    user.put(f"/api/history/{mine}/feedback", json={"rating": "up", "note": "좋다", "corrected_answer": "유저가 심은 답"})
    saved = isolated_chat_history.get(mine)
    assert (saved["rating"], saved["corrected_answer"], saved["user_rating"], saved["user_note"]) == (-1, "관리자가 고친 답", 1, "좋다")
    assert "database" not in user.get("/api/rag/status").json() and "database" in admin.get("/api/rag/status").json()
    assert user.get("/openapi.json").status_code == 404 and user.get("/docs").status_code == 404
    assert user.get("/api/openapi.json").status_code == 403 and admin.get("/api/openapi.json").status_code == 200


def test_a_reused_name_does_not_inherit_the_old_accounts_answers(site, isolated_accounts, isolated_chat_history):
    old = site("user1")
    turn = old.post("/api/ask", json={"question": "병력 규모는?"}).json()["history_id"]
    isolated_accounts.delete(isolated_accounts.by_name("user1")["id"])
    isolated_accounts.create("user1", PASSWORD)
    assert site("user1").put(f"/api/history/{turn}/feedback", json={"rating": "down"}).status_code == 404


def test_two_admins_demoting_each_other_cannot_leave_none(store):
    import threading
    a, b = store.create("admin-a", PASSWORD, "admin"), store.create("admin-b", PASSWORD, "admin")
    barrier, errors = threading.Barrier(2), []

    def demote(target):
        barrier.wait()
        try:
            AccountStore(store.path).update(target, role="user")
        except ValueError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=demote, args=(u["id"],)) for u in (a, b)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert len(errors) == 1 and sum(u["role"] == "admin" for u in store.users()) == 1


# ---- 접속 주소 위조, 평가 지우기, 다른 사이트의 요청 --------------------------

def _direct(headers=None):
    """터널·프록시 없이 밖에서 서버에 바로 붙은 클라이언트."""
    return TestClient(app_mod.app, base_url="http://rag.example.com", client=("198.51.100.7", 4444), headers=headers or {})


def test_forged_forwarding_headers_do_not_reset_the_login_throttle(site):
    site()
    codes = [_direct({header: f"203.0.113.{i}"}).post("/api/auth/login", json={"username": "admin", "password": "wrong password"}).status_code
             for header in ("X-Forwarded-For", "CF-Connecting-IP") for i in range(accounts.LOGIN_FAILURE_LIMIT)]
    assert codes[:accounts.LOGIN_FAILURE_LIMIT] == [401] * accounts.LOGIN_FAILURE_LIMIT
    assert set(codes[accounts.LOGIN_FAILURE_LIMIT:]) == {429}


def test_forwarding_headers_count_only_from_this_machine_or_a_trusted_proxy(site, monkeypatch):
    site()
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.2, 198.51.100.7")
    codes = [_direct({"X-Forwarded-For": f"203.0.113.{i}, 10.0.0.2"}).post("/api/auth/login", json={"username": "admin", "password": "wrong password"}).status_code
             for i in range(accounts.LOGIN_FAILURE_LIMIT + 1)]
    assert set(codes) == {401}


def test_successful_logins_do_not_use_up_the_address_limit(site):
    for _ in range(accounts.LOGIN_CLIENT_LIMIT + 1):
        site("user1")
    assert accounts.throttle.failures == {}


def test_address_limit_counts_before_the_password_check(site, monkeypatch):
    """비밀번호 확인(스레드)을 기다리는 동안에도 이미 한 번으로 세어져 있어야 동시 요청이 한도를 넘지 못한다."""
    seen = []
    verify = accounts.store.verify
    monkeypatch.setattr(accounts.store, "verify", lambda *a: seen.append(len(accounts.throttle.failures.get("testclient|*", []))) or verify(*a))
    site().post("/api/auth/login", json={"username": "admin", "password": "wrong password"})
    assert seen == [1]


def test_a_user_clearing_their_rating_keeps_the_admins_corrected_answer(site, isolated_chat_history):
    user, admin = site("user1"), site("admin")
    mine = user.post("/api/ask", json={"question": "병력 규모는?"}).json()["history_id"]
    admin.put(f"/api/history/{mine}/feedback", json={"rating": "down", "note": "수치가 틀림", "corrected_answer": "관리자가 고친 답"})
    assert user.put(f"/api/history/{mine}/feedback", json={"rating": None}).json() == {"id": mine, "rating": None}
    saved = isolated_chat_history.get(mine)
    assert (saved["rating"], saved["feedback_note"], saved["corrected_answer"]) == (-1, "수치가 틀림", "관리자가 고친 답")
    admin.put(f"/api/history/{mine}/feedback", json={"rating": None})        # 관리자가 지우면 고친 답도 지워진다
    assert isolated_chat_history.get(mine)["corrected_answer"] == ""


@pytest.mark.parametrize("headers,status", [
    ({"Sec-Fetch-Site": "cross-site"}, 403), ({"Sec-Fetch-Site": "same-site"}, 403), ({"Origin": "https://evil.example"}, 403),
    ({"Origin": "null"}, 403), ({"Sec-Fetch-Site": "same-origin", "Origin": "http://testserver"}, 200), ({"Sec-Fetch-Site": "none"}, 200),
    ({"Origin": "http://testserver"}, 200), ({}, 200)])
def test_writes_from_another_site_are_refused(stub, headers, status):
    """계정 없는 로컬 설치는 쿠키 없이도 관리자라, 다른 사이트가 브라우저를 시켜 보낸 쓰기 요청을 출처로 걸러야 한다."""
    stub(StubEngine())
    client = TestClient(app_mod.app)
    assert client.post("/api/ask", json={"question": "병력 규모는?"}, headers=headers).status_code == status
    assert client.get("/api/rag/status", headers=headers).status_code == 200      # 읽기는 응답을 다른 사이트가 볼 수 없다


# ---- 질문자 평가와 관리자 검수는 따로 남는다 --------------------------------

def test_user_and_admin_ratings_are_kept_apart(site, isolated_chat_history):
    user, admin = site("user1"), site("admin")
    mine = user.post("/api/ask", json={"question": "병력 규모는?"}).json()["history_id"]
    admin.put(f"/api/history/{mine}/feedback", json={"rating": "down", "note": "수치가 틀림", "corrected_answer": "관리자가 고친 답"})
    assert user.put(f"/api/history/{mine}/feedback", json={"rating": "up", "note": "도움이 됐다"}).json() == {"id": mine, "rating": 1}
    saved = isolated_chat_history.get(mine)
    assert (saved["rating"], saved["feedback_note"], saved["corrected_answer"]) == (-1, "수치가 틀림", "관리자가 고친 답")
    assert (saved["user_rating"], saved["user_note"]) == (1, "도움이 됐다") and saved["user_feedback_at"]
    admin.put(f"/api/history/{mine}/feedback", json={"rating": None})
    assert isolated_chat_history.get(mine)["user_rating"] == 1          # 관리자가 검수를 지워도 질문자 평가는 남는다
    assert user.put(f"/api/history/{mine}/feedback", json={"rating": None}).status_code == 200
    saved = isolated_chat_history.get(mine)
    assert (saved["user_rating"], saved["user_note"], saved["user_feedback_at"]) == (None, "", "")


def test_admin_review_wins_over_the_askers_rating_for_lists_stats_and_training(site, isolated_chat_history):
    user, admin = site("user1"), site("admin")
    disliked, reviewed, liked = (user.post("/api/ask", json={"question": f"질문 {i}"}).json()["history_id"] for i in range(3))
    user.put(f"/api/history/{disliked}/feedback", json={"rating": "down"})
    user.put(f"/api/history/{reviewed}/feedback", json={"rating": "down"})
    admin.put(f"/api/history/{reviewed}/feedback", json={"rating": "up"})
    user.put(f"/api/history/{liked}/feedback", json={"rating": "up"})
    down = {t["id"]: t for t in admin.get("/api/history?rating=down").json()["items"]}
    assert set(down) == {disliked} and down[disliked]["user_rating"] == -1 and down[disliked]["rating"] is None
    assert {t["id"] for t in admin.get("/api/history?rating=up").json()["items"]} == {reviewed, liked}
    stats = admin.get("/api/history/stats").json()
    assert (stats["rated_up"], stats["rated_down"], stats["user_rated_up"], stats["user_rated_down"]) == (2, 1, 1, 2)
    import chat_history
    turns = {i: isolated_chat_history.get(i) for i in (disliked, reviewed, liked)}
    assert {i for i, t in turns.items() if chat_history.usable_for_training({**t, "status": "answered"}, approved_only=True)} == {reviewed, liked}


def test_cli_refuses_a_first_account_that_is_not_an_admin(isolated_accounts, monkeypatch):
    monkeypatch.setattr(accounts.getpass, "getpass", lambda prompt="": PASSWORD)
    with pytest.raises(SystemExit, match="관리자"):
        accounts.main(["add", "user1"])
    assert not isolated_accounts.has_users()
    accounts.main(["add", "admin", "--admin"])
    accounts.main(["add", "user1"])
    assert isolated_accounts.by_name("user1")["role"] == "user"


# ---- 내 질문 기록 ---------------------------------------------------------

def test_users_see_only_their_own_questions_without_admin_details(site, isolated_accounts):
    user, other, admin = site("user1"), None, site("admin")
    isolated_accounts.create("user2", PASSWORD)
    other = site("user2")
    mine = [user.post("/api/ask", json={"question": q}).json()["history_id"] for q in ("병력 규모는?", "예산 추이는?")]
    theirs = other.post("/api/ask", json={"question": "남의 질문"}).json()["history_id"]
    admin.put(f"/api/history/{mine[0]}/feedback", json={"rating": "down", "note": "관리자 메모", "corrected_answer": "고친 답"})
    user.put(f"/api/history/{mine[0]}/feedback", json={"rating": "up", "note": "좋아요"})
    listing = user.get("/api/my/history").json()
    assert listing["total"] == 2 and [t["id"] for t in listing["items"]] == mine[::-1]
    assert set(listing["items"][0]) == {"id", "created_at", "question", "status", "user_rating"}
    assert [t["id"] for t in user.get("/api/my/history?q=예산").json()["items"]] == [mine[1]]
    detail = user.get(f"/api/my/history/{mine[0]}").json()
    assert (detail["answer"], detail["user_rating"], detail["user_note"]) == ("답", 1, "좋아요")
    assert not {"rating", "feedback_note", "corrected_answer", "runtime", "username", "user_id"} & set(detail)
    assert user.get(f"/api/my/history/{theirs}").status_code == 404
    assert user.get("/api/history").status_code == 403


def test_my_history_needs_an_account_login(site, monkeypatch):
    monkeypatch.setenv("APP_API_TOKEN", "t" * 32)
    script = TestClient(app_mod.app, headers={"Authorization": "Bearer " + "t" * 32})
    assert script.get("/api/my/history").status_code == 400


# ---- 감사 기록 ------------------------------------------------------------

def test_logins_and_account_changes_are_audited_for_admins(site, isolated_accounts):
    client = site()
    client.post("/api/auth/login", json={"username": "user1", "password": "wrong password"}, headers={"CF-Connecting-IP": "203.0.113.9"})
    admin = site("admin")
    new = admin.post("/api/users", json={"username": "user2", "password": PASSWORD}).json()
    admin.patch(f"/api/users/{new['id']}", json={"role": "admin"})
    admin.patch(f"/api/users/{new['id']}", json={"active": False})
    admin.patch(f"/api/users/{new['id']}", json={"password": PASSWORD + "!"})
    admin.delete(f"/api/users/{new['id']}")
    user = site("user1")
    user.post("/api/auth/password", json={"current": PASSWORD, "new": PASSWORD + "?"})
    user.post("/api/auth/logout")
    log = admin.get("/api/users/audit").json()
    seen = [(e["action"], e["actor"], e["target"]) for e in reversed(log)]
    assert seen == [("login_failed", "", "user1"), ("login", "admin", "admin"), ("user_created", "admin", "user2"),
                    ("user_changed", "admin", "user2"), ("user_changed", "admin", "user2"), ("user_changed", "admin", "user2"),
                    ("user_deleted", "admin", "user2"), ("login", "user1", "user1"), ("password_changed", "user1", "user1"),
                    ("logout", "user1", "user1")]
    assert log[-1]["address"] == "203.0.113.9" and [e["detail"] for e in log if e["action"] == "user_changed"] == [
        "비밀번호 재설정", "정지", "역할 admin"]
    assert PASSWORD not in json.dumps(log)
    assert user.get("/api/users/audit").status_code in (401, 403)


def test_cli_changes_are_audited_and_old_entries_are_pruned(isolated_accounts, monkeypatch):
    from datetime import timedelta
    monkeypatch.setattr(accounts.getpass, "getpass", lambda prompt="": PASSWORD)
    accounts.main(["add", "admin", "--admin"])
    assert [(e["action"], e["actor"], e["target"]) for e in isolated_accounts.audit_log()] == [("user_created", "cli", "admin")]
    later = accounts._now() + timedelta(days=accounts.audit_days() + 1)
    monkeypatch.setattr(accounts, "_now", lambda: later)
    isolated_accounts.audit("login", actor="admin", target="admin")
    assert [e["action"] for e in isolated_accounts.audit_log()] == ["login"]



@pytest.mark.parametrize("make", [lambda path: AccountStore(path), lambda path: __import__("chat_history").ChatHistoryStore(path)])
def test_a_new_store_waits_for_another_connections_lock_while_initialising(tmp_path, make):
    """첫 화면은 API 를 여러 개 동시에 부른다. WAL 전환은 다른 연결이 잠금을 쥐고 있으면 기다리지 않고 바로
    'database is locked' 로 실패하므로, 초기화는 한 스레드만 하고 잠금이 풀릴 때까지 다시 시도해야 한다."""
    import threading
    path = tmp_path / "fresh.db"
    locked, release = threading.Event(), threading.Event()

    def hold_write_lock():
        holder = sqlite3.connect(path, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("CREATE TABLE other (x)")
        locked.set()
        release.wait(5)
        holder.execute("COMMIT")
        holder.close()

    thread = threading.Thread(target=hold_write_lock)
    thread.start()
    locked.wait(5)
    threading.Timer(0.3, release.set).start()
    store = make(path)
    store._connect().close()        # 잠금이 풀린 뒤 초기화를 마친다
    thread.join()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_many_first_requests_initialise_a_store_once(tmp_path, monkeypatch):
    import threading
    import sqlite_init
    runs = []
    original = sqlite_init.enable_wal
    monkeypatch.setattr(sqlite_init, "enable_wal", lambda connection, **kw: runs.append(1) or original(connection, **kw))
    store, barrier = AccountStore(tmp_path / "u.db"), threading.Barrier(16)
    threads = [threading.Thread(target=lambda: (barrier.wait(), store.has_users())) for _ in range(16)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert runs == [1]

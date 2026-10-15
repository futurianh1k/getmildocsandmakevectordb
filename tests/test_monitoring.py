"""운영 감시: 질문 지표·디스크·GPU·서비스·백업을 5분마다 점검해 경보를 만들고, 관리자 화면에 보인다. 외부로 보내지 않는다."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import monitoring
from test_report_answer import StubEngine, stub  # noqa: F401  (stub 은 fixture)

NOW = datetime(2026, 10, 14, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def site(tmp_path, isolated_chat_history, monkeypatch):
    """정상인 장비: 디스크 여유, 서비스 모두 응답, 백업 최근 성공."""
    root = tmp_path / "app"
    (root / "data").mkdir(parents=True)
    (root / "data/backup-status.json").write_text(json.dumps({
        "state": {"ok": True, "at": (NOW - timedelta(hours=3)).isoformat()},
        "archive": {"ok": True, "at": (NOW - timedelta(days=2)).isoformat()}}))
    monkeypatch.setattr(monitoring, "_disk", lambda path: (100, 50))
    monkeypatch.setattr(monitoring, "_gpus", lambda: [{"index": 0, "name": "RTX 4090", "memory_used_mib": 1000,
                                                      "memory_total_mib": 24564, "utilization_percent": 3, "temperature_c": 40}])
    monkeypatch.setattr(monitoring, "_services", lambda: {name: {"enabled": True, "active": True, "restarts": 0}
                                                          for name in ("web", "text", "vision", "rerank")})
    monkeypatch.setattr(monitoring, "_http_ok", lambda url: True)
    monkeypatch.setattr(monitoring, "_budget", lambda: [{"style": "report", "label": "보고서", "prompt_tokens": 5000, "max_tokens": 2500,
                                                         "context_tokens": 8192, "fits": True}])
    return root


def ask(store, minutes_ago, status="answered", seconds=5.0, refusal="", unverified=0, rating=None, user_rating=None):
    from rag_answer import NOT_FOUND
    answer = NOT_FOUND if status == "not_found" else "답 [1]"
    result = None if status == "error" else {
        "answer": answer, "sources": [] if status == "not_found" else [{"n": 1, "text": "근거"}],
        "refusal": refusal, "unverified": ["1"] * unverified, "timing": {"search": 0, "generate": seconds}}
    turn = store.record({"question": f"질문 {minutes_ago}"}, result, {})
    stamp = (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")
    import sqlite3
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE turns SET created_at = ?, rating = ?, user_rating = ? WHERE id = ?", (stamp, rating, user_rating, turn))
    return turn


def test_a_healthy_site_has_no_alerts(site):
    snap = monitoring.collect(site, NOW)
    assert monitoring.evaluate(snap) == []
    assert snap["disks"][0]["used_percent"] == 50.0 and snap["services"]["text"]["healthy"] is True
    assert snap["backup"]["state"]["age_hours"] == 3.0


def test_question_metrics_cover_the_last_hour_and_day(site, isolated_chat_history):
    for m in (5, 10, 20):
        ask(isolated_chat_history, m, seconds=4)
    ask(isolated_chat_history, 30, status="error")
    ask(isolated_chat_history, 40, status="not_found", refusal="low_relevance")
    ask(isolated_chat_history, 300, status="not_found", refusal="uncited")
    ask(isolated_chat_history, 400, unverified=2, user_rating=-1, seconds=60)
    ask(isolated_chat_history, 60 * 30)                                    # 하루보다 오래된 것은 세지 않는다
    q = monitoring.collect(site, NOW)["questions"]
    assert (q["hour"]["total"], q["hour"]["errors"], q["hour"]["not_found"], q["hour"]["refused_low_relevance"]) == (5, 1, 1, 1)
    day = q["day"]
    assert (day["total"], day["withheld_uncited"], day["with_unverified"], day["rated_down"]) == (7, 1, 1, 1)
    assert day["p95_seconds"] == 60.0 and day["error_rate"] == round(1 / 7, 3)


@pytest.mark.parametrize("change,key,level", [
    ({"disk": (100, 87)}, "disk:/", "warning"),
    ({"disk": (100, 96)}, "disk:/", "critical"),
    ({"down": "text"}, "service:text", "critical"),
    ({"unhealthy": True}, "service:rerank", "critical"),
    ({"backup": {"state": {"ok": False, "error": "디스크 가득", "at": NOW.isoformat()}}}, "backup:state", "critical"),
    ({"backup": {"state": {"ok": True, "at": (NOW - timedelta(hours=30)).isoformat()},
                 "archive": {"ok": True, "at": (NOW - timedelta(days=2)).isoformat()}}}, "backup:state", "warning"),
    ({"backup": {}}, "backup:state", "warning"),
    ({"hot": True}, "gpu:0", "warning"),
])
def test_problems_become_alerts(site, monkeypatch, change, key, level):
    if "disk" in change:
        monkeypatch.setattr(monitoring, "_disk", lambda path: change["disk"])
    if "down" in change:
        monkeypatch.setattr(monitoring, "_services", lambda: {n: {"enabled": True, "active": n != change["down"], "restarts": 0}
                                                              for n in ("web", "text", "vision", "rerank")})
    if "unhealthy" in change:
        monkeypatch.setattr(monitoring, "_http_ok", lambda url: "8410" not in url)
    if "backup" in change:
        (site / "data/backup-status.json").write_text(json.dumps(change["backup"]))
    if "hot" in change:
        monkeypatch.setattr(monitoring, "_gpus", lambda: [{"index": 0, "name": "RTX 4090", "memory_used_mib": 1, "memory_total_mib": 2,
                                                          "utilization_percent": 99, "temperature_c": 88}])
    alerts = {a["key"]: a for a in monitoring.evaluate(monitoring.collect(site, NOW))}
    assert alerts[key]["level"] == level and alerts[key]["message"]


def test_settings_that_overflow_the_model_context_are_a_warning(site, monkeypatch):
    monkeypatch.setattr(monitoring, "_budget", lambda: [{"style": "report", "label": "보고서", "prompt_tokens": 23806, "max_tokens": 2500,
                                                         "context_tokens": 8192, "fits": False}])
    alert = next(a for a in monitoring.evaluate(monitoring.collect(site, NOW)) if a["key"] == "settings:context")
    assert alert["level"] == "warning" and "8,192토큰" in alert["message"] and "26,306토큰" in alert["message"]


def test_services_that_are_not_installed_are_not_expected(site, monkeypatch):
    monkeypatch.setattr(monitoring, "_services", lambda: {"web": {"enabled": True, "active": True, "restarts": 0},
                                                          "rerank": {"enabled": False, "active": False, "restarts": 0}})
    monkeypatch.setattr(monitoring, "_http_ok", lambda url: "8410" not in url)
    assert monitoring.evaluate(monitoring.collect(site, NOW)) == []


def test_error_spikes_need_enough_questions(site, isolated_chat_history):
    for m in range(1, 3):
        ask(isolated_chat_history, m, status="error")
    assert "questions:errors" not in {a["key"] for a in monitoring.evaluate(monitoring.collect(site, NOW))}   # 2건뿐이다
    for m in range(3, 7):
        ask(isolated_chat_history, m, status="error")
    alert = next(a for a in monitoring.evaluate(monitoring.collect(site, NOW)) if a["key"] == "questions:errors")
    assert alert["level"] == "critical"


def test_a_restart_since_the_last_check_is_reported(site, monkeypatch):
    before = monitoring.collect(site, NOW)
    monkeypatch.setattr(monitoring, "_services", lambda: {n: {"enabled": True, "active": True, "restarts": 2 if n == "web" else 0}
                                                          for n in ("web", "text", "vision", "rerank")})
    alerts = {a["key"]: a for a in monitoring.evaluate(monitoring.collect(site, NOW), before)}
    assert alerts["restart:web"]["level"] == "warning"


def test_checks_record_metrics_and_alert_transitions(site, monkeypatch):
    monitoring.check(site, NOW)
    monkeypatch.setattr(monitoring, "_disk", lambda path: (100, 90))
    monitoring.check(site, NOW + timedelta(minutes=5))
    monitoring.check(site, NOW + timedelta(minutes=10))
    status = monitoring.status(site, NOW + timedelta(minutes=11))
    disk = next(a for a in status["alerts"] if a["key"] == "disk:/")
    assert disk["since"] == (NOW + timedelta(minutes=5)).isoformat(timespec="seconds")           # 처음 생긴 시각을 지킨다
    monkeypatch.setattr(monitoring, "_disk", lambda path: (100, 50))
    monitoring.check(site, NOW + timedelta(minutes=15))
    events = [e["event"] for e in monitoring.alert_log(site) if e["key"] == "disk:/"]
    assert events == ["resolved", "opened"]                                                       # 최신순, 한 번씩만
    assert len(monitoring.metrics(site, NOW + timedelta(minutes=15), days=1)) == 4


def test_old_metrics_are_pruned(site):
    monitoring.check(site, NOW - timedelta(days=monitoring.KEEP_DAYS + 1))
    monitoring.check(site, NOW)
    assert len(monitoring.metrics(site, NOW, days=365)) == 1


def test_a_stopped_checker_is_itself_an_alert(site):
    assert monitoring.status(site, NOW)["alerts"][0]["key"] == "monitor:never"
    monitoring.check(site, NOW)
    stale = monitoring.status(site, NOW + timedelta(minutes=monitoring.STALE_MINUTES + 1))
    assert stale["alerts"][0]["key"] == "monitor:stale" and stale["alerts"][0]["level"] == "critical"


def test_daily_trend_comes_from_the_history(site, isolated_chat_history):
    ask(isolated_chat_history, 10)
    ask(isolated_chat_history, 60 * 24 + 10, status="error")
    days = monitoring.daily(site, NOW, days=7)
    assert [d["total"] for d in days[:2]] == [1, 1] and days[1]["errors"] == 1 and len(days) == 7


def test_monitoring_api_is_for_admins(stub, site, monkeypatch):  # noqa: F811
    import monitoring_api
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    # fixture 의 백업은 NOW 기준이다. API 가 실제 오늘을 쓰면 시간이 흐른 뒤 정상 백업을 오래됐다고 판단한다.
    monkeypatch.setattr(monitoring, "datetime", FixedDatetime)
    monkeypatch.setattr(monitoring_api, "ROOT", site)
    client = stub(StubEngine())
    assert client.post("/api/monitoring/check").status_code == 200
    view = client.get("/api/monitoring").json()
    assert view["checked_at"] and view["alerts"] == [] and view["snapshot"]["services"]["web"]["healthy"] is True
    assert len(client.get("/api/monitoring/daily?days=3").json()) == 3
    assert client.get("/api/monitoring/alerts").json() == []

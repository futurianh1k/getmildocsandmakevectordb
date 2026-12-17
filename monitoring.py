"""운영 감시. 5분마다(systemd 타이머) 지표를 모아 경보를 만들고 data/monitoring/ 에 남긴다. 외부로 보내지 않는다.

- 질문: 최근 1시간·24시간의 질문 수, 실패, 자료 없음, 관련 근거가 없어 답하지 않음, 근거 번호 없는 답 보류,
  확인 안 된 수치가 있는 답, 아쉬운 답, 응답 시간(평균·p95)
- 장비: 디스크(/ 와 데이터 폴더), GPU 메모리·온도, 서비스(systemd 상태·재시작 횟수·응답), 마지막 백업
- 경보는 관리자 화면 맨 위의 띠와 '운영 상태' 탭에 보인다. 생기고 풀릴 때마다 alerts.jsonl 에 남는다.
- 점검이 멈추면(타이머가 돌지 않으면) 그것도 경보다.

  python monitoring.py check     # 한 번 점검하고 결과를 남긴다(타이머가 부른다)
  python monitoring.py status    # 지금 경보
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import chat_history

ROOT = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
LEVELS = ("critical", "warning")
SERVICES = ("web", "text", "vision", "rerank")
HEALTH = {"web": f"http://127.0.0.1:{os.getenv('PORT', '8000')}/health", "text": "http://127.0.0.1:11436/api/version",
          "vision": "http://127.0.0.1:11437/api/version", "rerank": f"http://127.0.0.1:{os.getenv('RERANK_PORT', '8410')}/healthz"}


def _limit(name: str, default: float) -> float:
    return float(os.getenv(f"MONITOR_{name}", default))


DISK_WARN, DISK_CRIT = _limit("DISK_WARN", 85), _limit("DISK_CRIT", 95)          # 사용률(%)
GPU_TEMP_WARN = _limit("GPU_TEMP_WARN", 85)                                       # ℃
HOUR_MIN, DAY_MIN = 5, 10                       # 비율 경보를 내기 위한 최소 질문 수(적으면 한두 건에 흔들린다)
ERROR_RATE_CRIT, ERROR_RATE_WARN = _limit("ERROR_RATE_CRIT", 0.2), _limit("ERROR_RATE_WARN", 0.1)
P95_WARN = _limit("P95_WARN", 90)                                                 # 초
WITHHELD_WARN = _limit("WITHHELD_WARN", 0.2)
BACKUP_STATE_HOURS, BACKUP_ARCHIVE_DAYS = 26, 8
STALE_MINUTES = 15
KEEP_DAYS = 30


# ---- 장비를 읽는 부분(테스트에서 바꿔 끼운다) ---------------------------------

def _disk(path: Path) -> tuple[int, int]:
    usage = shutil.disk_usage(path)
    return usage.total, usage.total - usage.free


def _gpus() -> list[dict]:
    from hardware import detect_gpus
    keys = ("index", "name", "memory_used_mib", "memory_total_mib", "utilization_percent", "temperature_c")
    return [{k: d.get(k) for k in keys} for d in detect_gpus()["devices"]]


def _services() -> dict[str, dict]:
    """systemd 사용자 서비스 상태. systemd 로 설치하지 않았으면 웹 서버만 지켜본다."""
    if not shutil.which("systemctl"):
        return {"web": {"enabled": True, "active": True, "restarts": 0}}
    found = {}
    for name in SERVICES:
        try:
            out = subprocess.run(["systemctl", "--user", "show", f"mnd-rag-{name}.service", "-p", "UnitFileState",
                                  "-p", "ActiveState", "-p", "NRestarts"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        value = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        found[name] = {"enabled": value.get("UnitFileState") == "enabled", "active": value.get("ActiveState") == "active",
                       "restarts": int(value.get("NRestarts") or 0)}
    if not any(s["enabled"] for s in found.values()):
        found["web"] = {"enabled": True, "active": True, "restarts": 0}
    return found


def _budget() -> list[dict]:
    """관리자 설정(근거 수·근거당 글자 수·답변 상한)이 지금 답변 모델의 문맥에 들어가는가(rag_settings.budget)."""
    import ask_api
    import rag_settings
    from rag_answer import STYLES
    models = ask_api._answer_models()
    return rag_settings.budget(rag_settings.store.load(), local=models["local"], context_tokens=models["context_tokens"],
                               prompt_chars={style: len(prompt) for style, prompt in STYLES.items()})


def _http_ok(url: str) -> bool:
    try:
        return urllib.request.urlopen(url, timeout=5).status == 200
    except OSError:
        return False


# ---- 모으기 -----------------------------------------------------------------

def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 2)


def _question_stats(rows: list) -> dict:
    total = len(rows)
    seconds = [r["seconds"] for r in rows if r["seconds"] is not None]
    stats = {"total": total, "errors": sum(r["status"] == "error" for r in rows),
             "not_found": sum(r["status"] == "not_found" for r in rows),
             "refused_low_relevance": sum(r["refusal"] == "low_relevance" for r in rows),
             "withheld_uncited": sum(r["refusal"] == "uncited" for r in rows),
             "with_unverified": sum((r["n_unverified"] or 0) > 0 for r in rows),
             "rated_down": sum(r["effective"] == -1 for r in rows),
             "avg_seconds": round(sum(seconds) / len(seconds), 2) if seconds else None, "p95_seconds": _p95(seconds)}
    for rate, count in (("error_rate", "errors"), ("not_found_rate", "not_found"), ("withheld_rate", "withheld_uncited")):
        stats[rate] = round(stats[count] / total, 3) if total else None
    return stats


def _turns_since(since: datetime) -> list:
    with closing(chat_history.store._connect()) as db:
        return db.execute("SELECT created_at, status, seconds, n_unverified, json_extract(record, '$.refusal') AS refusal, "
                          f"{chat_history.EFFECTIVE_RATING} AS effective FROM turns WHERE created_at >= ?", (_iso(since),)).fetchall()


def _backup(root: Path, now: datetime) -> dict:
    try:
        saved = json.loads((root / "data/backup-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    out = {}
    for kind in ("state", "archive"):
        item = saved.get(kind)
        if not item:
            out[kind] = {"missing": True}
            continue
        at = datetime.fromisoformat(item["at"])
        out[kind] = {"ok": bool(item.get("ok")), "at": item["at"], "error": item.get("error", ""),
                     "age_hours": round((now - at).total_seconds() / 3600, 1)}
    return out


def collect(root: Path = ROOT, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    day = _turns_since(now - timedelta(hours=24))
    hour = [r for r in day if r["created_at"] >= _iso(now - timedelta(hours=1))]
    disks = []
    for label, path in (("/", Path("/")), ("data", root)):
        total, used = _disk(path)
        disks.append({"label": label, "path": str(path), "used_percent": round(used / total * 100, 1) if total else None,
                      "free_gib": round((total - used) / 2 ** 30, 1)})
    services = {name: {**s, "healthy": _http_ok(HEALTH[name]) if s["enabled"] else None} for name, s in _services().items()}
    return {"at": _iso(now), "questions": {"hour": _question_stats(hour), "day": _question_stats(day)},
            "disks": disks, "gpus": _gpus(), "services": services, "backup": _backup(root, now), "budget": _budget()}


# ---- 판정 -------------------------------------------------------------------

def evaluate(snapshot: dict, previous: dict | None = None) -> list[dict]:
    alerts: list[dict] = []

    def alert(key: str, level: str, message: str) -> None:
        alerts.append({"key": key, "level": level, "message": message})

    for d in snapshot["disks"]:
        used = d["used_percent"] or 0
        if used >= DISK_WARN:
            where = "루트(/)" if d["label"] == "/" else f"데이터 폴더({d['path']})"
            alert(f"disk:{d['label']}", "critical" if used >= DISK_CRIT else "warning",
                  f"{where} 디스크 사용률 {used}% (남은 공간 {d['free_gib']}GB)")
    for name, s in snapshot["services"].items():
        if not s["enabled"]:
            continue
        if not s["active"]:
            alert(f"service:{name}", "critical", f"{name} 서비스가 꺼져 있습니다(systemctl --user status mnd-rag-{name}).")
        elif s["healthy"] is False:
            alert(f"service:{name}", "critical", f"{name} 서버가 응답하지 않습니다({HEALTH[name]}).")
        before = ((previous or {}).get("services") or {}).get(name)
        if before and s["restarts"] > before["restarts"]:
            alert(f"restart:{name}", "warning", f"{name} 서버가 지난 점검 뒤 {s['restarts'] - before['restarts']}번 다시 시작됐습니다(죽었다 뜸).")
    for kind, b in snapshot["backup"].items():
        label = "상태(계정·대화 기록)" if kind == "state" else "원본·데이터셋·벡터DB"
        limit = BACKUP_STATE_HOURS if kind == "state" else BACKUP_ARCHIVE_DAYS * 24
        if b.get("missing"):
            alert(f"backup:{kind}", "warning", f"{label} 백업 기록이 없습니다.")
        elif not b["ok"]:
            alert(f"backup:{kind}", "critical", f"{label} 백업이 실패했습니다: {b['error'] or '검증 문제'}")
        elif b["age_hours"] > limit:
            alert(f"backup:{kind}", "warning", f"{label} 마지막 백업이 {b['age_hours']}시간 전입니다.")
    for g in snapshot["gpus"]:
        if (g.get("temperature_c") or 0) >= GPU_TEMP_WARN:
            alert(f"gpu:{g['index']}", "warning", f"GPU {g['index']} 온도 {g['temperature_c']}℃")
    over = [b for b in snapshot.get("budget", []) if b["fits"] is False]
    if over:
        worst = max(over, key=lambda b: b["prompt_tokens"] + b["max_tokens"])
        alert("settings:context", "warning", f"관리자 설정의 근거 양이 모델 문맥({worst['context_tokens']:,}토큰)을 넘습니다"
              f"({', '.join(b['label'] for b in over)}: 약 {worst['prompt_tokens'] + worst['max_tokens']:,}토큰). "
              "답할 때 근거를 줄여 맞추지만, 관리자 설정에서 근거 수·근거당 글자 수를 줄이는 것이 좋습니다.")
    hour, day = snapshot["questions"]["hour"], snapshot["questions"]["day"]
    if hour["total"] >= HOUR_MIN and hour["error_rate"] >= ERROR_RATE_CRIT:
        alert("questions:errors", "critical", f"최근 1시간 질문 {hour['total']}건 중 {hour['errors']}건 실패")
    elif day["total"] >= DAY_MIN and day["error_rate"] >= ERROR_RATE_WARN:
        alert("questions:errors", "warning", f"최근 24시간 질문 {day['total']}건 중 {day['errors']}건 실패")
    if day["total"] >= DAY_MIN and (day["p95_seconds"] or 0) >= P95_WARN:
        alert("questions:latency", "warning", f"최근 24시간 응답 시간 p95 {day['p95_seconds']}초")
    if day["total"] >= DAY_MIN and day["withheld_rate"] >= WITHHELD_WARN:
        alert("questions:withheld", "warning", f"최근 24시간 근거 번호 없는 답 보류 {day['withheld_uncited']}건(모델이 근거 없이 답하는 일이 잦음)")
    return sorted(alerts, key=lambda a: LEVELS.index(a["level"]))


# ---- 기록 -------------------------------------------------------------------

def _folder(root: Path) -> Path:
    folder = root / "data/monitoring"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def check(root: Path = ROOT, now: datetime | None = None) -> dict:
    """한 번 점검: 지표를 모으고, 경보를 판정하고, 생기고 풀린 경보를 남긴다."""
    now = now or datetime.now(timezone.utc)
    folder = _folder(root)
    previous = _read_json(folder / "status.json")
    snapshot = collect(root, now)
    alerts = evaluate(snapshot, previous.get("snapshot"))
    before = {a["key"]: a for a in previous.get("alerts", [])}
    for a in alerts:
        a["since"] = before[a["key"]]["since"] if a["key"] in before and before[a["key"]]["level"] == a["level"] else snapshot["at"]
    events = [{"at": snapshot["at"], "event": "opened", **a} for a in alerts if a["since"] == snapshot["at"]]
    current = {a["key"] for a in alerts}
    events += [{"at": snapshot["at"], "event": "resolved", **{k: a[k] for k in ("key", "level", "message")}}
               for key, a in before.items() if key not in current]
    status = {"checked_at": snapshot["at"], "alerts": alerts, "snapshot": snapshot}
    (folder / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
    with (folder / "alerts.jsonl").open("a", encoding="utf-8") as f:
        f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in events)
    cutoff = _iso(now - timedelta(days=KEEP_DAYS))
    kept = [m for m in _lines(folder / "metrics.jsonl") if m["at"] >= cutoff] + [snapshot]
    (folder / "metrics.jsonl").write_text("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in kept), encoding="utf-8")
    for e in events:
        print(f"[{e['event']}] {e['level']} {e['key']}: {e['message']}", flush=True)
    return status


def status(root: Path = ROOT, now: datetime | None = None) -> dict:
    """마지막 점검 결과. 점검이 없거나 멈췄으면 그것을 경보로 앞에 붙인다."""
    now = now or datetime.now(timezone.utc)
    saved = _read_json(_folder(root) / "status.json")
    if not saved and os.getenv("MND_DEMO", "").lower() in {"1", "true", "yes", "on"}:
        return {"checked_at": None, "snapshot": None, "alerts": []}   # Windows 데모 exe 에는 점검 타이머가 없다
    if not saved:
        return {"checked_at": None, "snapshot": None,
                "alerts": [{"key": "monitor:never", "level": "warning", "since": _iso(now),
                            "message": "아직 점검한 적이 없습니다. ./scripts/systemd.sh install 로 점검 타이머를 켜세요."}]}
    age = (now - datetime.fromisoformat(saved["checked_at"])).total_seconds() / 60
    if age > STALE_MINUTES:
        saved["alerts"] = [{"key": "monitor:stale", "level": "critical", "since": saved["checked_at"],
                            "message": f"점검이 {int(age)}분째 멈춰 있습니다(systemctl --user status mnd-rag-monitor.timer)."},
                           *saved["alerts"]]
    return saved


def alert_log(root: Path = ROOT, limit: int = 100) -> list[dict]:
    """경보가 생기고 풀린 기록, 최신순."""
    return list(reversed(_lines(_folder(root) / "alerts.jsonl")))[:limit]


def metrics(root: Path = ROOT, now: datetime | None = None, days: int = 7) -> list[dict]:
    cutoff = _iso((now or datetime.now(timezone.utc)) - timedelta(days=days))
    return [m for m in _lines(_folder(root) / "metrics.jsonl") if m["at"] >= cutoff]


def daily(root: Path = ROOT, now: datetime | None = None, days: int = 7) -> list[dict]:
    """한국 시간 기준 날짜별 질문 지표(최신순)와 그날 루트 디스크 최고 사용률."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(KST).date()
    start = datetime.combine(today - timedelta(days=days - 1), datetime.min.time(), KST)
    by_day: dict[str, list] = {}
    for r in _turns_since(start):
        by_day.setdefault(datetime.fromisoformat(r["created_at"]).astimezone(KST).date().isoformat(), []).append(r)
    disk: dict[str, float] = {}
    for m in metrics(root, now, days):
        key = datetime.fromisoformat(m["at"]).astimezone(KST).date().isoformat()
        used = next((d["used_percent"] for d in m["disks"] if d["label"] == "/"), None)
        if used is not None:
            disk[key] = max(disk.get(key, 0), used)
    out = []
    for offset in range(days):
        key = (today - timedelta(days=offset)).isoformat()
        out.append({"day": key, **_question_stats(by_day.get(key, [])), "disk_root_max": disk.get(key)})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "status"])
    a = ap.parse_args(argv)
    result = check() if a.command == "check" else status()
    for item in result["alerts"]:
        print(f"{item['level']:8} {item['key']}: {item['message']}")
    if not result["alerts"]:
        print("경보 없음")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""수집 대상 기관 레지스트리(config/agencies.json). 허용 호스트와 기관별 수집 정책의 단일 출처다.

사용: python agency_registry.py validate [경로]
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_PATH = Path(__file__).resolve().parent / "config" / "agencies.json"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
DOMAIN_RE = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}$")
BRANCHES = frozenset({"공통", "합참", "육군", "해군", "공군", "해병대"})
ORG_TYPES = frozenset({"ministry", "joint_staff", "service_hq", "command", "school", "government_agency",
                       "research_institute", "public_institution", "legal_portal", "other"})
SOURCE_KINDS = frozenset({"board", "page", "ebook", "api"})
ROBOTS_MODES = frozenset({"enforce", "ignore"})
MIN_DELAY_FLOOR, MAX_DELAY = 0.2, 60.0
# 한 항목이 기관 하나가 아니라 도메인 대역 전체를 열지 못하게 한다.
PUBLIC_SUFFIXES = frozenset({"go.kr", "mil.kr", "re.kr", "or.kr", "co.kr", "ac.kr", "ne.kr", "pe.kr", "kg.kr"})
# 범위 제외: 특수전·군 정보 조직. 개별 자료가 공개돼 있어도 한데 모아 검색 가능하게 만들지 않는다.
# 실수로 넣는 것을 막는 장치다. 파일을 고칠 수 있는 사람의 고의적 우회까지 막지는 못한다.
EXCLUDED_ORG_TYPES = frozenset({"special_operations", "intelligence"})
EXCLUDED_KEYWORDS = ("특수전", "특전사", "특전단", "특수임무", "정보사령부", "정보본부", "방첩", "udt", "navyseal",
                     "specialwarfare", "specialforces", "specialoperations",
                     "defenseintelligence", "intelligencecommand", "counterintelligence")


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    kind: str
    notes: str = ""


@dataclass(frozen=True)
class RobotsException:
    """경로 단위 robots.txt 예외. 운영자가 결정하고 근거를 기록한 경로만 연다(나머지는 robots.txt 를 따른다).
    paths: 경로 앞부분(접두어) 목록. subresources: 그 화면을 그리는 스크립트·이미지 등 하위 리소스도 허용."""
    paths: tuple[str, ...]
    basis: str
    decided_by: str
    decided_at: str
    subresources: bool = False


@dataclass(frozen=True)
class Agency:
    id: str
    name: str
    parent: str
    branch: str
    org_type: str
    domains: tuple[str, ...]
    sources: tuple[Source, ...]
    enabled: bool
    verified_at: str
    min_delay_sec: float
    robots: str
    robots_basis: str
    notes: str
    robots_exceptions: tuple[RobotsException, ...] = ()


def host_in(host: str, domains: tuple[str, ...] | frozenset[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _squash(text: str) -> str:
    """띄어쓰기·자모 분리·대소문자 차이를 없앤 비교용 문자열."""
    return re.sub(r"[\s\-_./()]+", "", unicodedata.normalize("NFKC", text)).casefold()


def _url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _fail(agency_id: str, message: str) -> None:
    raise ValueError(f"기관 레지스트리 오류 [{agency_id}]: {message}")


def _source(agency_id: str, domains: tuple[str, ...], raw: dict) -> Source:
    source = Source(name=str(raw.get("name", "")).strip(), url=str(raw.get("url", "")).strip(),
                    kind=str(raw.get("kind", "")), notes=str(raw.get("notes", "")))
    if not source.name or source.kind not in SOURCE_KINDS:
        _fail(agency_id, f"출처 이름과 종류({', '.join(sorted(SOURCE_KINDS))})가 필요합니다.")
    if urlsplit(source.url).scheme != "https" or not host_in(_url_host(source.url), domains):
        _fail(agency_id, f"출처 URL은 기관 도메인의 https 주소여야 합니다: {source.url}")
    return source


def _robots_exception(agency_id: str, raw: dict) -> RobotsException:
    paths = tuple(str(p) for p in raw.get("paths") or ())
    rule = RobotsException(paths=paths, basis=str(raw.get("basis") or "").strip(), decided_by=str(raw.get("decided_by") or "").strip(),
                           decided_at=str(raw.get("decided_at") or ""), subresources=raw.get("subresources") is True)
    if not (rule.basis and rule.decided_by):
        _fail(agency_id, "robots 예외에는 근거(basis)와 결정한 사람(decided_by)을 기록해야 합니다.")
    try:
        if date.fromisoformat(rule.decided_at) > date.today():
            raise ValueError("future")
    except ValueError:
        _fail(agency_id, "robots 예외의 decided_at은 오늘 이전의 YYYY-MM-DD 입니다.")
    # 사이트 전체를 여는 예외는 경로 예외가 아니다(그 경우는 robots: ignore 와 robots_basis 로 따로 결정한다).
    # '*'는 경로 한 마디만 대신한다(게시판 번호처럼 글마다 다른 부분). 첫 마디는 구체적이어야 한다.
    if not paths or any(not p.startswith("/") or p.strip("/*") == "" or p.split("/")[1] in ("", "*")
                        or any("*" in part and part != "*" for part in p.split("/")) for p in paths):
        _fail(agency_id, "robots 예외의 paths는 '/'로 시작하는 구체적인 경로여야 합니다('/' 전체, 첫 마디 '*', 'a*b' 같은 부분 와일드카드는 안 됩니다).")
    return rule


def _agency(raw: dict) -> Agency:
    agency_id = str(raw.get("id", ""))
    if not ID_RE.fullmatch(agency_id):
        _fail(agency_id or "?", "id는 영문 소문자·숫자·-·_ 만 씁니다.")
    name = str(raw.get("name", "")).strip()
    org_type = str(raw.get("org_type", ""))
    domains = tuple(str(d).lower() for d in raw.get("domains") or ())
    labels = _squash(" ".join([agency_id, name, str(raw.get("parent") or ""), *domains,
                               *(str(s.get("name", "")) for s in raw.get("sources") or ())]))
    if org_type in EXCLUDED_ORG_TYPES or any(k in labels for k in EXCLUDED_KEYWORDS):
        _fail(agency_id, "특수전·군 정보 조직은 수집 범위에서 제외합니다.")
    verified_at = str(raw.get("verified_at") or "")
    robots = str(raw.get("robots", "enforce"))
    robots_basis = str(raw.get("robots_basis") or "").strip()
    try:
        min_delay = float(raw.get("min_delay_sec", 1.0))
        if verified_at and date.fromisoformat(verified_at) > date.today():
            raise ValueError("future")
    except (TypeError, ValueError):
        _fail(agency_id, "verified_at은 오늘 이전의 YYYY-MM-DD, min_delay_sec은 숫자여야 합니다.")
    checks = [(bool(name), "name이 필요합니다."),
              (org_type in ORG_TYPES, f"org_type: {', '.join(sorted(ORG_TYPES))}"),
              (raw.get("branch") in BRANCHES, f"branch: {', '.join(sorted(BRANCHES))}"),
              (isinstance(raw.get("enabled", False), bool), "enabled는 true 또는 false 입니다."),
              (bool(domains) and all(DOMAIN_RE.fullmatch(d) for d in domains), "domains는 스킴 없는 호스트 이름 목록입니다."),
              (not any(d in PUBLIC_SUFFIXES for d in domains), "domains에는 기관 고유 도메인을 적습니다(go.kr 같은 대역 불가)."),
              (math.isfinite(min_delay) and MIN_DELAY_FLOOR <= min_delay <= MAX_DELAY,
               f"min_delay_sec은 {MIN_DELAY_FLOOR}~{MAX_DELAY} 사이입니다."),
              (robots in ROBOTS_MODES, "robots는 enforce 또는 ignore 입니다."),
              (robots == "enforce" or bool(robots_basis), "robots 예외에는 근거(robots_basis)를 기록해야 합니다."),
              (not raw.get("enabled") or bool(verified_at), "확인일(verified_at)이 없는 기관은 enabled로 둘 수 없습니다.")]
    for ok, message in checks:
        if not ok:
            _fail(agency_id, message)
    return Agency(id=agency_id, name=name, parent=str(raw.get("parent") or ""), branch=raw["branch"], org_type=org_type,
                  domains=domains, sources=tuple(_source(agency_id, domains, s) for s in raw.get("sources") or ()),
                  enabled=bool(raw.get("enabled", False)), verified_at=verified_at, min_delay_sec=min_delay,
                  robots=robots, robots_basis=robots_basis, notes=str(raw.get("notes") or ""),
                  robots_exceptions=tuple(_robots_exception(agency_id, r) for r in raw.get("robots_exceptions") or ()))


def load_registry(path: Path | None = None) -> tuple[Agency, ...]:
    try:
        data = json.loads((path or DEFAULT_PATH).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"기관 레지스트리를 읽을 수 없습니다: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"기관 레지스트리 JSON 형식 오류: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("agencies"), list):
        raise ValueError("기관 레지스트리에는 agencies 목록이 필요합니다.")
    try:
        agencies = tuple(_agency(raw) for raw in data["agencies"])
    except (AttributeError, TypeError, KeyError) as exc:
        raise ValueError(f"기관 레지스트리 항목의 형식이 올바르지 않습니다: {exc!r}") from exc
    ids = [a.id for a in agencies]
    if len(ids) != len(set(ids)):
        raise ValueError("기관 레지스트리 오류: id가 중복됩니다.")
    return agencies


def enabled_hosts(registry: tuple[Agency, ...]) -> frozenset[str]:
    return frozenset(d for a in registry if a.enabled for d in a.domains)


def crawl_hosts(registry: tuple[Agency, ...]) -> frozenset[str]:
    """수집기가 접근해도 되는 호스트: 켜진 기관의 도메인과 CRAWL_ALLOWED_HOSTS 로 임시 추가한 호스트."""
    extra = {h.strip().lower() for h in os.getenv("CRAWL_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return enabled_hosts(registry) | extra


def agency_for_url(registry: tuple[Agency, ...], url: str) -> Agency | None:
    """가장 구체적인(긴) 도메인이 일치하는 기관."""
    host = _url_host(url)
    matches = [(len(d), a) for a in registry for d in a.domains if host and host_in(host, (d,))]
    return max(matches, key=lambda m: m[0])[1] if matches else None


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] != "validate":
        sys.exit(__doc__)
    registry = load_registry(Path(sys.argv[2]) if len(sys.argv) > 2 else None)
    for agency in registry:
        print(f"{'켜짐' if agency.enabled else '꺼짐'}  {agency.id:<12} {agency.name}  출처 {len(agency.sources)}개  "
              f"robots={agency.robots}  확인일 {agency.verified_at or '확인 필요'}")
    print(f"기관 {len(registry)}개, 수집 허용 호스트: {', '.join(sorted(enabled_hosts(registry))) or '없음'}")


if __name__ == "__main__":
    main()

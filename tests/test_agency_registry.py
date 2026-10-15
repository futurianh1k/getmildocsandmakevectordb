"""기관 레지스트리: 형식 검증, 허용 호스트, 범위 제외 규칙."""
from __future__ import annotations

import json
import unicodedata

import pytest

import agency_registry as reg


def entry(**over):
    base = {"id": "mnd", "name": "국방부", "parent": "", "branch": "공통", "org_type": "ministry",
            "domains": ["mnd.go.kr"], "enabled": True, "verified_at": "2026-10-11",
            "sources": [{"name": "정책자료집", "url": "https://www.mnd.go.kr/mnd/173/subview.do", "kind": "board"}]}
    return {**base, **over}


def write(tmp_path, *entries):
    path = tmp_path / "agencies.json"
    path.write_text(json.dumps({"version": 1, "agencies": list(entries)}, ensure_ascii=False), encoding="utf-8")
    return path


def test_bundled_registry_is_valid_and_contains_mnd():
    registry = reg.load_registry()
    assert "mnd.go.kr" in {d for a in registry for d in a.domains}
    assert all(a.verified_at for a in registry if a.enabled)


def test_load_returns_immutable_agencies(tmp_path):
    (agency,) = reg.load_registry(write(tmp_path, entry()))
    assert agency.id == "mnd" and agency.sources[0].kind == "board" and agency.robots == "enforce"
    with pytest.raises(AttributeError):
        agency.enabled = False


def test_enabled_hosts_skip_disabled(tmp_path):
    registry = reg.load_registry(write(tmp_path, entry(), entry(id="dapa", name="방위사업청", domains=["dapa.go.kr"],
                                                               enabled=False, sources=[])))
    assert reg.enabled_hosts(registry) == frozenset({"mnd.go.kr"})


def test_agency_for_url_matches_subdomains_only(tmp_path):
    registry = reg.load_registry(write(tmp_path, entry()))
    assert reg.agency_for_url(registry, "https://www.mnd.go.kr/x").id == "mnd"
    assert reg.agency_for_url(registry, "https://mnd.go.kr.evil.example/") is None
    assert reg.agency_for_url(registry, "not a url") is None


@pytest.mark.parametrize("over", [
    {"id": "MND bad"},
    {"domains": []},
    {"domains": ["https://mnd.go.kr"]},
    {"org_type": "unknown"},
    {"branch": "우주군"},
    {"verified_at": "어제"},
    {"enabled": True, "verified_at": ""},                      # 확인하지 않은 출처는 켤 수 없다
    {"sources": [{"name": "x", "url": "http://www.mnd.go.kr/x", "kind": "board"}]},   # https만
    {"sources": [{"name": "x", "url": "https://other.example/x", "kind": "board"}]},  # 기관 도메인 밖
    {"sources": [{"name": "x", "url": "https://www.mnd.go.kr/x", "kind": "ftp"}]},
    {"robots": "ignore"},                                       # 근거 없는 robots 예외
    {"min_delay_sec": 0.01},
    {"min_delay_sec": float("inf")},
    {"min_delay_sec": 3600},
    {"enabled": "false"},                                       # 문자열은 참으로 읽히면 안 된다
    {"enabled": 1},
    {"domains": ["go.kr"]},                                     # 기관 하나가 아니라 대역 전체
    {"domains": ["mil.kr"]},
    {"domains": ["mnd.go.kr\n"]},
    {"id": "mnd\n"},
    {"verified_at": "2999-01-01"},
    {"branch": ["공통"]},
    {"sources": ["not-a-dict"]},
])
def test_invalid_entries_rejected(tmp_path, over):
    with pytest.raises(ValueError):
        reg.load_registry(write(tmp_path, entry(**over)))


def test_ordinary_names_are_not_mistaken_for_excluded_units(tmp_path):
    ok = entry(name="한국국방연구원", sources=[
        {"name": "국방정보사이트", "url": "https://www.mnd.go.kr/a", "kind": "page"},
        {"name": "Artificial Intelligence 연구자료", "url": "https://www.mnd.go.kr/b", "kind": "board"}])
    assert reg.load_registry(write(tmp_path, ok))


def test_missing_or_malformed_file_is_a_value_error(tmp_path):
    with pytest.raises(ValueError):
        reg.load_registry(tmp_path / "none.json")
    for text in ["{not json", "[]", '{"agencies": ["x"]}', '{"agencies": {}}']:
        path = tmp_path / "bad.json"
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            reg.load_registry(path)


def test_most_specific_domain_wins(tmp_path):
    registry = reg.load_registry(write(tmp_path, entry(), entry(id="army", name="육군본부", branch="육군",
                                                               org_type="service_hq", domains=["army.mnd.go.kr"], sources=[])))
    assert reg.agency_for_url(registry, "https://www.army.mnd.go.kr/x").id == "army"
    assert reg.agency_for_url(registry, "https://www.mnd.go.kr/x").id == "mnd"


def test_crawl_hosts_adds_env_hosts(tmp_path, monkeypatch):
    registry = reg.load_registry(write(tmp_path, entry()))
    monkeypatch.delenv("CRAWL_ALLOWED_HOSTS", raising=False)
    assert reg.crawl_hosts(registry) == frozenset({"mnd.go.kr"})
    monkeypatch.setenv("CRAWL_ALLOWED_HOSTS", "127.0.0.1, Archive.Example.org")
    assert reg.crawl_hosts(registry) == frozenset({"mnd.go.kr", "127.0.0.1", "archive.example.org"})


def test_duplicate_ids_rejected(tmp_path):
    with pytest.raises(ValueError):
        reg.load_registry(write(tmp_path, entry(), entry()))


def test_robots_exception_needs_recorded_basis(tmp_path):
    (agency,) = reg.load_registry(write(tmp_path, entry(robots="ignore", robots_basis="2026-10-11 담당자 서면 허가")))
    assert agency.robots == "ignore"


@pytest.mark.parametrize("over", [
    {"org_type": "special_operations"}, {"org_type": "intelligence"},
    {"name": "육군특수전사령부", "org_type": "command"}, {"name": "국군정보사령부", "org_type": "command"},
    {"name": "해군특수전전단(UDT/SEAL)", "org_type": "command"},
    {"name": "육군 특수 전사령부", "org_type": "command"},                      # 띄어쓰기
    {"name": unicodedata.normalize("NFD", "육군특수전사령부"), "org_type": "command"},  # 자모 분리
    {"name": "Defense Intelligence Agency", "org_type": "other"},
    {"name": "예하부대", "parent": "특수전사령부", "org_type": "command"},
    {"name": "국군방첩사령부", "org_type": "command"},
    {"sources": [{"name": "정보사령부 소개", "url": "https://www.mnd.go.kr/x", "kind": "page"}]},
])
def test_special_operations_and_intelligence_are_out_of_scope(tmp_path, over):
    with pytest.raises(ValueError, match="범위"):
        reg.load_registry(write(tmp_path, entry(**over)))


# ---- 경로 단위 robots.txt 예외: 운영자가 결정하고 근거를 기록한 게시판만 연다 ------------------------

EXCEPTION = {"paths": ["/mnd/74/subview.do", "/bbs/mnd/2/", "/bbs/mnd/*/*/download.do"], "basis": "운영자 결정: 내부 질의응답 근거 자료", "decided_by": "admin",
             "decided_at": "2026-10-14", "subresources": True}


def test_a_path_exception_records_who_decided_why_and_what(tmp_path):
    agency = reg.load_registry(write(tmp_path, entry(robots_exceptions=[EXCEPTION])))[0]
    rule = agency.robots_exceptions[0]
    assert (rule.paths, rule.decided_by, rule.decided_at, rule.subresources) == (("/mnd/74/subview.do", "/bbs/mnd/2/", "/bbs/mnd/*/*/download.do"), "admin", "2026-10-14", True)
    assert agency.robots == "enforce"                                     # 나머지 경로는 그대로 robots.txt 를 따른다


@pytest.mark.parametrize("bad", [
    {"basis": ""}, {"decided_by": ""}, {"decided_at": "2099-01-01"}, {"decided_at": "어제"},
    {"paths": []}, {"paths": ["/"]}, {"paths": ["mnd/74"]}, {"paths": ["/*"]}, {"paths": ["/*/mnd/"]}, {"paths": ["/bbs/mnd/2*/"]},
])
def test_a_path_exception_without_a_record_or_opening_the_whole_site_is_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        reg.load_registry(write(tmp_path, entry(robots_exceptions=[{**EXCEPTION, **bad}])))

"""답변 보호 장치: 글자가 깨진 근거 제외, 근거와 겹치지 않는 인용 문장 표시."""
from __future__ import annotations

import pytest

import ai_transport
import rag_answer
import text_quality
from test_report_answer import engine, hit, runtime

GARBLED_CJK = "o䄳㺔㾻䌇㵽䁇䅤㿎㪁o䅤䀶䋧o䅤䃔㯡㫠㼂㷍䁼䁌㩁㻛䌝 o䌈㮑䉢䀘䇿䅖㪈㴀㯚㼭㼩㩃䁼䁥㩁㼩䌝㷅䃔䍆䉁䂄䂄䋣"
GARBLED_MIXED = "■ ਹ੤ ׳ӟҵࠛ õଷ৊؂࢜ ঻ੋ ׀ҵգଷрೣ ࣽ ੕थצװ ੤ӟࠄޘਖ਼рળܵ ഇ੦י࢐঺੆ౢ ࣁ࢜ ઼ ੋ ܘҌ੕਷ݶ࠙࠙ р೥ԍଷ৊ рנ೦צװ"


@pytest.mark.parametrize("text", [GARBLED_CJK, GARBLED_MIXED, "�" * 30 + "가나다", "" * 10])
def test_broken_text_layers_are_detected(text):
    assert text_quality.is_garbled(text)


@pytest.mark.parametrize("text", [
    "북한 특수작전군 병력은 20만여 명으로 평가된다.",
    "■ 第1項 駐韓美軍의 減縮 및 役割變更 … 197 ■ 第2項 防衛費 分擔 … 199",          # 국한문 혼용
    "수상전(3장1절1항) ……………………………………………… 46 수임군부대 ……………… 47",               # 목차 점선
    "구분 | 2020 | 2021 | 2022\n병장 | 540,900 | 608,500 | 676,100 (단위: 원) ①②③ ※ → α β ㎞ ㈜",
    "Defense Innovation 4.0 — AI-based force (K-2, F-35A)", "", "   ", "짧다",
    "国防 こくぼう ミサイル",                                                              # 다른 언어의 정상 글
])
def test_normal_text_is_not_flagged(text):
    assert not text_quality.is_garbled(text)


def test_garbled_sources_are_dropped_before_the_model_sees_them(monkeypatch):
    seen = {}

    def fake_chat(route, messages, max_tokens, metrics, operation="chat"):
        seen["user"] = messages[1]["content"]
        return {"choices": [{"message": {"content": "AI 과학기술 강군 육성이 목표다. [1]"}}]}

    monkeypatch.setattr(ai_transport, "chat", fake_chat)
    eng = engine([hit(1, GARBLED_CJK), hit(2, "국방혁신 4.0 추진으로 AI 과학기술 강군을 육성한다."), hit(3, GARBLED_MIXED)])
    res = eng.answer("국방혁신 4.0의 목표는?", runtime=runtime(), style="report")
    assert [s["n"] for s in res["sources"]] == [1] and "AI 과학기술" in res["sources"][0]["text"]
    assert res["unreadable_sources"] == 2
    assert "䄳" not in seen["user"] and "[1] 2022년 국방백서" in seen["user"]     # 번호는 남은 근거 기준으로 다시 매긴다


def test_all_garbled_means_not_found_without_calling_the_model(monkeypatch):
    monkeypatch.setattr(ai_transport, "chat", lambda *a, **k: pytest.fail("모델을 부르면 안 된다"))
    res = engine([hit(1, GARBLED_CJK)]).answer("질문?", runtime=runtime(), style="report")
    assert res["answer"] == rag_answer.NOT_FOUND and res["unreadable_sources"] == 1


SOURCES = [{"n": 1, "title": "2022년 국방백서", "section_path": "북한 군사력",
            "text": "북한 특수작전군 병력은 20만여 명으로 평가된다. 전시 전·후방 지역에 침투하여 주요 시설을 타격한다."},
           {"n": 2, "title": "2022년 국방백서", "section_path": "", "text": "북한은 전차 4,300여 대를 보유하고 있다."}]


def test_claims_supported_by_their_cited_source_pass():
    answer = ("## 북한 특수작전군 규모\n\n**핵심 요약** 북한 특수작전군 병력은 20만여 명으로 평가된다. [1]\n\n"
              "### 임무\n- 전시에 전·후방 지역으로 침투해 주요 시설을 타격한다. [1]\n\n"
              "| 구분 | 보유량 |\n|---|---|\n| 전차 | 4,300여 대 [2] |\n")
    assert rag_answer.weak_citations(answer, SOURCES) == []


def test_claims_with_no_overlap_with_the_cited_source_are_flagged():
    answer = ("**핵심 요약** 북한 특수작전군 병력은 20만여 명으로 평가된다. [1]\n\n"
              "- 디지털 전환을 통한 국방 체계의 혁신과 양자 기술 융합을 추진한다. [1]\n"
              "- 인공지능 전문 인력 양성과 로봇 기술 적용을 확대한다. [2]\n")
    flagged = rag_answer.weak_citations(answer, SOURCES)
    assert [f["cited"] for f in flagged] == [[1], [2]]
    assert flagged[0]["text"].startswith("디지털 전환") and "[1]" not in flagged[0]["text"]


def test_claim_is_checked_against_all_sources_it_cites_and_short_lines_are_skipped():
    answer = "- 병력 20만여 명, 전차 4,300여 대를 보유한다. [1][2]\n- 요약 [1]\n### 참고 [2]\n인용 없는 문장은 검사하지 않는다."
    assert rag_answer.weak_citations(answer, SOURCES) == []


def test_weak_citations_are_reported_in_the_result(monkeypatch):
    text = "- 디지털 전환을 통한 국방 체계의 혁신과 양자 기술 융합을 추진한다. [1]"
    monkeypatch.setattr(ai_transport, "chat", lambda *a, **k: {"choices": [{"message": {"content": text}}]})
    res = engine().answer("질문?", runtime=runtime(), style="report")
    assert [w["cited"] for w in res["weak_citations"]] == [[1]]


def test_report_prompt_tells_the_model_what_to_do_with_thin_evidence():
    report = rag_answer.system_prompt("report")
    assert "읽을 수 없" in report and "일부에만 답하면 확인되는 부분만 답하고" in report   # 부족한 근거는 1번 규칙이 다룬다


def test_numbers_in_a_comma_separated_list_are_checked_without_the_comma():
    source = ["구분 | 병장 | 상병 | 일병\n1970 | 900 | 800 | 700\n1971 | 1,030 | 920 | 800"]
    assert rag_answer.unverified_numbers("1970년: 병장 900, 상병 800, 일병 700 [1]\n1971년: 병장 1,030, 상병 920", source) == []
    assert rag_answer.unverified_numbers("병장 950, 상병 1,040 [1]", source) == ["950", "1,040"]


def test_spare_context_goes_to_long_sources_without_growing_the_total():
    from rag_answer import fit_context
    long_table, short = "가" * 1200, "나" * 300
    assert [len(t) for t in fit_context([long_table, short, long_table], 1000)] == [1200, 300, 1200]   # 남는 700자를 나눠 쓴다
    assert [len(t) for t in fit_context([long_table, long_table], 1000)] == [1000, 1000]               # 남는 몫이 없으면 그대로 자른다
    assert [len(t) for t in fit_context(["가" * 3000, short], 1000)] == [1700, 300]

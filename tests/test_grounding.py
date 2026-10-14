"""책임 있는 답변: 근거가 없으면 모른다고 답한다. 지시문으로 요구하고, 생성 전(관련도)·생성 후(인용)에 코드로 막는다."""
from __future__ import annotations

import pytest

import ai_transport
import chat_history
import rag_answer
from rag_settings import RagSettings
from test_report_answer import engine, hit, runtime

RERANKER = {"provider": "transformers", "model": "Qwen/Qwen3-Reranker-0.6B", "endpoint": "http://127.0.0.1:8410/v1"}


def replying(monkeypatch, content):
    calls = []

    def fake_chat(route, messages, max_tokens, metrics, operation="chat"):
        calls.append(messages)
        return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

    monkeypatch.setattr(ai_transport, "chat", fake_chat)
    return calls


@pytest.mark.parametrize("style", ["brief", "report"])
def test_the_prompt_spells_out_what_the_assistant_must_not_do(style):
    prompt = rag_answer.system_prompt(style)
    for rule in ["틀린 답보다", "일반 상식", "추측", "일부에만 답하면", "근거 번호를 붙일 수 없는 내용은 쓰지 않는다",
                 "새로 계산하거나 추정", "전제가 근거와 다르면", "자기 의견을 덧붙이지 않는다", rag_answer.NOT_FOUND]:
        assert rule in prompt


def test_low_relevance_sources_are_not_sent_to_the_model(monkeypatch):
    calls = replying(monkeypatch, "아무 답 [1]")
    eng = engine([hit(1, rerank=0.01), hit(2, rerank=0.004)])
    res = eng.answer("오늘 서울 날씨는?", runtime=runtime(rerank=RERANKER), style="report")
    assert calls == [] and res["answer"] == rag_answer.NOT_FOUND and res["sources"] == []
    assert res["refusal"] == "low_relevance"


def test_relevant_sources_pass_the_gate(monkeypatch):
    calls = replying(monkeypatch, "20만여 명이다. [1]")
    eng = engine([hit(1, rerank=0.99), hit(2, rerank=0.02)])
    res = eng.answer("병력 규모는?", runtime=runtime(rerank=RERANKER), style="report")
    assert len(calls) == 1 and res["cited"] == [1] and res["refusal"] == ""


@pytest.mark.parametrize("hits,tuning", [
    ([hit(1), hit(2)], RagSettings()),                                     # 리랭커를 쓰지 않으면 점수의 뜻이 달라 적용하지 않는다
    ([hit(1, rerank=0.01)], RagSettings(min_relevance=0)),                # 0이면 끈다
])
def test_the_gate_applies_only_to_reranker_scores_and_can_be_turned_off(monkeypatch, hits, tuning):
    calls = replying(monkeypatch, "20만여 명이다. [1]")
    res = engine(hits).answer("병력 규모는?", runtime=runtime(tuning=tuning), style="report")
    assert len(calls) == 1 and res["refusal"] == ""


@pytest.mark.parametrize("reply", ["병력은 20만 명 정도로 알려져 있다.", "병력은 20만 명이다. [7]", ""])
def test_an_answer_without_a_valid_citation_is_withheld(monkeypatch, reply):
    replying(monkeypatch, reply)
    res = engine().answer("병력 규모는?", runtime=runtime(), style="report")
    assert res["answer"] == rag_answer.NOT_FOUND and res["refusal"] == "uncited" and res["withheld"] == reply
    assert res["cited"] == [] and res["unverified"] == [] and res["weak_citations"] == []


def test_not_found_from_the_model_is_not_a_refusal(monkeypatch):
    replying(monkeypatch, rag_answer.NOT_FOUND)
    res = engine().answer("병력 규모는?", runtime=runtime(), style="report")
    assert res["answer"] == rag_answer.NOT_FOUND and res["refusal"] == "" and res["withheld"] == ""


def test_sentences_without_a_citation_are_flagged(monkeypatch):
    reply = "\n".join([
        "## 북한 특수작전군",
        "**핵심 요약** 북한 특수작전군은 20만여 명이다. [1]",
        "- 전차는 매우 많은 것으로 널리 알려져 있다.",
        "| 구분 | 2022 |",
        "|---|---|",
        "- 2030년 병력은 제공된 자료에서 확인할 수 없습니다.",
        "### 참고 및 한계",
        "- 2022년 국방백서 기준이며 이후 변화는 반영되지 않았다.",
    ])
    replying(monkeypatch, reply)
    res = engine().answer("병력 규모는?", runtime=runtime(), style="report")
    assert res["answer"] == reply and res["refusal"] == ""
    assert res["uncited"] == ["전차는 매우 많은 것으로 널리 알려져 있다."]


def test_streamed_answers_get_the_same_checks(monkeypatch):
    monkeypatch.setattr(ai_transport, "chat_stream", lambda *a, **k: iter(["병력은 ", "많다고 알려져 있다."]))
    events = list(engine().answer_stream("병력 규모는?", runtime=runtime(), style="report"))
    done = events[-1]
    assert done["event"] == "done" and done["answer"] == rag_answer.NOT_FOUND
    assert (done["refusal"], done["withheld"]) == ("uncited", "병력은 많다고 알려져 있다.")


def test_refusals_and_withheld_answers_are_kept_for_review(tmp_path):
    store = chat_history.ChatHistoryStore(tmp_path / "h.db")
    result = {"answer": rag_answer.NOT_FOUND, "sources": [], "refusal": "uncited", "withheld": "지어낸 답", "uncited": []}
    turn = store.get(store.record({"question": "병력 규모는?"}, result, {}))
    assert (turn["status"], turn["refusal"], turn["withheld"]) == ("not_found", "uncited", "지어낸 답")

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
    assert not any(e["event"] == "delta" for e in events)


def test_stream_buffers_until_a_valid_citation_and_handles_split_numbers(monkeypatch):
    pieces = iter(["초안이다. [99]", " 병력은 20만여 명이다. [", "1", "]", " 이후 내용이다. [1]"])
    monkeypatch.setattr(ai_transport, "chat_stream", lambda *a, **k: pieces)
    events = engine().answer_stream("병력 규모는?", runtime=runtime())
    assert next(events)["event"] == "sources"
    first = next(events)
    assert first == {"event": "delta", "text": "초안이다. [99] 병력은 20만여 명이다. [1]"}
    assert next(events) == {"event": "delta", "text": " 이후 내용이다. [1]"}
    assert next(events)["refusal"] == ""


def test_refusals_and_withheld_answers_are_kept_for_review(tmp_path):
    store = chat_history.ChatHistoryStore(tmp_path / "h.db")
    result = {"answer": rag_answer.NOT_FOUND, "sources": [], "refusal": "uncited", "withheld": "지어낸 답", "uncited": []}
    turn = store.get(store.record({"question": "병력 규모는?"}, result, {}))
    assert (turn["status"], turn["refusal"], turn["withheld"]) == ("not_found", "uncited", "지어낸 답")


# ---- 문맥 맞추기: 넘치면 지시문이 잘려 '모른다' 규칙이 사라진다 --------------------------------

def seen_prompt(monkeypatch, content="20만여 명이다. [1]"):
    seen = []

    def fake_chat(route, messages, max_tokens, metrics, operation="chat"):
        seen.append({"system": messages[0]["content"], "user": messages[-1]["content"], "max_tokens": max_tokens})
        return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    monkeypatch.setattr(ai_transport, "chat", fake_chat)
    return seen


def test_sources_are_trimmed_so_the_rules_always_fit_the_local_model(monkeypatch):
    seen = seen_prompt(monkeypatch)
    long_text = "병사 봉급은 계급별로 단계적으로 인상되었다. " * 120                       # 근거 하나에 약 3,000자
    hits = [hit(n, text=long_text) for n in range(1, 21)]
    rt = runtime(context_chars=2000, max_tokens=2500)
    rt["chat"] = {**rt["chat"], "context": 8192}
    res = engine(hits).answer("병사 봉급은?", k=20, runtime=rt, style="report")
    sent = seen[0]
    estimated = (len(sent["system"]) + len(sent["user"])) * rag_answer.GUARD_TOKENS_PER_CHAR + rag_answer.TEMPLATE_TOKENS
    assert estimated + sent["max_tokens"] <= 8192                                         # 지시문이 잘리지 않는다
    assert sent["system"] == rag_answer.system_prompt("report")
    trimmed = res["context_trimmed"]
    assert trimmed["dropped"] > 0 and trimmed["per_source_chars"] >= rag_answer.MIN_SOURCE_CHARS
    assert len(res["sources"]) == 20 - trimmed["dropped"]                                  # 번호가 실제로 준 근거와 맞는다
    assert [s["n"] for s in res["sources"]] == list(range(1, len(res["sources"]) + 1))


def test_nothing_is_trimmed_when_it_fits_or_the_context_is_unknown(monkeypatch):
    seen_prompt(monkeypatch)
    rt = runtime()
    rt["chat"] = {**rt["chat"], "context": 8192}
    assert engine().answer("병력 규모는?", runtime=rt, style="report")["context_trimmed"] == {}
    api = runtime()
    api["chat"] = {**api["chat"], "provider": "api"}                                       # API 모델은 문맥이 크고 크기를 모른다
    hits = [hit(n, text="가" * 3000) for n in range(1, 21)]
    assert engine(hits).answer("병력 규모는?", k=20, runtime=api, style="report")["context_trimmed"] == {}


@pytest.mark.parametrize("style", ["brief", "report"])
@pytest.mark.parametrize("max_tokens", [8192, 16000])
def test_generation_is_rejected_when_the_output_budget_cannot_fit(monkeypatch, style, max_tokens):
    calls = replying(monkeypatch, "20만여 명이다. [1]")
    rt = runtime(max_tokens=max_tokens)
    rt["chat"] = {**rt["chat"], "context": 8192}
    with pytest.raises(ValueError, match="답변 길이 상한"):
        engine().answer("병력 규모는?", runtime=rt, style=style)
    assert not calls


def test_validation_uses_only_the_text_actually_sent_to_the_model(monkeypatch):
    seen = seen_prompt(monkeypatch, "병력은 999,999명이다. [1]")
    full_text = "국방 정책과 병력 현황에 대한 설명이다. " * 100 + "병력은 999,999명이다."
    result = engine([hit(1, full_text)]).answer("병력 규모는?", runtime=runtime(context_chars=200))
    assert "999,999" not in seen[0]["user"]
    assert result["unverified"] == ["999,999명"]
    source = result["sources"][0]
    assert source["text"] == full_text and source["context_text"] in seen[0]["user"]


def test_the_budget_estimate_uses_the_measured_token_rate():
    import rag_settings
    assert rag_settings.TOKENS_PER_CHAR >= 0.7                                            # 실측 0.64~0.76 토큰/자(qwen3:14b, 2026-10-14)
    rows = rag_settings.budget(rag_settings.RagSettings(), local=True, context_tokens=8192,
                               prompt_chars={k: len(v) for k, v in rag_answer.STYLES.items()})
    assert all(r["fits"] for r in rows)                                                    # 기본 설정은 로컬 문맥에 들어간다


# ---- 불확실하면 모른다 ---------------------------------------------------------------------

@pytest.mark.parametrize("style", ["brief", "report"])
def test_the_prompt_says_to_refuse_when_unsure(style):
    prompt = rag_answer.system_prompt(style)
    for rule in ["확실히 답할 수 없으면", "다른 대상·연도·조건", "어느 쪽이 맞는지", "뜻이 분명하지 않으면", "짐작으로 채우지 않는다"]:
        assert rule in prompt


def test_guessing_words_the_sources_do_not_use_are_flagged(monkeypatch):
    reply = "\n".join(["병력은 20만여 명이다. [1]",
                       "앞으로는 더 늘어날 것으로 보인다. [1]",
                       "전차는 아마 4,300여 대일 것이다. [2]",
                       "2030년까지 인상될 것으로 예상된다. [3]"])
    replying(monkeypatch, reply)
    hits = [hit(1), hit(2, "전차 4,300여 대를 보유한다."), hit(3, "병 봉급은 2030년까지 인상될 것으로 예상된다.")]
    res = engine(hits).answer("병력 규모는?", runtime=runtime(), style="report")
    assert res["speculative"] == ["앞으로는 더 늘어날 것으로 보인다.", "전차는 아마 4,300여 대일 것이다."]   # 근거에 있는 '예상된다'는 짐작이 아니다

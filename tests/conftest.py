import pytest


@pytest.fixture(autouse=True)
def isolated_chat_history(tmp_path, monkeypatch):
    """질의응답 API 테스트가 실제 data/chat-history.db 에 기록을 남기지 않게 한다."""
    import chat_history
    store = chat_history.ChatHistoryStore(tmp_path / "chat-history.db")
    monkeypatch.setattr(chat_history, "store", store)
    return store


@pytest.fixture(autouse=True)
def isolated_eval_store(isolated_chat_history, monkeypatch):
    import eval_cases
    store = eval_cases.EvalStore(isolated_chat_history.path)
    monkeypatch.setattr(eval_cases, "store", store)
    return store

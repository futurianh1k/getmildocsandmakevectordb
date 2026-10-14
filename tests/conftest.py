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


@pytest.fixture(autouse=True)
def isolated_accounts(tmp_path, monkeypatch):
    """계정 저장소를 임시 파일로 바꾼다. 계정이 없으므로 기존 테스트는 로그인 없이 동작한다."""
    import accounts
    store = accounts.AccountStore(tmp_path / "users.db")
    monkeypatch.setattr(accounts, "store", store)
    monkeypatch.setattr(accounts, "throttle", accounts.LoginThrottle())
    return store


@pytest.fixture(autouse=True)
def test_client_counts_as_local(monkeypatch):
    """TestClient 는 Host 가 testserver 다. 계정 없는 설치를 로컬에서 여는 것으로 보게 한다."""
    import security
    monkeypatch.setattr(security, "LOOPBACK_HOSTS", security.LOOPBACK_HOSTS | {"testserver", "testclient"})

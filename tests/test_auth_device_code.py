from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

msal = pytest.importorskip("msal")
exchangelib = pytest.importorskip("exchangelib")

from src.auth import AuthHandler, O365DeviceCodeCredentials
from src.ews_client import EWSClient
from src.ews_workers import tool_deadline
from src.exceptions import AuthenticationError, ToolTimeoutError


class FakeCache:
    has_state_changed = False

    def deserialize(self, value):
        self.loaded = value

    def serialize(self):
        return '{"Cache": {}}'


class FakeApp:
    def __init__(self, results, accounts):
        self.results = iter(results)
        self.accounts = accounts
        self.silent_calls = 0
        self.device_calls = 0

    def get_accounts(self):
        return self.accounts

    def acquire_token_silent(self, scopes, account):
        self.silent_calls += 1
        return next(self.results)

    def initiate_device_flow(self, scopes):
        return {"user_code": "test-code", "message": "https://example.test code"}

    def acquire_token_by_device_flow(self, flow):
        self.device_calls += 1
        return {"access_token": "value"}


def mock_msal(monkeypatch, results, accounts):
    cache = FakeCache()
    app = FakeApp(results, accounts)
    monkeypatch.setattr(msal, "SerializableTokenCache", lambda: cache)
    monkeypatch.setattr(msal, "PublicClientApplication", lambda **kwargs: app)
    return cache, app


def make_credentials(monkeypatch, tmp_path, results, accounts):
    _, app = mock_msal(monkeypatch, results, accounts)
    credentials = O365DeviceCodeCredentials("client", "authority", str(tmp_path / "cache.json"))
    return credentials, app


def test_uses_device_flow_when_no_cached_account(monkeypatch, tmp_path, capsys):
    credentials, app = make_credentials(monkeypatch, tmp_path, [], [])

    assert credentials.access_token["access_token"] == "value"
    assert app.device_calls == 1
    assert "https://example.test" in capsys.readouterr().out
    assert (tmp_path / "cache.json").stat().st_mode & 0o777 == 0o600


def test_refresh_uses_cached_account_without_device_prompt(monkeypatch, tmp_path):
    credentials, app = make_credentials(
        monkeypatch,
        tmp_path,
        [{"access_token": "value"}],
        [{"username": "user@example.test"}],
    )

    assert app.silent_calls == 1
    assert app.device_calls == 0
    app.results = iter([{"access_token": "value"}])
    assert credentials.refresh(session=object())["access_token"] == "value"
    assert app.silent_calls == 2


@pytest.mark.parametrize("error_type", [OSError, ValueError])
def test_failed_cache_replace_preserves_prior_cache(monkeypatch, tmp_path, caplog, error_type):
    credentials, app = make_credentials(
        monkeypatch, tmp_path, [{"access_token": "first"}], [{"username": "user@example.test"}],
    )
    original = credentials.cache_path.read_bytes()
    app.results = iter([{"access_token": "second"}])
    monkeypatch.setattr(credentials.cache, "serialize", lambda: '{"Cache": {"updated": true}}')

    def fail_replace(source, destination):
        assert source.parent == destination.parent
        assert source.stat().st_mode & 0o777 == 0o600
        assert source.read_text() == '{"Cache": {"updated": true}}'
        assert destination.read_bytes() == original
        raise error_type("replace failed: sender=Example Person")

    monkeypatch.setattr("src.auth.os.replace", fail_replace)
    assert credentials.refresh()["access_token"] == "second"

    assert credentials.cache_path.read_bytes() == original
    assert credentials.access_token["access_token"] == "second"
    assert list(tmp_path.iterdir()) == [credentials.cache_path]
    assert f"Failed to write device-code token cache: {error_type.__name__}: replace failed: sender=[redacted]" in caplog.text
    assert "Example Person" not in caplog.text


def test_initial_login_keeps_token_with_unwritable_cache(monkeypatch, tmp_path, caplog):
    def fail_replace(*args):
        raise OSError("replace failed")

    monkeypatch.setattr("src.auth.os.replace", fail_replace)
    credentials, _ = make_credentials(monkeypatch, tmp_path, [], [])
    assert credentials.access_token["access_token"] == "value"
    assert list(tmp_path.iterdir()) == []
    assert "Failed to write device-code token cache" in caplog.text


def test_mailbox_accounts_share_device_code_credentials(monkeypatch):
    config = SimpleNamespace(
        ews_auth_type="o365devicecode",
        ews_device_code_client_id="client",
        ews_device_code_authority="authority",
        ews_device_code_token_cache_path="cache.json",
    )
    factory = Mock()
    monkeypatch.setattr("src.auth.O365DeviceCodeCredentials", factory)
    auth = AuthHandler(config)
    assert auth.get_credentials() is auth.get_credentials()
    factory.assert_called_once()


@pytest.fixture
def device_code_client(monkeypatch, tmp_path):
    config = SimpleNamespace(
        ews_auth_type="o365devicecode",
        ews_device_code_client_id="client",
        ews_device_code_authority="authority",
        ews_device_code_token_cache_path=str(tmp_path / "cache.json"),
        ews_worker_pool_size=4,
        ews_worker_queue_depth=1,
        ews_email="user@example.test",
        ews_impersonation_enabled=True,
    )
    auth = AuthHandler(config)
    client = EWSClient(config, auth)
    monkeypatch.setattr(client, "_create_account", auth.get_credentials)
    monkeypatch.setattr(client, "_get_impersonated_account", lambda _: auth.get_credentials())
    return client


def test_concurrent_first_calls_wait_for_silent_refresh(monkeypatch, tmp_path, device_code_client):
    cache, app = mock_msal(
        monkeypatch, [{"access_token": "cached"}], [{"username": "user@example.test"}],
    )
    (tmp_path / "cache.json").write_text('{"cached": true}')
    started = Event()
    release = Event()
    all_waiting = Event()
    acquire_token_silent = app.acquire_token_silent
    condition = device_code_client.auth_handler._device_code_ready
    condition_wait = condition.wait
    waiting = 0

    def slow_refresh(*args, **kwargs):
        started.set()
        assert release.wait(3)
        return acquire_token_silent(*args, **kwargs)

    def record_wait(timeout):
        nonlocal waiting
        waiting += 1
        if waiting == 3:
            all_waiting.set()
        return condition_wait(timeout)

    monkeypatch.setattr(app, "acquire_token_silent", slow_refresh)
    monkeypatch.setattr(condition, "wait", record_wait)
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(device_code_client.get_account)
        try:
            assert started.wait(1)
            others = [pool.submit(device_code_client.get_account) for _ in range(3)]
            assert all_waiting.wait(1)
        finally:
            release.set()
        credentials = first.result(timeout=1)
        assert all(call.result(timeout=1) is credentials for call in others)

    assert cache.loaded == '{"cached": true}'
    assert credentials.access_token["access_token"] == "cached"
    assert app.silent_calls == 1
    assert app.device_calls == 0


@pytest.mark.parametrize("target_mailbox", [None, "delegated@example.test"])
def test_account_call_fails_promptly_during_device_login(monkeypatch, device_code_client, target_mailbox):
    _, app = mock_msal(monkeypatch, [], [])
    started = Event()
    release = Event()
    initiate_device_flow = app.initiate_device_flow

    def login(scopes):
        started.set()
        assert release.wait(3)
        return initiate_device_flow(scopes)

    monkeypatch.setattr(app, "initiate_device_flow", login)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(device_code_client.get_account, target_mailbox)
        try:
            assert started.wait(1)
            second = pool.submit(device_code_client.get_account, target_mailbox)
            with pytest.raises(AuthenticationError, match="Device login pending"):
                second.result(timeout=1)
        finally:
            release.set()
        credentials = first.result(timeout=1)
    assert device_code_client.get_account(target_mailbox) is credentials
    assert app.device_calls == 1


def test_silent_refresh_wait_obeys_tool_deadline(monkeypatch, device_code_client):
    auth = device_code_client.auth_handler
    started = Event()
    release = Event()
    credentials = object()

    def slow_refresh(**kwargs):
        started.set()
        assert release.wait(3)
        return credentials

    monkeypatch.setattr("src.auth.O365DeviceCodeCredentials", slow_refresh)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(device_code_client.get_account)
        try:
            assert started.wait(1)
            deadline = tool_deadline.set(monotonic() + 0.05)
            try:
                with pytest.raises(ToolTimeoutError):
                    auth.get_credentials()
                assert not first.done()
            finally:
                tool_deadline.reset(deadline)
        finally:
            release.set()
        assert first.result(timeout=1) is credentials


def test_authentication_errors_redact_client_messages(monkeypatch, tmp_path, device_code_client):
    private = "sender=Example Person"
    with pytest.raises(AuthenticationError, match=r"authentication failed: sender=\[redacted\]$"):
        make_credentials(monkeypatch, tmp_path, [{"error_description": private}], [{}])

    credentials, app = make_credentials(monkeypatch, tmp_path, [{"access_token": "value"}], [{}])
    app.results = iter([{"error_description": private}])
    with pytest.raises(AuthenticationError, match=r"refresh failed: sender=\[redacted\]$"):
        credentials.refresh()

    factory = Mock(side_effect=RuntimeError(private))
    monkeypatch.setattr("src.auth.O365DeviceCodeCredentials", factory)
    with pytest.raises(AuthenticationError, match=r"Authentication setup failed: sender=\[redacted\]$"):
        device_code_client.get_account()

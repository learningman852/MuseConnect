from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from muse_connect import __version__, main
from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelType,
    ChatScope,
    GatewayStatus,
    MuseMessage,
    SessionBinding,
)
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseGatewayError
from muse_connect.store import StateStore
from muse_connect.web import app as web_app
from muse_connect.web.app import AppContext, create_app
from tests.test_router import (
    FakeChannel,
    FakeMuse,
    FakeSTT,
    FakeTTS,
    handled,
    inbound,
    isolated_settings,
    wait_for_sent,
)

_TOKEN = "test-admin-key"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}


class StubWatcher:
    def __init__(
        self,
        muse: MuseClient,
        store: StateStore,
        *,
        on_proactive_message,
        on_approval,
        on_auth_error,
        poll_interval=2.5,
        **_extra,
    ) -> None:
        self.muse = muse
        self.store = store
        self.on_proactive_message = on_proactive_message
        self.on_approval = on_approval
        self.on_auth_error = on_auth_error
        self.poll_interval = poll_interval
        self.polls = 0
        self.cursor = 0

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def poll_once(self) -> None:
        self.polls += 1
        for message in await self.muse.poll_main_events(self.cursor):
            if await self.store.mark_event_handled(f"main:seq:{message.seq}", "watcher"):
                await self.on_proactive_message(message)
            self.cursor = message.seq
        for approval in await self.muse.list_pending_approvals():
            if await self.store.mark_event_handled(f"approval:{approval.approval_id}", "watcher"):
                await self.on_approval(approval)


def make_context(settings: Settings) -> AppContext:
    store = StateStore(settings.db_path)
    muse = FakeMuse()
    channels = ChannelRegistry()
    channels.register(FakeChannel(ChannelType.QQ))
    router = MessageRouter(settings, muse, store, channels)
    watcher = StubWatcher(
        muse,
        store,
        on_proactive_message=router.handle_proactive_message,
        on_approval=router.handle_approval_event,
        on_auth_error=router.handle_auth_error,
    )
    return AppContext(settings, store, muse, channels, router, watcher)


@pytest.fixture
def web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, AppContext]]:
    context = make_context(isolated_settings(tmp_path, ADMIN_TOKEN=_TOKEN, ONEBOT_ENABLED=True))
    monkeypatch.setenv("MUSE_CONNECT_STATIC_DIR", str(tmp_path / "static"))

    @asynccontextmanager
    async def lifespan(_app):
        context.settings.ensure_dirs()
        await context.store.initialize()
        try:
            yield
        finally:
            await context.router.stop_outbox_worker()
            await context.store.close()

    with TestClient(create_app(context, lifespan)) as client:
        yield client, context


def test_health_and_verify_contract(web: tuple[TestClient, AppContext]) -> None:
    client, _ = web
    assert client.get("/healthz").json() == {
        "ok": True,
        "version": __version__,
        "mock_mode": True,
        "auth_required": True,
    }
    ok = client.post("/api/auth/verify", json={"token": _TOKEN})
    assert ok.status_code == 200 and ok.json() == {"ok": True, "auth_required": True}
    invalid = client.post("/api/auth/verify", json={"token": "wrong"})
    assert invalid.status_code == 401 and invalid.json() == {"detail": "Invalid admin token"}


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("GET", "/api/status", None),
        ("POST", "/api/gateway/reconnect", {}),
        ("POST", "/api/cookie", {"cookie": "anything"}),
        ("GET", "/api/chats", None),
        ("POST", "/api/chats", {"title": "新对话"}),
        ("GET", "/api/chats/messages", None),
        ("POST", "/api/chat/send", {"text": "消息"}),
        ("GET", "/api/approvals", None),
        ("POST", "/api/approvals/arbitrary/decide", {"decision": "approve"}),
        ("GET", "/api/activities", None),
        ("POST", "/api/mock/trigger", {"kind": "approval"}),
    ],
)
def test_only_bearer_auth_accepts_admin_requests_outside_events_and_media(
    web: tuple[TestClient, AppContext],
    method: str,
    url: str,
    body: dict | None,
) -> None:
    client, _ = web
    response = client.request(method, url, params={"token": _TOKEN}, json=body)
    assert response.status_code == 401 and response.json() == {"detail": "Invalid admin token"}


def test_auth_verify_limiter_prunes_expired_and_bounds_tracked_ips() -> None:
    limiter = web_app._AuthVerifyLimiter(max_failures=2, window_seconds=60, max_entries=2)
    limiter.record_failure("a", 0)
    limiter.record_failure("b", 1)
    limiter.record_failure("c", 2)
    assert set(limiter._failures) == {"b", "c"}
    limiter.succeed("b", 3)
    assert set(limiter._failures) == {"c"}
    limiter.record_failure("c", 4)
    limiter.record_failure("c", 5)
    with pytest.raises(HTTPException) as blocked:
        limiter.check("c", 6)
    assert blocked.value.status_code == 429
    assert "c" in limiter._failures
    limiter.check("d", 200)
    assert set(limiter._failures) == set()


def test_web_state_changes_require_json_content_type_body_limits_and_verify_rate_limit(
    web: tuple[TestClient, AppContext],
) -> None:
    client, _ = web
    csrf = client.put(
        "/api/settings",
        content='{"voice":{"stt_model":"csrf"}}',
        headers={**_HEADERS, "Content-Type": "text/plain"},
    )
    assert csrf.status_code == 415
    proxy_csrf = client.put(
        "/api/proxy",
        content="{}",
        headers={**_HEADERS, "Content-Type": "text/plain"},
    )
    assert proxy_csrf.status_code == 415
    tts_csrf = client.post(
        "/api/settings/tts/test",
        content="{}",
        headers={**_HEADERS, "Content-Type": "text/plain"},
    )
    assert tts_csrf.status_code == 415
    assert client.get("/api/chats/messages?limit=201", headers=_HEADERS).status_code == 422
    for _ in range(10):
        assert client.post("/api/auth/verify", json={"token": "wrong"}).status_code == 401
    assert client.post("/api/auth/verify", json={"token": "wrong"}).status_code == 429


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "testclient", "192.0.2.1"])
def test_no_implicit_console_access_even_on_loopback(tmp_path: Path, host: str) -> None:
    context = make_context(isolated_settings(tmp_path))
    with TestClient(create_app(context), base_url="http://localhost", client=(host, 50000)) as client:
        response = client.post(
            "/api/auth/verify",
            json={"token": ""},
            headers={"X-Forwarded-For": "127.0.0.1"},
        )
        direct = client.post("/api/auth/verify", json={"token": ""})
        assert client.get("/healthz").json()["auth_required"] is True
        assert client.get("/api/status").status_code == 401
        expected = "unconfigured" if host == "192.0.2.1" else "setup"
        assert client.get("/api/auth/session").json()["mode"] == expected
    assert response.status_code == 403 and "ADMIN_TOKEN" in response.json()["detail"]
    assert direct.status_code == 403


def test_console_setup_login_logout_and_restart(tmp_path: Path) -> None:
    settings = isolated_settings(tmp_path)
    headers = {"X-Muse-Console": "1"}
    credentials = {"username": "管理员", "password": "test-only long password"}
    setup = {**credentials, "setup": True}
    login = "/api/auth/login"
    with TestClient(create_app(make_context(settings)), base_url="http://localhost", headers=headers) as client:
        for extra in ({"X-Forwarded-For": "127.0.0.1"}, {"Host": "example.org"}, {"Origin": "https://bad.example"}):
            assert client.post(login, json=setup, headers=extra).status_code == 403
        assert client.post(login, json={**setup, "password": "x"}).status_code == 400
        response = client.post(login, json=setup)
        assert response.status_code == 200
        assert "HttpOnly" in response.headers["set-cookie"]
        assert "samesite=strict" in response.headers["set-cookie"].lower()
        assert credentials["password"] not in (tmp_path / "console-admin.json").read_text()
        assert client.post(login, json=setup).status_code == 403
        assert client.get("/api/auth/session").json() == {"authenticated": True, "mode": "login"}
        cookie = client.cookies["muse_console"]
        assert client.post("/api/auth/logout").is_success
        client.cookies.set("muse_console", cookie)
        assert not client.get("/api/auth/session").json()["authenticated"]
        assert client.get("/api/status").status_code == 401
    with TestClient(create_app(make_context(settings)), headers=headers) as client:
        for invalid in ({"username": "other"}, {"password": "wrong"}):
            result = client.post(login, json={**credentials, **invalid})
            assert result.status_code == 401 and credentials["password"] not in result.text
        assert client.post(login, json=credentials).is_success
        assert client.post("/api/auth/stream-ticket", json={}).is_success


def test_console_remote_login_and_csrf(tmp_path: Path) -> None:
    credentials = {"username": "operator", "password": "test-only long password"}
    headers = {"X-Muse-Console": "1"}
    remote = {"base_url": "https://console.example", "client": ("192.0.2.10", 1234)}
    settings = isolated_settings(tmp_path, ADMIN_TOKEN="change-me-to-a-strong-random-token")
    with TestClient(create_app(make_context(settings)), **remote) as client:
        assert client.post("/api/auth/login", json={**credentials, "setup": True}, headers=headers).status_code == 403
        assert client.get("/api/status", headers={"Authorization": "Bearer change-me-to-a-strong-random-token"}).status_code == 401
    settings = isolated_settings(tmp_path, ADMIN_USERNAME="operator", ADMIN_PASSWORD=credentials["password"])
    with TestClient(main.build_runtime(settings), **remote) as client:
        assert client.post("/api/auth/login", json=credentials).status_code == 403
        response = client.post("/api/auth/login", json=credentials, headers=headers)
        assert response.is_success and "Secure" in response.headers["set-cookie"]
        assert client.get("/api/status").is_success
        assert client.get("/api/compat/status").is_success
        assert client.get("/v1/models").status_code == 403
        assert client.post("/api/auth/stream-ticket", json={}).status_code == 403
        assert client.post("/api/auth/logout", headers={**headers, "Origin": "https://bad.example"}).status_code == 403
        assert client.post("/api/auth/logout", headers=headers).is_success
        assert client.get("/api/status").status_code == 401


async def test_console_stream_stops_after_logout(tmp_path: Path) -> None:
    from fastapi import Request, Response

    auth = web_app.ConsoleAuth(isolated_settings(tmp_path))
    cookie = f"muse_console={auth.sessions.issue(scope='console')}"
    request = Request({"type": "http", "headers": [(b"cookie", cookie.encode())]})
    request.state.console_auth = auth

    async def events():
        yield "before"
        yield "after"

    stream = web_app.session_stream(request, events())
    assert await anext(stream) == "before"
    auth.logout(request, Response())
    assert await anext(stream, None) is None


def test_console_session_expiry_and_rate_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    now = [0.0]
    original = web_app.StreamTicketStore.__init__

    def init(store, **kwargs):
        original(store, **kwargs, clock=lambda: now[0])

    monkeypatch.setattr(web_app.StreamTicketStore, "__init__", init)
    app = create_app(make_context(isolated_settings(tmp_path)))
    with TestClient(app, base_url="http://localhost", headers={"X-Muse-Console": "1"}) as browser:
        payload = {"username": "test", "password": "only for testing", "setup": True}
        assert browser.post("/api/auth/login", json=payload).is_success
        now[0] += 12 * 3600
        assert not browser.get("/api/auth/session").json()["authenticated"]
        for _ in range(10):
            assert browser.post("/api/auth/login", json={}).status_code == 400
        assert browser.post("/api/auth/login", json=payload).status_code == 429


def test_single_explicit_bot_uses_its_binding(tmp_path: Path) -> None:
    settings = isolated_settings(
        tmp_path, TELEGRAM_ENABLED=True, TELEGRAM_ACCOUNT_BOTS="default=explicit-bot",
        TELEGRAM_BOT_TOKEN="legacy-bot",
    )
    app = main.build_runtime(settings)
    channels = app.state.context.channels
    worker = channels.get(ChannelType.TELEGRAM, "default")
    assert worker.account_id == "default" and worker._bot_token == "explicit-bot"
    assert not app.state.accounts._owns_channel("other", ChannelType.TELEGRAM)


def test_account_connections_are_scoped_and_redacted(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from muse_connect.channels.telegram import TelegramAdapter

    settings = isolated_settings(tmp_path, ADMIN_TOKEN=_TOKEN)
    token = "123456:" + "a" * 32
    monkeypatch.setattr(TelegramAdapter, "_api", AsyncMock(return_value={"username": "demo_bot"}))
    with TestClient(main.build_runtime(settings), headers=_HEADERS) as client:
        account = client.post("/api/accounts", json={"label": "B", "cookie": "demo-user-b"}).json()["id"]
        saved = client.put(f"/api/accounts/{account}/telegram-bot", json={"bot_token": token})
        assert saved.is_success and token not in saved.text
        response = client.get("/api/account-connections")
        assert response.is_success and token not in response.text
        assert {bot["account_id"]: bot["configured"] for bot in response.json()["bots"]} == {
            "default": False, account: True,
        }
        assert client.put("/api/accounts/default/telegram-bot", json={"bot_token": token}).status_code == 400
        assert client.put("/api/proxy/pool/missing", json={"mode": "auto"}).status_code == 404


def test_account_batch_subscription_and_watchdog(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from muse_connect import account_proxy
    from tests.test_account_proxy import MOCK_YAML, FakeProc

    settings = isolated_settings(tmp_path, ADMIN_TOKEN=_TOKEN)
    app = main.build_runtime(settings)
    manager = app.state.accounts.account_proxy
    starts = []
    monkeypatch.setattr(manager, "_runner", lambda *args, **kwargs: starts.append(1) or FakeProc())
    with TestClient(app, headers=_HEADERS) as client:
        def view():
            return client.get("/api/account-connections").json()

        assert not view()["watchdog"]["enabled"]
        assert view()["watchdog"]["external"]
        assert client.put("/api/watchdog", json={"enabled": True, "recover": True}).status_code == 409
        assert client.put("/api/watchdog", json={"enabled": "yes"}).status_code == 400
        assert client.put("/api/watchdog", json={"enabled": True, "recover": False}).is_success
        assert client.post("/api/watchdog/check", json={}).json()["checked_at"]
        path = "/api/account-group"
        assert client.put(path, json={"ids": ["default"], "group": "工作"}).is_success
        assert client.put(path, json={"ids": ["default", "missing"], "group": "其他"}).status_code == 404
        assert client.put(path, json={"ids": ["default"], "group": "\n"}).status_code == 400
        assert client.get("/api/accounts").json()["accounts"][0]["group"] == "工作"
        assert client.put(path, json={"ids": ["default"], "group": ""}).is_success
        account = client.post("/api/accounts", json={"label": "B", "cookie": "demo-user-b"}).json()["id"]
        for ids in ([], ["missing"], [account, account], [{}]):
            assert client.post("/api/account-batch", json={"ids": ids, "action": "verify"}).status_code == 400
        for action in ("quota", "verify"):
            result = client.post("/api/account-batch", json={"ids": [account], "action": action})
            assert result.json()["results"] == [{"id": account, "error": ""}]
        verify = AsyncMock(side_effect=[RuntimeError("private detail"), None])
        monkeypatch.setattr(app.state.accounts, "verify", verify)
        batch = client.post("/api/account-batch", json={"ids": [account, "default"], "action": "verify"})
        assert "private" not in batch.text and [bool(row["error"]) for row in batch.json()["results"]] == [True, False]
        url = "https://example.invalid/path?token=private-source"
        path = "/api/proxy/subscription"
        assert client.put(path, json={"url": "http://localhost/"}).status_code == 400
        download = AsyncMock(return_value=MOCK_YAML)
        monkeypatch.setattr(account_proxy, "_download_subscription", download)
        saved = client.put(path, json={"url": url})
        assert saved.is_success and "private-source" not in saved.text
        assert view()["source"] == "console" and "private-source" not in str(view())
        assert b"private-source" not in manager._override.read_bytes()
        assert manager._saved_source()["url"] == url
        bindings = {"default": "日本东京 01", account: "美国洛杉矶 01"}
        for invalid in ({}, {"missing": "日本东京 01"}, {**bindings, account: "missing"}):
            assert client.post("/api/proxy/bindings", json={"bindings": invalid}).status_code == 400
        assert not starts
        assert client.post("/api/proxy/bindings", json={"bindings": bindings}).is_success
        assert len(starts) == 1 and manager.bindings == bindings
        download.return_value = MOCK_YAML.replace("日本东京 01", "another")
        assert client.put(path, json={"url": url + "2"}).status_code == 400
        assert manager._saved_source()["url"] == url and len(starts) == 1
        assert manager.proxy_url_for_account("default")
        assert view()["watchdog"]["enabled"]


def test_account_node_missing_binary_restores_binding(tmp_path: Path, monkeypatch) -> None:
    from tests.test_account_proxy import MOCK_YAML

    source = tmp_path / "nodes.yaml"
    source.write_text(MOCK_YAML, encoding="utf-8")
    settings = isolated_settings(tmp_path, ADMIN_TOKEN=_TOKEN, AIRPORT_SUBSCRIPTION_FILE=str(source))
    app = main.build_runtime(settings)

    def unavailable(*args, **kwargs):
        raise FileNotFoundError("private binary path")

    monkeypatch.setattr(app.state.accounts.account_proxy, "_runner", unavailable)
    with TestClient(app, headers=_HEADERS) as client:
        assert client.post("/api/proxy/accounts/refresh").is_success
        view = client.get("/api/account-connections").json()
        node = next(item["name"] for item in view["nodes"] if item["usable"])
        failed = client.put("/api/proxy/pool/default", json={"node": node, "manual": True})
        assert failed.status_code == 400 and "private" not in failed.text
        assert not client.get("/api/account-connections").json()["pools"]


def test_status_reports_live_config_pending_approvals_and_bindings(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    context.muse.enqueue_approval("批准", "请检查")
    assert client.portal is not None
    client.portal.call(
        context.store.upsert_binding,
        SessionBinding(
            conversation_key="qq:private:10",
            channel=ChannelType.QQ,
            chat_id="10",
            scope=ChatScope.PRIVATE,
        ),
    )
    response = client.get("/api/status", headers=_HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "version": __version__,
        "mock_mode": True,
        "gateway": context.muse.status_value.model_dump(mode="json"),
        "watcher": {
            "poll_interval_sec": 2.5,
            "last_poll_at": None,
            "last_error": None,
            "watched_sessions": 0,
            "forwarded_count": 0,
            "consecutive_failures": 0,
            "main_cursor": None,
            "has_in_flight": False,
            "skipped_drafts_count": 0,
        },
        "channels": [
            {"channel": "qq", "enabled": True, "connected": True, "detail": "Ready", "extra": {}},
            {
                "channel": "telegram",
                "enabled": False,
                "connected": False,
                "detail": "Disabled",
                "extra": {},
            },
        ],
        "media": {
            "stt_configured": False,
            "stt_model": "whisper-1",
            "tts_provider": "edge",
            "tts_configured": False,
            "tts_model": "",
            "tts_voice": "zh-CN-XiaoxiaoNeural",
            "tts_default_mode": "auto",
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
        },
        "push_targets": ["qq"],
        "proxy_configured": False,
        "proxy": {
            "enabled": False,
            "proxy_only": False,
            "default_proxy_masked": "",
            "source": "env",
        },
        "pending_approvals_count": 1,
        "active_bindings_count": 1,
    }


def test_cookie_update_validates_and_avoids_echoing_the_cookie(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    assert client.post("/api/cookie", headers=_HEADERS, json={"cookie": " "}).status_code == 400
    assert (
        client.post("/api/cookie", headers=_HEADERS, json={"cookie": "expired"}).status_code == 401
    )
    cookie = "hatch_sess=valid-sensitive-cookie"
    response = client.post("/api/cookie", headers=_HEADERS, json={"cookie": cookie})
    assert response.json() == {
        "ok": True,
        "gateway": context.muse.status_value.model_dump(mode="json"),
    }
    assert context.muse.cookies == [cookie]
    activity = client.get("/api/activities", headers=_HEADERS).json()["activities"]
    assert activity[-1]["kind"] == "auth" and cookie not in str(activity)


def test_list_and_create_sessions_including_bindings(web: tuple[TestClient, AppContext]) -> None:
    client, _ = web
    initial = client.get("/api/chats", headers=_HEADERS).json()
    assert set(initial) == {"sessions", "bindings"} and initial["bindings"] == []
    assert initial["sessions"][0] == {
        "session_id": None,
        "title": "Main Chat",
        "is_main": True,
        "updated_at_ms": 0,
        "pinned": True,
        "archived": False,
    }
    made = client.post("/api/chats", headers=_HEADERS, json={"title": "新侧边对话"}).json()
    assert made["session"]["session_id"] == "created-1" and made["session"]["title"] == "新侧边对话"
    assert client.get("/api/chats", headers=_HEADERS).json()["sessions"][-1] == made["session"]


def test_history_uses_exact_session_limit_and_public_attachment_fields(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    file = context.settings.media_dir / "demo 图.png"
    file.write_bytes(b"image")
    context.muse.histories[None] = [
        MuseMessage(
            seq=1,
            message_id="msg-1",
            text="Hello!",
            raw={"internal": "value"},
            attachments=[
                Attachment(
                    kind=AttachmentKind.IMAGE,
                    filename=file.name,
                    mime_type="image/png",
                    local_path=str(file),
                )
            ],
            created_at=datetime(2026, 12, 8, tzinfo=UTC),
        )
    ]
    response = client.get("/api/chats/messages", headers=_HEADERS)
    assert response.json() == {
        "session_id": None,
        "messages": [
            {
                "seq": 1,
                "message_id": "msg-1",
                "session_id": None,
                "role": "assistant",
                "text": "Hello!",
                "attachments": [
                    {
                        "kind": "image",
                        "filename": "demo 图.png",
                        "mime_type": "image/png",
                        "url": "/api/media/demo%20%E5%9B%BE.png",
                    }
                ],
                "choices": [],
                "credential_cards": [],
                "is_commentary": False,
                "created_at": "2026-12-08T00:00:00Z",
            }
        ],
    }
    assert (
        client.get("/api/chats/messages?session_id=&limit=3", headers=_HEADERS).json()["session_id"]
        is None
    )
    assert client.get("/api/chats/messages?session_id=side-a&limit=2", headers=_HEADERS).json() == {
        "session_id": "side-a",
        "messages": [],
    }
    assert context.muse.history_queries == [(None, 40), (None, 3), ("side-a", 2)]


def test_history_cursor_requires_auth_and_paging_support(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    url = "/api/chats/messages?before_seq=17"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=_HEADERS).status_code == 501
    for invalid in ("0", "-1", "abc"):
        assert (
            client.get(f"/api/chats/messages?before_seq={invalid}", headers=_HEADERS).status_code
            == 422
        )
    assert not context.muse.history_queries


def test_chat_send_json_and_main_chat_dedup(web: tuple[TestClient, AppContext]) -> None:
    client, context = web
    response = client.post(
        "/api/chat/send", headers=_HEADERS, json={"text": "你好", "session_id": None}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload.keys() == {"reply", "interjected"} and payload["interjected"] is False
    reply = payload["reply"]
    assert set(reply) == {
        "session_id",
        "text",
        "messages",
        "attachments",
        "choices",
        "credential_cards",
        "commentaries",
        "last_seq",
        "timed_out",
        "interjected",
    }
    assert reply["session_id"] is None and reply["text"] == context.muse.reply_text
    assert (
        reply["commentaries"] == ["正在查找资料"]
        and reply["last_seq"] == 14
        and reply["timed_out"] is False
        and reply["interjected"] is False
    )
    assert context.muse.sends == [("你好", None, [])]
    assert client.portal is not None
    assert client.portal.call(handled, context.store) == {
        f"main:seq:{seq}": "web" for seq in (11, 13, 14)
    }
    client.post(
        "/api/mock/trigger", headers=_HEADERS, json={"kind": "proactive", "text": "计划提醒"}
    )
    client.portal.call(wait_for_sent, context.store, 2)
    assert [(item.chat_id, item.text) for item in context.channels.get(ChannelType.QQ).sent] == [
        ("10", "计划提醒"), ("11", "计划提醒"),
    ]


def test_chat_send_multipart_saves_multiple_files_and_serves_them(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    response = client.post(
        "/api/chat/send",
        headers=_HEADERS,
        data={"text": "", "session_id": "side-a"},
        files=[
            ("files", ("../photo.png", b"\x89PNG\r\n", "image/png")),
            ("files", ("note.txt", b"notes", "text/plain")),
        ],
    )
    assert response.status_code == 200
    assert response.json()["reply"]["session_id"] == "side-a"
    [(text, session_id, attachments)] = context.muse.sends
    assert not text and session_id == "side-a"
    image, note = attachments
    assert (image.kind, image.filename, note.kind, note.filename) == (
        AttachmentKind.IMAGE,
        "photo.png",
        AttachmentKind.FILE,
        "note.txt",
    )
    for attachment, data in ((image, b"\x89PNG\r\n"), (note, b"notes")):
        path = Path(attachment.local_path)
        assert path.parent == context.settings.media_dir and path.read_bytes() == data
        media = client.get(f"/api/media/{path.name}", params={"token": _TOKEN})
        assert media.status_code == 200 and media.content == data
    assert client.portal is not None
    keys = client.portal.call(handled, context.store)
    assert keys and all(key.startswith("session:") for key in keys)


def test_malformed_send_and_upstream_failures_return_useful_errors(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    for body in ({"text": ""}, {"text": []}, {"text": "hi", "session_id": [0]}):
        assert client.post("/api/chat/send", headers=_HEADERS, json=body).status_code == 400
    assert client.post("/api/chat/send", headers=_HEADERS, content="plain").status_code == 415
    assert not context.muse.sends
    for error, code in [
        (MuseAuthError("upstream secret"), 401),
        (MuseGatewayError("upstream secret"), 502),
    ]:
        context.muse.error = error
        response = client.post("/api/chat/send", headers=_HEADERS, json={"text": "请求"})
        assert response.status_code == code and "upstream secret" not in response.text


def test_approval_decision_activities_limit_and_mock_gate(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    trigger = client.post(
        "/api/mock/trigger",
        headers=_HEADERS,
        json={
            "kind": "approval",
            "title": "发送记录",
            "text": "审批说明",
        },
    )
    assert trigger.json() == {"ok": True} and context.watcher.polls == 1
    [pending] = client.get("/api/approvals", headers=_HEADERS).json()["approvals"]
    assert (
        pending["status"] == "pending"
        and pending["title"] == "发送记录"
        and pending["description"] == "审批说明"
    )
    approval_id = pending["approval_id"]
    result = client.post(
        f"/api/approvals/{approval_id}/decide", headers=_HEADERS, json={"decision": "deny"}
    ).json()
    assert result["approval"]["status"] == "denied"
    assert context.muse.decisions == [(approval_id, "deny")]
    assert client.get("/api/approvals", headers=_HEADERS).json() == {"approvals": []}
    events = client.get("/api/activities", headers=_HEADERS).json()["activities"]
    assert [event["title"] for event in events] == ["Muse 请求审批", "已提交审批决定"]
    assert client.get("/api/activities?limit=1", headers=_HEADERS).json() == {
        "activities": events[-1:]
    }
    context.settings.muse_connect_mock = False
    response = client.post(
        "/api/mock/trigger", headers=_HEADERS, json={"kind": "proactive", "text": "未启用"}
    )
    assert response.status_code == 404 and context.watcher.polls == 1


def test_media_requires_auth_and_rejects_traversal(web: tuple[TestClient, AppContext]) -> None:
    client, context = web
    (context.settings.media_dir / "demo.png").write_bytes(b"image-data")
    (context.settings.data_dir / "private.txt").write_text("private", encoding="utf-8")
    assert client.get("/api/media/demo.png").status_code == 401
    image = client.get(
        "/api/media/demo.png", headers={"Authorization": "Bearer wrong"}, params={"token": _TOKEN}
    )
    assert (
        image.status_code == 200
        and image.content == b"image-data"
        and image.headers["content-type"] == "image/png"
    )
    for part in ("missing.png", "%2e%2e%2fprivate.txt", "%2e%2e%5cprivate.txt", "%2e%2e"):
        assert client.get("/api/media/" + part, headers=_HEADERS).status_code == 404
    (context.settings.media_dir / "demo.html").write_text("<h1>uploaded</h1>", encoding="utf-8")
    page = client.get("/api/media/demo.html", headers=_HEADERS)
    assert page.headers["content-disposition"].startswith("attachment;")


def test_media_symlink_cannot_escape_data_directory(web: tuple[TestClient, AppContext]) -> None:
    client, context = web
    secret = context.settings.data_dir / "secret.txt"
    secret.write_text("private", encoding="utf-8")
    try:
        (context.settings.media_dir / "alias.txt").symlink_to(secret)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable: {exc}")
    assert client.get("/api/media/alias.txt", headers=_HEADERS).status_code == 404


async def test_sse_activity_ping_and_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(isolated_settings(tmp_path, ADMIN_TOKEN=_TOKEN))
    await context.store.initialize()
    app = create_app(context)
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    await incoming.put({"type": "http.request", "body": b"", "more_body": False})
    monkeypatch.setattr(web_app, "_HEARTBEAT_SECONDS", 0.05)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/events",
        "raw_path": b"/api/events",
        "query_string": f"token={_TOKEN}".encode(),
        "root_path": "",
        "headers": [],
        "client": ("192.0.2.1", 1234),
        "server": ("localhost", 8080),
    }
    task = asyncio.create_task(app(scope, incoming.get, queue.put))
    try:
        start = await asyncio.wait_for(queue.get(), timeout=2)
        assert start["status"] == 200 and dict(start["headers"])[b"content-type"].startswith(
            b"text/event-stream"
        )
        activity = await context.store.record_activity(
            kind="push", title="最新通知", detail="一行\n二行"
        )
        frames = set()
        async with asyncio.timeout(2):
            while len(frames) < 2:
                frames.add((await queue.get())["body"].decode())
        assert "event: ping\ndata: {}\n\n" in frames
        event_frame = next(frame for frame in frames if frame.startswith("event: activity"))
        assert event_frame == "event: activity\ndata: " + activity.model_dump_json() + "\n\n"
        assert json.loads(event_frame.splitlines()[1][6:])["detail"] == "一行\n二行"
    finally:
        await incoming.put({"type": "http.disconnect"})
        await asyncio.wait_for(task, timeout=2)
        await context.store.close()
    assert not context.store._subscribers


def test_sse_requires_valid_token(web: tuple[TestClient, AppContext]) -> None:
    client, _ = web
    assert client.get("/api/events?token=wrong").status_code == 401


def test_websocket_delegates_to_onebot_without_web_bearer_auth(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    with pytest.raises(WebSocketDisconnect) as rejected, client.websocket_connect("/onebot/v11/ws"):
        pytest.fail("WebSocket unexpectedly accepted")
    assert rejected.value.code == 1008

    class StubOneBot(FakeChannel):
        async def handle_reverse_ws(self, websocket: WebSocket) -> None:
            assert websocket.query_params["access_token"] == "onebot-key"
            await websocket.accept()
            await websocket.send_json({"delegated": True})
            await websocket.close()

    context.onebot_adapter = StubOneBot(ChannelType.QQ)
    with client.websocket_connect("/onebot/v11/ws?access_token=onebot-key") as socket:
        assert socket.receive_json() == {"delegated": True}


def test_spa_fallback_and_static_assets(web: tuple[TestClient, AppContext]) -> None:
    client, context = web
    assert "Web 控制台尚未构建" in client.get("/").text
    directory = context.settings.data_dir / "static"
    (directory / "assets").mkdir(parents=True)
    (directory / "index.html").write_text("<!doctype html><title>beUI</title>", encoding="utf-8")
    (directory / "assets" / "app.js").write_text('console.log("beUI");', encoding="utf-8")
    assert (
        client.get("/").text
        == client.get("/chats/side-a").text
        == "<!doctype html><title>beUI</title>"
    )
    assert client.get("/assets/app.js").text == 'console.log("beUI");'
    assert client.get("/assets/missing.js").status_code == 404
    assert client.get("/api/missing").status_code == 404


def test_runtime_wires_and_stops_services_with_fake_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    class RuntimeMuse(FakeMuse):
        def __init__(self, settings: Settings) -> None:
            super().__init__()
            self.settings = settings

        async def connect(self) -> GatewayStatus:
            calls.append("muse.start")
            return await super().connect()

        async def close(self) -> None:
            calls.append("muse.stop")

    class RuntimeOneBot(FakeChannel):
        def __init__(self, settings: Settings, *, proxy_manager) -> None:
            super().__init__(ChannelType.QQ)
            self.settings = settings
            self.proxy_manager = proxy_manager

        async def start(self) -> None:
            calls.append("qq.start")
            await super().start()

        async def stop(self) -> None:
            calls.append("qq.stop")
            await super().stop()

    class RuntimeTelegram(FakeChannel):
        def __init__(self, settings: Settings, *, proxy_manager) -> None:
            super().__init__(ChannelType.TELEGRAM)
            self.settings = settings
            self.proxy_manager = proxy_manager

        async def start(self) -> None:
            calls.append("telegram.start")
            await super().start()

        async def stop(self) -> None:
            calls.append("telegram.stop")
            await super().stop()

    class RuntimeWatcher(StubWatcher):
        async def start(self) -> None:
            calls.append("watcher.start")

        async def stop(self) -> None:
            calls.append("watcher.stop")

    for module, name, implementation in (
        ("muse.mock", "MockMuseGateway", RuntimeMuse),
        ("muse.watcher", "MuseWatcher", RuntimeWatcher),
        ("media.stt", "STTClient", FakeSTT),
        ("media.tts", "TTSClient", FakeTTS),
        ("channels.onebot_v11", "OneBotV11Adapter", RuntimeOneBot),
        ("channels.telegram", "TelegramAdapter", RuntimeTelegram),
    ):
        qualified = f"muse_connect.{module}"
        stub = ModuleType(qualified)
        setattr(stub, name, implementation)
        monkeypatch.setitem(sys.modules, qualified, stub)

    settings = isolated_settings(
        tmp_path, ONEBOT_ENABLED=True, TELEGRAM_ENABLED=True, MUSE_WATCH_INTERVAL_SEC=7
    )
    app = main.build_runtime(settings)
    context = app.state.context
    with TestClient(app) as client:
        assert calls[0] == "watcher.start"
        assert sorted(calls[1:]) == ["muse.start", "qq.start", "telegram.start"]
        assert context.watcher.poll_interval == 7
        assert context.onebot_adapter is context.channels.get(ChannelType.QQ)
        assert context.onebot_adapter.proxy_manager is context.proxy_manager
        assert context.channels.get(ChannelType.TELEGRAM).proxy_manager is context.proxy_manager
        assert context.stt.proxy_manager is context.tts.proxy_manager is context.proxy_manager
        assert client.portal is not None
        client.portal.call(context.onebot_adapter.emit_inbound, inbound("通过已注册的入站处理器"))
        assert context.muse.sends[0][1] is None
        assert client.portal.call(context.watcher.muse.poll_main_events, 0)
    assert calls[-4:] == ["watcher.stop", "telegram.stop", "qq.stop", "muse.stop"]
    with pytest.raises(RuntimeError, match="not initialized"):
        _ = context.store.conn
    assert not settings.db_path.exists()


@pytest.mark.parametrize("direction", ["< %s", "> %s"])
def test_uvicorn_debug_log_excludes_login_screen_frames(direction: str) -> None:
    record = logging.LogRecord(
        "uvicorn.error", logging.DEBUG, "example.py", 1, direction, ("private-frame",), None
    )
    assert not main._WebSocketLogFilter().filter(record)


def test_uvicorn_websocket_handshakes_omit_query_credentials() -> None:
    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "example.py",
        1,
        '%s - "WebSocket %s" [accepted]',
        ("localhost", "/onebot/v11/ws?access_token=private"),
        None,
    )
    assert main._WebSocketLogFilter().filter(record)
    assert record.getMessage() == 'localhost - "WebSocket /onebot/v11/ws" [accepted]'


def test_cli_run_login_status_and_doctor_use_correct_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = isolated_settings(
        tmp_path, MUSE_CONNECT_MOCK=False, HTTPS_PROXY="http://user:secret@localhost:1234"
    )
    monkeypatch.setattr(main, "Settings", lambda: settings)
    calls = []
    monkeypatch.setattr(main, "build_runtime", lambda supplied: supplied)
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    monkeypatch.setattr(
        sys, "argv", ["muse-connect", "run", "--mock", "--host", "127.0.0.1", "--port", "9000"]
    )
    assert main.cli() == 0
    runtime, server = calls[0]
    assert runtime.muse_connect_mock and server["host"] == "127.0.0.1" and server["port"] == 9000
    assert server["access_log"] is False

    muse = FakeMuse()
    monkeypatch.setattr(main, "_build_gateway", lambda supplied, *, proxy_manager: muse)
    monkeypatch.setattr(main.getpass, "getpass", lambda prompt: "hatch_sess=private")
    monkeypatch.setattr(sys, "argv", ["muse-connect", "login"])
    assert main.cli() == 0 and muse.cookies == ["hatch_sess=private"]
    assert "private" not in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["muse-connect", "login", "expired"])
    assert main.cli() == 1 and "Cookie" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", ["muse-connect", "status"])
    assert main.cli() == 0 and json.loads(capsys.readouterr().out)["vm_id"] == "vm-demo"
    monkeypatch.setattr(sys, "argv", ["muse-connect", "doctor"])
    assert main.cli() == 1  # Real mode has no saved/configured cookie in the isolated directory.
    output = capsys.readouterr().out
    assert all(
        check in output
        for check in ("Python", "muse-cli", "ffmpeg", "Cookie 文件", "代理", "QQ", "Telegram")
    )
    assert "user:secret" not in output


def test_gateway_reconnect_endpoint_and_status_watcher_telemetry(
    web: tuple[TestClient, AppContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, context = web
    wakes = 0

    def wake() -> None:
        nonlocal wakes
        wakes += 1

    context.watcher.wake = wake
    context.watcher.last_poll_at = datetime(2026, 12, 23, 8, 30, tzinfo=UTC)
    context.watcher.last_error = None
    context.watcher.watched_sessions_count = 3
    context.watcher.forwarded_count = 5
    context.watcher.main_last_seq = 53388
    context.watcher.skipped_drafts_count = 1

    status_resp = client.get("/api/status", headers=_HEADERS)
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    assert status_data["watcher"] == {
        "poll_interval_sec": 2.5,
        "last_poll_at": "2026-12-23T08:30:00Z",
        "last_error": None,
        "watched_sessions": 3,
        "forwarded_count": 5,
        "consecutive_failures": 0,
        "main_cursor": 53388,
        "has_in_flight": False,
        "skipped_drafts_count": 1,
    }

    reconnected_status = GatewayStatus(
        connected=True,
        authenticated=True,
        cookie_present=True,
        vm_id="vm-demo",
        identity="demo@muse.ai",
        reconnect_count=1,
    )

    async def fake_reconnect() -> GatewayStatus:
        return reconnected_status

    monkeypatch.setattr(context.muse, "reconnect", fake_reconnect)
    ok = client.post("/api/gateway/reconnect", headers=_HEADERS, json={})
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
    assert ok.json()["gateway"]["reconnect_count"] == 1
    assert wakes == 1

    activities = client.get("/api/activities", headers=_HEADERS).json()["activities"]
    assert any(item["title"] == "已手动重连 Muse 网关" for item in activities)

    async def auth_fail() -> GatewayStatus:
        raise MuseAuthError("expired")

    monkeypatch.setattr(context.muse, "reconnect", auth_fail)
    assert client.post("/api/gateway/reconnect", headers=_HEADERS, json={}).status_code == 401

    async def gateway_fail() -> GatewayStatus:
        raise MuseGatewayError("502")

    monkeypatch.setattr(context.muse, "reconnect", gateway_fail)
    assert client.post("/api/gateway/reconnect", headers=_HEADERS, json={}).status_code == 502

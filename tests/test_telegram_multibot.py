"""Mock tests for per-account Telegram bots. No network, no real tokens."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muse_connect.channels.base import channel_account_context
from muse_connect.channels.telegram import MultiTelegramAdapter, TelegramAdapter
from muse_connect.config import Settings
from muse_connect.core.push import normalize_push_route
from muse_connect.models import ChannelType, ChatScope, InboundMessage, OutboundMessage


def make_settings(**kw):
    return Settings(telegram_enabled=True, telegram_admin_users="42", **kw)


def test_config_parse_and_compat():
    s = make_settings(telegram_account_bots="default=tokA;acct1=tokB;acct2=tokC")
    assert s.telegram_bots() == {"default": "tokA", "acct1": "tokB", "acct2": "tokC"}
    # legacy single token -> default
    s2 = make_settings(telegram_bot_token="tokLegacy")
    assert s2.telegram_bots() == {"default": "tokLegacy"}
    # legacy fills default when account bots omit it
    s3 = make_settings(telegram_bot_token="tokLegacy", telegram_account_bots="acct1=tokB")
    assert s3.telegram_bots() == {"default": "tokLegacy", "acct1": "tokB"}
    for bad in ("acct1", "a=t1;a=t2", "a=t1;b=t1"):
        try:
            make_settings(telegram_account_bots=bad).telegram_bots()
            raise AssertionError(f"should reject {bad}")
        except ValueError as exc:
            assert "t1" not in str(exc) and "t2" not in str(exc)


def test_inbound_carries_account_and_outbound_selects_worker():
    async def run():
        s = make_settings()
        multi = MultiTelegramAdapter(s, {"default": "tokA", "acct1": "tokB"})
        sent = {}
        for aid, worker in multi._workers.items():
            async def fake_api(method, params=None, *, files=None, _aid=aid):
                sent.setdefault(_aid, []).append((method, params))
                return {"message_id": 1}
            worker._api = fake_api
            worker._connected = True
        # outbound explicit account
        await multi.send(OutboundMessage(channel=ChannelType.TELEGRAM, chat_id="42",
                                         text="hi", account_id="acct1"))
        assert "acct1" in sent and "default" not in sent
        # outbound via contextvar
        token = channel_account_context.set("default")
        try:
            await multi.send(OutboundMessage(channel=ChannelType.TELEGRAM, chat_id="42", text="hi2"))
        finally:
            channel_account_context.reset(token)
        assert "default" in sent
        # inbound from acct1 worker carries account_id
        received = []
        async def handler(msg):
            received.append(msg)
        multi.set_inbound_handler(handler)
        worker = multi.for_account("acct1")
        worker.bot_id = 999
        await worker._handle_message({
            "message": {"message_id": 5, "chat": {"id": 42, "type": "private"},
                        "from": {"id": 42, "first_name": "U"}, "text": "hello"}})
        assert received and received[0].account_id == "acct1"
        # status aggregates without tokens
        status = multi.status()
        assert status.connected and status.extra["multi_bot"]
        assert "tokA" not in str(status) and "tokB" not in str(status)
    asyncio.run(run())


def test_one_bot_failure_isolated():
    async def run():
        s = make_settings()
        multi = MultiTelegramAdapter(s, {"default": "tokA", "acct1": "badTok"})
        ok_worker, bad_worker = multi.for_account("default"), multi.for_account("acct1")
        async def identify_ok():
            ok_worker.bot_id, ok_worker.bot_username, ok_worker._connected = 1, "botA", True
        from muse_connect.channels.telegram import _TelegramAPIError
        async def identify_bad():
            raise _TelegramAPIError("Telegram getMe: Unauthorized", status_code=401)
        ok_worker._identify = identify_ok
        bad_worker._identify = identify_bad
        # stub poll loops so start() returns
        async def no_poll(delay=0):
            return
        ok_worker._poll_updates = no_poll
        bad_worker._poll_updates = no_poll
        await multi.start()
        assert ok_worker._connected is True
        assert bad_worker._connected is False and "Unauthorized" in (bad_worker._last_error or "")
        await multi.stop()
    asyncio.run(run())


def test_push_route_account_isolation():
    route = normalize_push_route({"channel": "telegram", "scope": "private",
                                  "chat_id": "42", "account_id": "acct1"})
    assert route.account_id == "acct1" and route.route_id.endswith(":acct:acct1")
    legacy = normalize_push_route({"channel": "telegram", "scope": "private", "chat_id": "42"})
    assert legacy.account_id is None and ":acct:" not in legacy.route_id


def test_conversation_key_isolation():
    from muse_connect.core.router import MessageRouter
    router = MessageRouter.__new__(MessageRouter)
    base = dict(channel=ChannelType.TELEGRAM, chat_id="42", user_id="42", text="x")
    k_default = router._conversation_key(InboundMessage(**base, account_id="default"))
    k_acct = router._conversation_key(InboundMessage(**base, account_id="acct1"))
    k_legacy = router._conversation_key(InboundMessage(**base))
    assert k_default == k_legacy != k_acct


if __name__ == "__main__":
    test_config_parse_and_compat()
    test_inbound_carries_account_and_outbound_selects_worker()
    test_one_bot_failure_isolated()
    test_push_route_account_isolation()
    test_conversation_key_isolation()
    print("ALL TESTS PASSED")

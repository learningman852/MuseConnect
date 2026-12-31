"""Regression: push choice buttons must resolve for non-default accounts.

Push paths built target_key without the `:acct:{account_id}` suffix that
inbound _conversation_key() adds, so _resolve_pick() rejected every click
on non-default bots as expired.
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    ChannelType,
    ChatScope,
    InboundMessage,
    MuseChoiceGroup,
)


def _router(account_id: str) -> MessageRouter:
    router = MessageRouter.__new__(MessageRouter)
    router.account_id = account_id
    router._pick_seq = 0
    router._pick_tokens = {}
    router._pick_created = {}
    router._chat_choices = {}
    router._pick_loaded = True
    router._pick_lock = asyncio.Lock()
    router.owns_channel = lambda _channel: True

    async def _no_attachments(_attachments):
        return []

    router._persist_attachments = _no_attachments
    return router


def _inbound_key(router: MessageRouter, account_id: str) -> str:
    return router._conversation_key(
        InboundMessage(
            channel=ChannelType.TELEGRAM,
            chat_id="42",
            user_id="42",
            scope=ChatScope.PRIVATE,
            account_id=account_id,
        )
    )


def _push_token(router: MessageRouter, target_account_id=None) -> tuple[str, str]:
    target = {
        "channel": ChannelType.TELEGRAM,
        "scope": ChatScope.PRIVATE,
        "chat_id": "42",
        "thread_id": None,
        "account_id": target_account_id,
    }
    rows = asyncio.run(
        router._prepare_push_rows(
            [target],
            "请选择以下选项：",
            None,
            choices=[MuseChoiceGroup(options=["选项一", "选项二"])],
        )
    )
    assert len(rows) == 1
    pick = rows[0]["payload"]["pick"]
    return pick["tokens"][0], pick["conversation_key"]


def test_non_default_push_pick_resolves():
    router = _router("saorui")
    token, owner_key = _push_token(router)
    inbound_key = _inbound_key(router, "saorui")
    assert owner_key == inbound_key
    assert owner_key.endswith(":acct:saorui")
    picked, _base, is_token, session = router._resolve_pick(inbound_key, token)
    assert picked == "选项一" and is_token and session is None


def test_non_default_explicit_target_account_resolves():
    router = _router("saorui")
    token, _owner = _push_token(router, target_account_id="saorui")
    picked, _base, is_token, session = router._resolve_pick(
        _inbound_key(router, "saorui"), token
    )
    assert picked == "选项一" and is_token and session is None


def test_default_push_pick_still_resolves():
    router = _router("default")
    token, owner_key = _push_token(router)
    assert ":acct:" not in owner_key
    picked, _base, is_token, session = router._resolve_pick(
        _inbound_key(router, "default"), token
    )
    assert picked == "选项一" and is_token and session is None


def test_cross_account_click_rejected():
    router = _router("saorui")
    token, _owner = _push_token(router)
    picked, _base, is_token, session = router._resolve_pick(
        _inbound_key(router, "other-acct"), token
    )
    assert picked is None and is_token and session is None
    assert router._resolve_pick(_inbound_key(router, "saorui"), token)[0] == "选项一"


class _FakeStore:
    def __init__(self):
        self.kv = {}

    async def get_kv(self, key, default=None):
        return self.kv.get(key, default)

    async def set_kv(self, key, value):
        self.kv[key] = value


def _persistent_router(account_id, store):
    import asyncio as _a

    router = _router(account_id)
    router.store = store
    router._pick_created = {}
    router._pick_loaded = False
    router._pick_lock = _a.Lock()
    return router


def test_interactive_pick_survives_restart_non_default():
    store = _FakeStore()
    router = _persistent_router("muse4", store)
    key = _inbound_key(router, "muse4")

    async def create():
        await router._ensure_pick_loaded()
        _text, buttons = router._format_choices_for_channel(
            ChannelType.TELEGRAM, key, "要建吗？",
            [MuseChoiceGroup(options=["帮我建", "先看看"])],
            session_id="fixture-side",
        )
        await router._persist_pick_state()
        return buttons[0][0]["callback_data"].removeprefix("pick:")

    token = asyncio.run(create())
    assert store.kv  # committed before send

    # Simulate container restart: fresh router, same profile store.
    router2 = _persistent_router("muse4", store)
    asyncio.run(router2._ensure_pick_loaded())
    picked, _base, is_token, session = router2._resolve_pick(key, token)
    assert picked == "帮我建" and is_token and session == "fixture-side"

    # Consumed token stays consumed after another restart.
    asyncio.run(router2._persist_pick_state())
    router3 = _persistent_router("muse4", store)
    asyncio.run(router3._ensure_pick_loaded())
    assert router3._resolve_pick(key, token)[0] is None


def test_restored_pick_rejects_cross_account():
    store = _FakeStore()
    router = _persistent_router("muse4", store)
    key = _inbound_key(router, "muse4")

    async def create():
        await router._ensure_pick_loaded()
        _text, buttons = router._format_choices_for_channel(
            ChannelType.TELEGRAM, key, "选",
            [MuseChoiceGroup(options=["A"])],
            session_id="fixture-side",
        )
        await router._persist_pick_state()
        return buttons[0][0]["callback_data"].removeprefix("pick:")

    token = asyncio.run(create())
    other = _persistent_router("saorui", store)
    asyncio.run(other._ensure_pick_loaded())
    assert other._resolve_pick(_inbound_key(other, "saorui"), token)[0] is None


async def test_pick_state_errors_are_logged_without_private_data(caplog):
    store = _FakeStore()
    store.get_kv = AsyncMock(side_effect=OSError('private-sentinel'))
    store.set_kv = AsyncMock(side_effect=OSError('private-sentinel'))
    router = _persistent_router('fixture', store)
    await router._ensure_pick_loaded()
    await router._persist_pick_state()
    store.get_kv = AsyncMock(return_value='private-sentinel')
    await _persistent_router('fixture', store)._ensure_pick_loaded()
    for label in ('load failed', 'persist failed', 'corrupt'):
        assert f'pick state {label} account=fixture' in caplog.text
    assert 'private-sentinel' not in caplog.text

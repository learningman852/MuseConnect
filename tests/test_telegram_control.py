import json
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from muse_connect.core.group_chat import GroupChatManager, GroupSettings, MemberSettings
from muse_connect.models import MuseMessage, utc_now
from muse_connect.proxy import ProxyManager
from muse_connect.web.accounts import AccountManager
from muse_connect.web.app import AppContext, create_app
from muse_connect.web.telegram_control import TelegramControl, _remaining
from muse_connect.web.watchdog import AccountWatchdog
from tests.test_account_proxy import MOCK_YAML, FakeProc
from tests.test_router import FakeMuse, inbound
from tests.test_router import harness as harness
from tests.test_telegram_native import _callback
from tests.test_telegram_native import _message as telegram_message
from tests.test_telegram_native import bot as bot


def _service(harness):
    harness.settings.telegram_enabled = True
    harness.settings.telegram_bot_token = "test-bot"
    return AppContext(harness.settings, harness.store, harness.muse, harness.router.channels, harness.router, None)


@pytest.fixture
async def fleet(harness):
    accounts = AccountManager(_service(harness), ProxyManager(harness.settings), None)
    control = TelegramControl(accounts)
    try:
        await accounts.initialize()
        key = await accounts.save({"cookie": "mock-secondary", "label": "备用"})
        async with accounts.use(key) as context:
            secondary = FakeMuse()
            secondary.status_value.vm_id = (await context.muse.get_status()).vm_id
            context.muse = context.router.muse = secondary
        await accounts.set_group([key], "工作")
        yield control, key, secondary
    finally:
        await accounts.close()


def _message(text, **fields):
    return inbound(text, **({"channel": "telegram", "chat_id": "20", "user_id": "20"} | fields))


@pytest.fixture
async def menu(harness, fleet, bot):
    control, key, secondary = fleet
    adapter, api, _ = bot
    await adapter._identify()
    harness.router.channels.register(adapter)
    adapter.set_inbound_handler(harness.router.handle_inbound)
    manager = GroupChatManager(control.accounts, control.service)
    control.service.group_chat = manager
    await manager.initialize()
    await control.save({"bot": "default", "admin": "20", "pool": [key]})
    try:
        yield adapter, api, control, secondary, manager
    finally:
        await manager.close()
        await adapter.stop()


def _actions(payload):
    return [button["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for button in row]


def _action(card, label):
    buttons = [button for row in card["reply_markup"]["inline_keyboard"] for button in row]
    assert all(len(button["callback_data"].encode()) <= 64 for button in buttons)
    return next(button["callback_data"] for button in buttons if label in button["text"])


async def _tap(menu, data):
    adapter, api, *_ = menu
    await adapter._handle_callback_query(_callback(data))
    return api.payloads("editMessageText")[-1]


def _reply(api, text, number):
    prompt = api.payloads("sendMessage")[-1]
    assert prompt["reply_markup"]["force_reply"]
    return telegram_message(text, message_id=number, reply_to_message={
        "message_id": api.next_id, "text": prompt["text"], "from": {"id": 90, "is_bot": True},
    })


async def test_inline_menu_navigation_and_settings(menu, harness, monkeypatch):
    adapter, api, control, _, _ = menu
    await adapter._handle_message(telegram_message("/start"))
    card = api.payloads("sendMessage")[-1]
    assert "管理中心" in card["text"]
    assert _actions(card) == ["mc:accounts", "mc:quota", "mc:ask", "mc:groups", "mc:alerts", "mc:issues", "mc:home", "mc:settings"]
    await adapter._handle_callback_query(_callback("mc:quota"))
    assert "66%" in api.payloads("editMessageText")[-1]["text"]
    assert len(api.payloads("sendMessage")) == 1
    settings = await _tap(menu, "mc:alerts")
    await _tap(menu, _action(settings, "开启巡检提醒"))
    assert control.config.alerts and "巡检未运行" in api.payloads("editMessageText")[-1]["text"]
    settings = await _tap(menu, "mc:settings")
    await _tap(menu, _action(settings, "20%"))
    await control.load()
    assert control.config.minimum == 20 and control.config.alerts and len(control.config.pool) == 1
    rows = await control.accounts.list()
    rows.extend(dict(rows[0], id=str(index), label=f"账号{index}") for index in range(7))
    rows[-1]["connected"] = False
    monkeypatch.setattr(control.accounts, "list", AsyncMock(return_value=rows))
    await adapter._handle_callback_query(_callback("mc:accounts"))
    assert "mc:accounts:1" in _actions(api.payloads("editMessageText")[-1])
    await adapter._handle_callback_query(_callback("mc:accounts:1"))
    assert "账号6" in api.payloads("editMessageText")[-1]["text"]
    await adapter._handle_callback_query(_callback("mc:issues"))
    assert "账号6" in api.payloads("editMessageText")[-1]["text"]
    assert not harness.muse.sends and not await harness.store.list_bindings()


async def test_account_details_actions_are_scoped_and_paginated(menu, harness, monkeypatch):
    _, _, control, secondary, _ = menu
    key = control.config.pool[0]
    original = control.accounts.list

    async def many_accounts():
        rows = await original()
        return [dict(rows[0], id=f"{index:032x}", label=f"账号 {index}") for index in range(5)] + rows

    monkeypatch.setattr(control.accounts, "list", many_accounts)
    primary_reconnect = AsyncMock()
    monkeypatch.setattr(harness.muse, "reconnect", primary_reconnect)
    reconnect = AsyncMock(return_value=secondary.status_value)
    monkeypatch.setattr(secondary, "reconnect", reconnect)
    verify = AsyncMock(wraps=control.accounts.verify)
    monkeypatch.setattr(control.accounts, "verify", verify)
    card = await _tap(menu, "mc:accounts:1")
    card = await _tap(menu, _action(card, "备用"))
    assert "[工作] 备用" in card["text"] and "未绑定" in card["text"] and "跟随全局网络" in card["text"]
    assert "mc:accounts:1" in _actions(card)
    card = await _tap(menu, _action(card, "验证登录"))
    verify.assert_awaited_once_with(key)
    assert "验证通过" in card["text"]
    card = await _tap(menu, _action(card, "刷新额度"))
    assert "18%" in card["text"] and "额度重置" in card["text"]
    assert (await original())[0]["quota"] is None
    reconnect_button = _action(card, "重新连接")
    card = await _tap(menu, reconnect_button)
    await _tap(menu, reconnect_button)
    assert "已重新连接" in card["text"]
    reconnect.assert_awaited_once()
    primary_reconnect.assert_not_awaited()
    assert secondary.status_value.vm_id not in str(card)
    assert not harness.muse.sends and not secondary.sends
    card = await _tap(menu, "mc:balance")
    card = await _tap(menu, _action(card, "备用"))
    assert "mc:balance:0" in _actions(card)
    control.accounts._expired.add(key)
    card = await _tap(menu, "mc:issues")
    card = await _tap(menu, _action(card, "备用"))
    assert "需登录" in card["text"] and "mc:issues:0" in _actions(card)
    primary = await _tap(menu, "mc:detail:a0_default")
    assert "@NativeMuse" in primary["text"] and "在线" in primary["text"]


async def test_batch_confirm_partial_failure_and_replay(menu, harness, monkeypatch):
    adapter, api, control, secondary, _ = menu
    key = control.config.pool[0]
    verify = AsyncMock(side_effect=[OSError("sensitive"), None])
    monkeypatch.setattr(control.accounts, "verify", verify)
    card = await _tap(menu, "mc:accounts")
    preview = await _tap(menu, _action(card, "检查本页"))
    verify.assert_not_called()
    token = _action(preview, "确认执行")
    result = await _tap(menu, token)
    assert "未完成" in result["text"] and "验证通过" in result["text"] and "sensitive" not in str(result)
    assert "mc:accounts:0" in _actions(result)
    duplicate = _callback(token)
    duplicate["callback_query"]["id"] = "different-id"
    await adapter._handle_callback_query(duplicate)
    assert "失效" in api.payloads("sendMessage")[-1]["text"]
    assert {call.args[0] for call in verify.await_args_list} == {"default", key} and verify.await_count == 2
    assert not secondary.sends and not harness.muse.sends


async def test_batch_rechecks_each_target_and_expires(menu, harness, monkeypatch):
    _, api, control, secondary, _ = menu
    key = control.config.pool[0]
    secondary.status_value.connected = False
    reconnect = AsyncMock(return_value=secondary.status_value)
    monkeypatch.setattr(secondary, "reconnect", reconnect)
    card = await _tap(menu, "mc:issues")
    preview = await _tap(menu, _action(card, "重连本页"))
    token = _action(preview, "确认执行")
    control._operations[token.split(":")[-1]].deadline = 0
    await _tap(menu, token)
    assert "失效" in api.payloads("sendMessage")[-1]["text"]
    card = await _tap(menu, "mc:issues")
    preview = await _tap(menu, _action(card, "重连本页"))
    harness.settings.telegram_account_configs = json.dumps({key: {"telegram_admin_users": "21"}})
    result = await _tap(menu, _action(preview, "确认执行"))
    assert "权限变化" in result["text"] and "备用" not in str(result)
    reconnect.assert_not_awaited()
    harness.settings.telegram_account_configs = ""
    card = await _tap(menu, "mc:issues")
    preview = await _tap(menu, _action(card, "重连本页"))
    await _tap(menu, _action(preview, "确认执行"))
    reconnect.assert_awaited_once()
    assert not harness.muse.sends and not secondary.sends


async def test_detail_revocation_and_deleted_accounts(menu, harness, monkeypatch):
    _, _, control, _, _ = menu
    key = control.config.pool[0]
    verify = AsyncMock()
    monkeypatch.setattr(control.accounts, "verify", verify)
    card = await _tap(menu, "mc:accounts")
    detail = _action(card, "备用")
    card = await _tap(menu, detail)
    harness.settings.telegram_account_configs = json.dumps({key: {"telegram_admin_users": "21"}})
    denied = await _tap(menu, _action(card, "验证登录"))
    assert "权限" in denied["text"] and "备用" not in denied["text"]
    verify.assert_not_awaited()
    harness.settings.telegram_account_configs = ""
    await control.accounts.remove(key)
    missing = await _tap(menu, detail)
    assert "已移除" in missing["text"] and "备用" not in missing["text"]


async def test_node_changes_confirm_once_and_recheck_state(menu, harness, monkeypatch, tmp_path):
    _, api, control, _, _ = menu
    key = control.config.pool[0]
    manager = control.accounts.account_proxy
    source = tmp_path / "test-nodes.yaml"
    names = [f"测试_{index}" for index in range(7)]
    source.write_text(MOCK_YAML + "".join(
        f"  - {{name: {name}, type: vless, server: test.invalid, port: 443, uuid: demo}}\n" for name in names
    ), encoding="utf-8")
    harness.settings.airport_subscription_file = str(source)
    runner = Mock(side_effect=lambda *args, **kwargs: FakeProc())
    monkeypatch.setattr(manager, "_runner", runner)
    await manager.initialize()
    reload_proxies = AsyncMock()
    monkeypatch.setattr(control.accounts, "reload_proxies", reload_proxies)

    async def choose(label):
        card = await _tap(menu, "mc:accounts")
        card = await _tap(menu, _action(card, "备用"))
        card = await _tap(menu, _action(card, "切换节点"))
        assert "hysteria2" not in str(card) and "test.invalid" not in str(card)
        if label == names[-1]:
            card = await _tap(menu, _action(card, "下一页"))
        return await _tap(menu, _action(card, label))

    preview = await choose(names[-1])
    assert names[-1] in preview["text"] and not manager.bindings
    stale = _action(preview, "确认切换")
    await _tap(menu, _action(preview, "取消"))
    await _tap(menu, stale)
    assert not manager.bindings
    preview = await choose("日本东京")
    harness.settings.telegram_account_configs = json.dumps({key: {"telegram_admin_users": "21"}})
    card = await _tap(menu, _action(preview, "确认切换"))
    assert "权限" in card["text"] and not manager.bindings
    harness.settings.telegram_account_configs = ""
    preview = await choose("日本东京")
    confirm = _action(preview, "确认切换")
    await _tap(menu, confirm)
    await _tap(menu, confirm)
    assert manager.bindings == {key: "日本东京 01"} and manager.pool_view(key)["manual_locked"]
    assert runner.call_count == 1 and "失效" in api.payloads("sendMessage")[-1]["text"]
    reload_proxies.assert_awaited_once_with({key})
    preview = await choose("美国洛杉矶")
    manager.set_pool(key, mode="auto")
    card = await _tap(menu, _action(preview, "确认切换"))
    assert "配置已变化" in card["text"] and manager.bindings[key] == "日本东京 01"
    preview = await choose("美国洛杉矶")
    runner.side_effect = [OSError("sensitive binary path"), FakeProc()]
    card = await _tap(menu, _action(preview, "确认切换"))
    assert "切换失败" in card["text"] and "sensitive" not in str(card)
    assert manager.bindings[key] == "日本东京 01"
    runner.side_effect = lambda *args, **kwargs: FakeProc()
    previous = manager.pool_config(key)
    reload_proxies.side_effect = [RuntimeError("private"), None]
    preview = await choose("美国洛杉矶")
    card = await _tap(menu, _action(preview, "确认切换"))
    assert "回滚" in card["text"] and "private" not in str(card)
    assert manager.pool_config(key) == previous
    reload_proxies.side_effect = None
    preview = await choose("跟随全局网络")
    await _tap(menu, _action(preview, "确认切换"))
    assert not manager.bindings
    preview = await choose("自动选择")
    await _tap(menu, _action(preview, "确认切换"))
    assert manager.pool_view(key)["mode"] == "auto" and key in manager.bindings


async def test_only_prompt_replies_use_pool_and_expire(menu, harness):
    adapter, api, control, secondary, _ = menu
    await adapter._handle_callback_query(_callback("mc:ask"))
    question = _reply(api, "本次提问", 71)
    await adapter._handle_message(telegram_message("普通对话", message_id=70))
    assert harness.muse.sends == [("普通对话", None, [])]
    await adapter._handle_message(question)
    await adapter._handle_message(question)
    assert secondary.sends == [("本次提问", "created-1", [])]
    await adapter._handle_callback_query(_callback("mc:ask"))
    stale = _reply(api, "过期", 72)
    control._prompt.deadline = 0
    await adapter._handle_message(stale)
    assert "失效" in api.payloads("sendMessage")[-1]["text"]
    await adapter._handle_callback_query(_callback("mc:ask"))
    cancelled = _reply(api, "取消", 73)
    await adapter._handle_message(telegram_message("/menu"))
    await adapter._handle_message(cancelled)
    assert len(secondary.sends) == len(harness.muse.sends) == 1


async def test_menu_callbacks_are_private_and_recheck_authority(menu, harness):
    adapter, api, control, _, _ = menu
    for scope in ({"chat_id": -100}, {"chat_id": 21, "user_id": 21}, {"user_id": 21}):
        await adapter._handle_callback_query(_callback("mc:alerts:on", **scope))
    adapter.account_id = "other"
    await adapter._handle_callback_query(_callback("mc:accounts"))
    adapter.account_id = None
    harness.settings.telegram_admin_users = "21"
    await adapter._handle_callback_query(_callback("mc:alerts:on"))
    assert len(api.payloads("answerCallbackQuery")) == 5
    assert not control.config.alerts and not harness.muse.sends
    assert not api.payloads("sendMessage") and not api.payloads("editMessageText")


async def test_group_menu_requires_binding_and_confirmed_current_draft(menu):
    adapter, api, control, _, manager = menu
    room = await manager.create_group(GroupSettings(name="项目组"))
    key = room.group_id
    await manager.add_member(key, MemberSettings(account_id="default", display_name="甲", auto_reply=False))
    await adapter._handle_callback_query(_callback("mc:groups"))
    assert f"mc:room:{key}" not in _actions(api.payloads("editMessageText")[-1])
    output, _ = await manager.save_output(key, {"channel": "telegram", "scope": "group", "chat_id": "-100"})
    await adapter._handle_callback_query(_callback("mc:groups"))
    assert f"mc:room:{key}" in _actions(api.payloads("editMessageText")[-1])
    await adapter._handle_callback_query(_callback(f"mc:room:{key}"))
    assert f"mc:write:{key}" in _actions(api.payloads("editMessageText")[-1])

    async def draft(number):
        await adapter._handle_callback_query(_callback(f"mc:write:{key}"))
        await adapter._handle_message(_reply(api, "需要确认的消息", number))
        card = api.payloads("sendMessage")[-1]
        assert "确认发到" in card["text"] and card["chat_id"] == 20
        return _actions(card)[0]

    cancelled = await draft(50)
    cancel = _actions(api.payloads("sendMessage")[-1])[1]
    await adapter._handle_callback_query(_callback(cancel))
    assert "管理中心" in api.payloads("editMessageText")[-1]["text"]
    await adapter._handle_callback_query(_callback(cancelled))
    assert not (await manager.messages(key, 5))["messages"]
    stale = await draft(51)
    await manager.save_output(key, {"include_user_messages": True}, output.binding_id)
    await adapter._handle_callback_query(_callback(stale))
    assert not (await manager.messages(key, 5))["messages"]
    token = await draft(52)
    assert len(token.encode()) <= 64
    await adapter._handle_callback_query(_callback(token))
    await adapter._handle_callback_query(_callback(token))
    assert [item["text"] for item in (await manager.messages(key, 5))["messages"]] == ["需要确认的消息"]
    assert control._prompt is None


async def test_private_commands_and_explicit_ask_do_not_change_normal_chat(harness, fleet):
    control, key, secondary = fleet
    dispatch = harness.router.handle_inbound
    await dispatch(_message("/ask disabled"))
    assert not harness.muse.sends and not harness.telegram.sent
    await control.save({"bot": "default", "admin": "20", "pool": [key]})
    await dispatch(_message("/accounts"))
    assert "[工作] 备用" in harness.telegram.sent[-1].text
    await dispatch(_message("/quota"))
    assert "66%" in harness.telegram.sent[-1].text and "18%" in harness.telegram.sent[-1].text
    await dispatch(_message("/best"))
    assert "备用" in harness.telegram.sent[-1].text
    for _ in range(2):
        await dispatch(_message("/ask 只发送一次", message_id="42"))
    assert secondary.sends == [("只发送一次", "created-1", [])] and not harness.muse.sends
    assert all(item.chat_id == "20" and item.account_id == "default" for item in harness.telegram.sent)
    assert not await harness.store.list_bindings()
    await dispatch(_message("普通提问", message_id="43"))
    assert harness.muse.sends == [("普通提问", None, [])]
    await control.save({"bot": "default", "admin": "20", "pool": [key, "default"]})
    await dispatch(_message("/best"))
    assert "主账号" in harness.telegram.sent[-1].text
    await control.save({"bot": "default", "admin": "20", "pool": [key], "minimum": 20})
    await dispatch(_message("/ask 不应发送", message_id="44"))
    assert len(secondary.sends) == 1 and "暂无" in harness.telegram.sent[-1].text


async def test_commands_reject_wrong_bot_groups_revocation_and_failed_quota(harness, fleet, monkeypatch):
    control, key, secondary = fleet
    await control.save({"bot": "default", "admin": "20", "pool": [key], "alerts": True})
    for overrides in ({"chat_id": "-100", "scope": "group"}, {"user_id": "21", "chat_id": "21"},
                      {"account_id": key}, {"chat_id": "21"}):
        for text in ("/accounts", "/quota", "/best", "/ask private"):
            await harness.router.handle_inbound(_message(text, **overrides))
    assert not harness.telegram.sent and not secondary.sends and not harness.muse.sends
    harness.settings.telegram_account_configs = json.dumps({key: {"telegram_admin_users": "21"}})
    await control.handle(_message("/accounts"))
    assert "备用" not in harness.telegram.sent[-1].text
    await control.handle(_message("/ask forbidden", message_id="43"))
    assert not secondary.sends
    harness.settings.telegram_account_configs = ""
    monkeypatch.setattr(control.accounts, "refresh", AsyncMock(side_effect=RuntimeError("private error")))
    await control.handle(_message("/ask no data", message_id="44"))
    assert "暂无" in harness.telegram.sent[-1].text and not secondary.sends
    harness.settings.telegram_admin_users = "21"
    harness.telegram.sent.clear()
    await control.handle(_message("/accounts"))
    await control.alert([(key, "test")])
    with pytest.raises(HTTPException):
        await control.test()
    assert not harness.telegram.sent


async def test_multi_bot_drops_unattributed_and_stale_messages(harness, fleet):
    control, key, secondary = fleet
    harness.settings.telegram_account_bots = f"default=first;{key}=second"
    for owner in (None, "unbound"):
        await harness.router.handle_inbound(_message("拒绝回退", account_id=owner))
    assert not harness.muse.sends and not secondary.sends
    await harness.router.handle_inbound(_message("绑定账号", account_id=key))
    assert secondary.sends == [("绑定账号", None, [])] and not harness.muse.sends
    await harness.router.handle_inbound(_message("主账号", account_id="default"))
    assert harness.muse.sends == [("主账号", None, [])]


async def test_health_alerts_do_not_trigger_failover(harness, fleet, monkeypatch):
    control, key, _ = fleet
    await control.save({"bot": "default", "admin": "20", "alerts": True})
    rows = await control.accounts.list()
    row = next(item for item in rows if item["id"] == key)
    row["quota"] = {"checked_at": utc_now().isoformat(), "remaining_percent": 0}
    monkeypatch.setattr(control.accounts, "list", AsyncMock(return_value=rows))
    manager = control.accounts.account_proxy
    failover = Mock()
    monkeypatch.setattr(manager, "failover", failover)
    watchdog = AccountWatchdog(control.accounts, control.alert)
    await watchdog.configure(True, False)
    await watchdog.check(automatic=True)
    await watchdog.check(automatic=True)
    assert len(harness.telegram.sent) == 1 and "额度已用完" in harness.telegram.sent[-1].text
    row["quota"]["remaining_percent"] = 10
    await watchdog.check(automatic=True)
    assert "已恢复" in harness.telegram.sent[-1].text
    monkeypatch.setattr(manager, "account_status", lambda owner: {"node": "bound", "usable": False} if owner == key else {})
    await watchdog.check(automatic=True)
    assert "代理异常" in harness.telegram.sent[-1].text
    failover.assert_not_called()


async def test_management_bot_worker_and_watchdog(harness, fleet, monkeypatch):
    control, key, secondary = fleet
    harness.settings.telegram_account_bots = f"{key}=secondary-bot"
    select_worker = Mock(return_value=harness.telegram)
    monkeypatch.setattr(harness.telegram, "for_account", select_worker, raising=False)
    await control.save({"bot": key, "admin": "20", "alerts": True})
    loaded = TelegramControl(control.accounts)
    await loaded.load()
    assert loaded.config == control.config
    control.accounts._expired.add(key)
    await harness.router.handle_inbound(_message("/accounts", account_id=key))
    assert "需登录" in harness.telegram.sent[-1].text
    harness.telegram.sent.clear()
    watchdog = AccountWatchdog(control.accounts, loaded.alert)
    await watchdog.configure(True, False)
    await watchdog.check()
    assert not harness.telegram.sent
    await watchdog.check(automatic=True)
    await watchdog.check(automatic=True)
    assert len(harness.telegram.sent) == 1 and "登录失效" in harness.telegram.sent[0].text
    control.accounts._expired.clear()
    await watchdog.check(automatic=True)
    assert len(harness.telegram.sent) == 2 and "恢复" in harness.telegram.sent[-1].text
    assert all(item.chat_id == "20" and item.account_id == key for item in harness.telegram.sent)
    select_worker.assert_called_with(key)
    await loaded.save({})
    await loaded.alert([(key, "test")])
    assert len(harness.telegram.sent) == 2


def test_unusable_quota_never_wins():
    now = utc_now()
    quota = {"checked_at": now.isoformat(), "remaining_percent": 51}
    assert _remaining({"quota": quota}) == 51
    assert _remaining({"quota": quota, "quota_error": "rejected"}) is None
    for change in ({"checked_at": (now - timedelta(minutes=6)).isoformat()}, {"resets_at": now.isoformat()},
                   {"remaining_percent": -1}, {"remaining_percent": 101}, {"checked_at": "bad"}):
        assert _remaining({"quota": quota | change}) is None


async def test_management_api_and_account_scoped_push(harness, monkeypatch):
    service = _service(harness)
    service.settings.admin_token = "local-admin-test"
    app = create_app(service)
    accounts = app.state.accounts
    try:
        await accounts.initialize()
        key = await accounts.save({"cookie": "mock-account", "label": "B"})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = "/api/telegram-control"
            assert (await client.get(path)).status_code == 401
            client.headers["Authorization"] = f"Bearer {service.settings.admin_token}"
            assert (await client.post(path + "/test")).status_code == 409
            config = {"bot": "default", "admin": "20"}
            for invalid in ({"admin": "-100"}, {"admin": "21"}, {"minimum": True}, {"pool": ["gone"]},
                            {"bot": key}, {"pool": [key, key]}, {"minimum": 0}):
                assert (await client.put(path, json=config | invalid)).status_code == 400
            saved = await client.put(path, json=config)
            assert saved.json()["connected"] and service.settings.telegram_bot_token not in saved.text
            assert (await client.post(path + "/test", json={"chat_id": "-100"})).is_success
            assert harness.telegram.sent[-1].chat_id == "20"
            client.headers["X-Muse-Account"] = key
            service.settings.telegram_account_bots = f"{key}=other-bot"
            async with accounts.use(key) as context:
                monkeypatch.setattr(context.router, "start_outbox_worker", Mock())
                poll = AsyncMock(return_value={"ok": True})
                monkeypatch.setattr(context.watcher, "poll_now", poll)
                assert (await client.post("/api/push/poll-now")).is_success
                poll.assert_awaited_once()
                target = {"channel": "telegram", "scope": "private", "chat_id": "20"}
                result = await client.post("/api/push/send", json={"text": "manual", "target": target})
                assert result.json()["sent_count"] == 1 and harness.telegram.sent[-1].account_id == key
                await context.router.push_manager.update(context.store, {"enabled": True, "channels": ["telegram"]})
                rows = await context.router.prepare_proactive_message(MuseMessage(seq=10, text="notify"))
                assert [(row["account_id"], row["chat_id"]) for row in rows] == [(key, "20")]
    finally:
        await accounts.close()

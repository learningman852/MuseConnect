import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from muse_connect.store import StateStore
from muse_connect.web.watchdog import AccountWatchdog


async def test_watchdog_configuration_survives_restart(tmp_path):
    for first in (True, False):
        store = StateStore(tmp_path / "test.db")
        await store.initialize()
        try:
            service = SimpleNamespace(store=store, settings=SimpleNamespace(recovery_owner="internal"))
            watchdog = AccountWatchdog(SimpleNamespace(service=service))
            await watchdog.load()
            if first:
                assert not watchdog.enabled
                await watchdog.configure(True, True)
            else:
                assert watchdog.enabled and watchdog.recover
                service.settings.recovery_owner = "external"
                external = AccountWatchdog(SimpleNamespace(service=service))
                await external.load()
                assert external.enabled and not external.recover
        finally:
            await store.close()


async def test_recovery_requires_one_persistently_offline_automatic_account(monkeypatch):
    clock = Mock(return_value=10000)
    monkeypatch.setattr("muse_connect.web.watchdog.time", SimpleNamespace(time=clock))
    row = dict(id="default", label="primary", cookie_present=True, expired=False,
               authenticated=False, connected=False)
    rows = [row, dict(row, id="saved", connected=None)]
    pool = dict(mode="auto", current="old", manual_locked=False)
    manager = Mock(pool_view=Mock(return_value=pool), failover=Mock(return_value="next"))
    manager.operations = asyncio.Lock()
    store = AsyncMock()
    service = SimpleNamespace(store=store, settings=SimpleNamespace(recovery_owner="internal"))
    accounts = SimpleNamespace(service=service, account_proxy=manager, activate_pool=AsyncMock(),
                               list=AsyncMock(return_value=rows), reload_proxies=AsyncMock())
    monitor = AccountWatchdog(accounts)
    await monitor.check(automatic=True)
    store.record_activity.assert_not_awaited()
    await monitor.configure(True, True)
    await monitor.check(automatic=True)
    clock.return_value += 301
    await monitor.check()
    manager.failover.assert_not_called()
    await monitor.check(automatic=True)
    manager.failover.assert_called_once_with("default")
    for delta in (599, 1, 601):
        clock.return_value += delta
        await monitor.check(automatic=True)
    assert manager.failover.call_count == 2
    clock.return_value += 3601
    rows.append(dict(row, id="second"))
    await monitor.check(automatic=True)
    rows.pop()
    row["expired"] = True
    await monitor.check(automatic=True)
    row["expired"] = False
    pool["manual_locked"] = True
    await monitor.check(automatic=True)
    pool.update(manual_locked=False, mode="manual")
    await monitor.check(automatic=True)
    assert manager.failover.call_count == 2

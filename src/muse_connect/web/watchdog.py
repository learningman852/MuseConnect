"""Optional, conservative recovery for already open Muse gateways."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

from muse_connect.web.account_health import remaining, warning
from muse_connect.web.accounts import AccountManager

_KEY = "console:watchdog:v1"
_LOG = logging.getLogger(__name__)


def _abnormal(row: dict[str, Any]) -> bool:
    return row["expired"] or (
        row["cookie_present"] and row["connected"] is not None
        and not (row["connected"] and row["authenticated"])
    )


class AccountWatchdog:
    def __init__(self, accounts: AccountManager,
                 notify: Callable[[list[tuple[str, str]]], Awaitable[None]] | None = None):
        self.accounts = accounts
        self.notify = notify
        self.store = accounts.service.store
        self.external = getattr(getattr(accounts.service, "settings", None), "recovery_owner", "external") != "internal"
        self.enabled = False
        self.recover = False
        self.checked_at: float | None = None
        self.messages: list[str] = []
        self._since: dict[str, float] = {}
        self._attempts: list[float] = []
        self._alerts: dict[str, float] = {}
        self._warnings: dict[str, tuple[str, float]] = {}
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        try:
            data = json.loads(await self.store.get_kv(_KEY) or "{}")
            self._attempts = [float(stamp) for stamp in data.get("attempts", [])]
            self.enabled = data.get("enabled") is True
            self.recover = self.enabled and not self.external and data.get("recover") is True
        except (RuntimeError, ValueError, TypeError, AttributeError):
            _LOG.warning("watchdog configuration unavailable, monitoring disabled")

    def view(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "recover": self.recover, "external": self.external,
                "checked_at": self.checked_at, "messages": self.messages}

    async def configure(self, enabled: bool, recover: bool) -> None:
        if self.external and enabled and recover:
            raise HTTPException(409, "外部巡检负责换线。停用外部换线后设置 MUSE_RECOVERY_OWNER=internal 并重建容器。")
        async with self._lock:
            await self._save(enabled, enabled and recover)
            self.enabled, self.recover = enabled, enabled and recover
            self._since.clear()
            self._alerts.clear()
            self._warnings.clear()

    async def _save(self, enabled: bool, recover: bool) -> None:
        await self.store.set_kv(_KEY, json.dumps({
            "enabled": enabled, "recover": recover, "attempts": self._attempts,
        }))

    async def loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            if not self.enabled:
                continue
            try:
                await self.check(automatic=True)
            except Exception as exc:
                self._since.clear()
                self.messages = ["巡检失败，请检查服务日志。"]
                _LOG.warning("account watchdog failed: %s", type(exc).__name__)

    async def check(self, *, automatic: bool = False) -> dict[str, Any]:
        async with self._lock:
            if automatic and not self.enabled:
                return self.view()
            rows = await self.accounts.list()
            now = time.time()
            issues = [row for row in rows if _abnormal(row)]
            messages = []
            notices = []
            if automatic:
                active = {row["id"] for row in rows}
                self._alerts = {key: stamp for key, stamp in self._alerts.items() if key in active}
                self._warnings = {key: entry for key, entry in self._warnings.items() if key in active}
                for row in rows:
                    key = row["id"]
                    if key in self._alerts and not _abnormal(row) and row["connected"] and row["authenticated"]:
                        notices.append((key, f"{row['label'] or key}：已恢复在线"))
                        self._alerts.pop(key)
            if len(issues) != 1 or issues[0]["expired"]:
                self._since.clear()
            for row in issues:
                key = row["id"]
                label = row["label"] or key
                if row["expired"]:
                    reason = "登录失效，请重新登录"
                elif len(issues) > 1:
                    reason = "多个账号异常，仅告警"
                else:
                    reason = await self._offline(key, now, automatic)
                message = f"{label}：{reason}"
                messages.append(message)
                if automatic and now - self._alerts.get(key, -1800) >= 1800:
                    await self.store.record_activity(kind="network", level="warn", channel="web",
                                                     title="账号巡检", detail=message, metadata={"account_id": key})
                    self._alerts[key] = now
                    notices.append((key, message))
            for row in rows:
                key = row["id"]
                if _abnormal(row) or not row["connected"] or not row["authenticated"]:
                    continue
                reason = warning(row, self.accounts.account_proxy.account_status(key))
                label = row["label"] or key
                if reason:
                    messages.append(f"{label}：{reason}")
                if not automatic:
                    continue
                previous, stamp = self._warnings.get(key, ("", 0))
                if reason and (previous != reason or now - stamp >= 1800):
                    notices.append((key, f"{label}：{reason}"))
                    self._warnings[key] = (reason, now)
                elif previous and not reason:
                    if previous == "周额度已用完" and remaining(row) is None:
                        continue
                    self._warnings.pop(key)
                    notices.append((key, f"{label}：{previous}，已恢复"))
            self.messages = messages
            self.checked_at = now
            result = self.view()
        if self.notify and notices:
            try:
                await self.notify(notices)
            except Exception as exc:
                _LOG.warning("watchdog notification failed: %s", type(exc).__name__)
        return result

    async def _offline(self, key: str, now: float, automatic: bool) -> str:
        manager = self.accounts.account_proxy
        if self.external or not automatic or not self.recover:
            return "离线，仅告警"
        async with manager.operations:
            pool = manager.pool_view(key)
            if pool["mode"] != "auto" or pool["manual_locked"] or not pool["current"]:
                self._since.clear()
                return "离线，未启用自动节点或已锁定"
            self._since = {key: self._since.get(key, now)}
            if now - self._since[key] < 300:
                return "离线，等待连续 5 分钟确认"
            self._attempts = [stamp for stamp in self._attempts if now - stamp < 3600]
            if len(self._attempts) >= 2 or (self._attempts and now - self._attempts[-1] < 600):
                return "离线，恢复冷却中"
            self._attempts.append(now)
            await self._save(self.enabled, self.recover)
            try:
                async with asyncio.timeout(30):
                    await self.accounts.reload_proxies({key})
                    rows = await self.accounts.list()
                offline = [row["id"] for row in rows if _abnormal(row)]
                if any(row["id"] == key and row["connected"] and row["authenticated"] and not row["expired"] for row in rows):
                    self._since.clear()
                    return "重连成功"
                if offline != [key] or any(row["expired"] for row in rows):
                    return "重连后状态变化，未切换节点"
                previous = manager.pool_config(key)
                target = await run_in_threadpool(manager.failover, key)
                if not target:
                    return "重连失败，无其他候选节点"
                await self.accounts.activate_pool(key, previous)
                await self.store.record_activity(kind="network", title="巡检已切换代理节点",
                                                 channel="web", metadata={"account_id": key, "node": target})
                return f"已切换至 {target}，等待下次确认"
            except Exception:
                return "恢复未完成，请检查登录和代理服务"

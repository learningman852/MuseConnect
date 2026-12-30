"""Opt-in fleet commands for a single Telegram administrator's private chat."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from time import monotonic
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from muse_connect.core.extras import apply_bot_config
from muse_connect.core.group_chat import GroupChat
from muse_connect.models import ChannelType, ChatScope, InboundMessage, OutboundMessage
from muse_connect.muse.base import MuseAuthError, MuseError
from muse_connect.web.account_health import remaining as _remaining
from muse_connect.web.account_health import warning
from muse_connect.web.accounts import PRIMARY, AccountManager

_KEY = "console:telegram_control:v1"
_LOG = logging.getLogger(__name__)
_COMMANDS = {"/menu", "/accounts", "/quota", "/best", "/ask"}
_PAGE_SIZE = 6
_LISTS = {"a": "accounts", "b": "balance", "i": "issues"}
_ACCOUNT_ACTIONS = {"detail", "verify", "reconnect", "refresh", "nodes"}
_PROTECTED = {"verify", "reconnect", "refresh", "batchcheck", "batchconnect", "execute"}
Keyboard = list[list[dict[str, str]]]


def _button(label: str, action: str) -> dict[str, str]:
    return {"text": label, "callback_data": f"mc:{action}"}


def _back() -> list[dict[str, str]]:
    return [_button("‹ 管理中心", "home")]


def _pages(action: str, page: int, count: int, *, prefix: str = "") -> Keyboard:
    arrows = []
    if page:
        arrows.append(_button("‹ 上一页", f"{action}:{prefix}{page - 1}"))
    if (page + 1) * _PAGE_SIZE < count:
        arrows.append(_button("下一页 ›", f"{action}:{prefix}{page + 1}"))
    return [arrows] if arrows else []


@dataclass
class Operation:
    action: str
    value: str
    deadline: float
    accounts: tuple[str, ...] = ()


@dataclass
class NodeSelection:
    account: str
    revision: tuple[float, dict[str, Any]]
    names: list[str]
    token: str
    deadline: float
    choice: str = ""


@dataclass
class Prompt:
    message_id: str
    deadline: float
    group_id: str = ""
    revision: str = ""
    draft: str = ""
    token: str = ""


class ControlConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bot: str = ""
    admin: str = ""
    alerts: bool = False
    pool: list[str] = Field(default_factory=list, max_length=50)
    minimum: int = Field(default=10, ge=1, le=100)


def _online(row: dict[str, Any]) -> bool:
    return bool(row["connected"] and row["authenticated"] and row["cookie_present"] and not row["expired"])


def _name(row: dict[str, Any]) -> str:
    group = f"[{row['group']}] " if row.get("group") else ""
    return group + (row["label"] or ("主账号" if row["id"] == PRIMARY else row["id"]))


def _time_label(value: str | datetime | None) -> str:
    if not value:
        return ""
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        return stamp.astimezone(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
    except (AttributeError, ValueError, OverflowError):
        return ""


def _node_label(view: dict[str, Any]) -> str:
    name = view["current"]
    if not name:
        return "跟随全局网络"
    mode = "自动" if view["mode"] == "auto" else "手动"
    return f"{name[:120]} · {mode}"


class TelegramControl:
    def __init__(self, accounts: AccountManager):
        self.accounts = accounts
        self.service = accounts.service
        self.config = ControlConfig()
        self._busy = asyncio.Lock()
        self._writing = asyncio.Lock()
        self._prompt: Prompt | None = None
        self._selection: NodeSelection | None = None
        self._operations: dict[str, Operation] = {}
        self._expiry: asyncio.TimerHandle | None = None
        self.watchdog_enabled: Callable[[], bool] = lambda: False
        accounts.telegram_command = self.handle

    async def load(self) -> None:
        try:
            self.config = ControlConfig.model_validate_json(await self.service.store.get_kv(_KEY) or "{}")
        except (ValueError, RuntimeError):
            _LOG.warning("Telegram management unavailable, disabled")

    def _admins(self, key: str) -> set[str]:
        settings = self.service.settings
        admins = settings.telegram_admins & apply_bot_config(settings, key).telegram_admins
        return {user for user in admins if re.fullmatch(r"[1-9][0-9]{0,18}", user)}

    def _bots(self) -> dict[str, list[str]]:
        try:
            return {key: sorted(self._admins(key)) for key in self.service.settings.telegram_bots()}
        except (ValueError, TypeError, AttributeError):
            return {}

    def _adapter(self, config: ControlConfig):
        if config is not self.config or not self.service.settings.telegram_enabled:
            return None
        if config.admin not in self._bots().get(config.bot, []):
            return None
        adapter = self.service.channels.get(ChannelType.TELEGRAM)
        if hasattr(adapter, "for_account"):
            try:
                adapter = adapter.for_account(config.bot)
            except ValueError:
                return None
        elif config.bot != PRIMARY:
            return None
        return adapter if adapter and adapter.status().connected else None

    def view(self) -> dict[str, Any]:
        return {"config": self.config.model_dump(), "bots": self._bots(),
                "connected": self._adapter(self.config) is not None}

    async def save(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            config = ControlConfig.model_validate(body)
        except ValidationError:
            raise HTTPException(400, "请检查管理员、账号池和额度下限（1–100）。") from None
        if config.bot:
            known = {row["id"] for row in await self.accounts.list()}
            if config.bot not in known or config.admin not in self._bots().get(config.bot, []):
                raise HTTPException(400, "请选择已绑定的 Bot 和有效管理员。")
            if len(set(config.pool)) != len(config.pool) or not set(config.pool) <= known:
                raise HTTPException(400, "账号池包含重复或不存在的账号。")
            if any(config.admin not in self._admins(key) for key in config.pool):
                raise HTTPException(400, "管理员无权使用部分账号，请检查各 Bot 的管理员设置。")
        elif config.admin or config.pool or config.alerts:
            raise HTTPException(400, "请先选择管理 Bot。")
        async with self._writing:
            await self._persist(config)
        return self.view()

    async def _persist(self, config: ControlConfig) -> None:
        await self.service.store.set_kv(_KEY, config.model_dump_json())
        self.config = config
        self._operations.clear()
        self._selection = None
        self.clear_prompt()

    def clear_prompt(self) -> None:
        if self._expiry:
            self._expiry.cancel()
            self._expiry = None
        self._prompt = None

    def _remember(self, prompt: Prompt) -> None:
        self.clear_prompt()
        self._prompt = prompt
        self._expiry = asyncio.get_running_loop().call_later(max(0, prompt.deadline - monotonic()), self.clear_prompt)

    def _operation(self, label: str, action: str, value: str, keys: tuple[str, ...] = ()) -> dict[str, str]:
        token = token_urlsafe(12)
        self._operations[token] = Operation(action, value, monotonic() + 300, keys)
        return _button(label, f"run:{token}")

    async def _send(self, config: ControlConfig, text: str, attachments=None, *,
                    buttons: Keyboard | None = None, edit: str = "") -> None:
        adapter = self._adapter(config)
        if adapter is None:
            raise HTTPException(409, "管理 Bot 未连接或管理员权限已失效。")
        try:
            async with asyncio.timeout(20):
                if edit and await self.service.router._edit(
                    adapter, config.admin, edit, text, ChatScope.PRIVATE, buttons=buttons or []
                ):
                    return
                await self.service.router._deliver(adapter, config.admin, text, attachments,
                                                   buttons=buttons or [_back()], account_id=config.bot)
        except Exception:
            raise HTTPException(502, "Telegram 发送失败，请先私聊管理 Bot 发送 /start。") from None

    async def test(self) -> None:
        await self._send(self.config, "MuseConnect 管理私聊已连接。发送 /menu 可随时打开管理中心。",
                         buttons=[[_button("打开管理中心", "home")]])

    async def alert(self, issues: list[tuple[str, str]]) -> None:
        config = self.config
        if not config.alerts or not self._adapter(config):
            return
        messages = [message[:180] for key, message in issues if config.admin in self._admins(key)]
        if messages:
            await self._send(config, "Muse 账号巡检\n" + "\n".join(messages),
                             buttons=[[_button("⚠️ 异常账号", "issues"), _button("管理中心", "home")]])

    async def _rows(self, config: ControlConfig, command: str) -> list[dict[str, Any]]:
        def allowed(row: dict[str, Any]) -> bool:
            return (command in ("/accounts", "/quota") or row["id"] in config.pool) and (
                config.admin in self._admins(row["id"])
            )

        rows = [row for row in await self.accounts.list() if allowed(row)]
        if command == "/accounts":
            return rows
        semaphore = asyncio.Semaphore(3)
        failed: set[str] = set()

        async def refresh(key: str) -> None:
            try:
                async with semaphore, asyncio.timeout(12):
                    if not self._authorized(config, key):
                        return
                    await self.accounts.refresh(key)
            except Exception:
                failed.add(key)

        await asyncio.gather(*(refresh(row["id"]) for row in rows if _online(row)
                               and (command == "/quota" or _remaining(row) is None)))
        rows = [row for row in await self.accounts.list() if allowed(row)]
        for row in rows:
            if row["id"] in failed:
                row["quota"] = None
                row["quota_error"] = "额度读取失败"
        return rows

    @staticmethod
    def _state(row: dict[str, Any]) -> str:
        if row["expired"] or not row["cookie_present"]:
            return "需登录"
        if row["connected"] is None:
            return "未打开"
        return "在线" if _online(row) else "离线"

    def _health(self, row: dict[str, Any]) -> str:
        if not row["cookie_present"]:
            return "缺少登录凭据"
        if self._state(row) == "需登录":
            return row.get("login_issue") or "登录失效，请重新登录"
        reason = warning(row, self.accounts.account_proxy.account_status(row["id"]))
        if not reason and self._state(row) == "离线":
            return "网关未连接" if not row["connected"] else "认证未完成"
        return reason

    async def _dashboard(self, config: ControlConfig, action: str, page: int, edit: str) -> None:
        refresh = action == "quota"
        if refresh and edit:
            await self._send(config, "正在刷新在线账号的周额度…", edit=edit, buttons=[_back()])
        rows = await self._rows(config, "/quota" if refresh else "/accounts")
        issues = [row for row in rows if self._health(row)]
        if action == "home":
            online = sum(_online(row) for row in rows)
            alerts = "未开启" if not config.alerts else "已开启" if self.watchdog_enabled() else "巡检未开启"
            text = (f"Muse 管理中心\n\n账号 {len(rows)} · 在线 {online} · 异常 {len(issues)}\n"
                    f"提问池 {len(config.pool)} 个 · 额度下限 {config.minimum}%\n巡检通知：{alerts}\n\n"
                    "直接发消息仍走原会话。智能提问会新建独立会话。")
            buttons = [
                [_button("📊 账号总览", "accounts"), _button("💰 剩余额度", "quota")],
                [_button("💬 智能提问", "ask"), _button("👥 我的群聊", "groups")],
                [_button("🔔 消息通知", "alerts"), _button("⚠️ 异常账号", "issues")],
                [_button("🔄 刷新状态", "home"), _button("⚙️ 管理设置", "settings")],
            ]
            await self._send(config, text, edit=edit, buttons=buttons)
            return
        if action == "issues":
            rows = issues
        if refresh:
            action = "balance"
        if action == "balance":
            rows.sort(key=lambda row: -(value if (value := _remaining(row)) is not None else -1))
        title = {"accounts": "账号总览", "balance": "本周剩余额度", "issues": "异常账号"}[action]
        last = max(0, (len(rows) - 1) // _PAGE_SIZE)
        page = min(page, last)
        lines = [f"{title} · {len(rows)} 个 · {page + 1}/{last + 1}"]
        if not rows:
            lines.append("暂未发现异常。" if action == "issues" else "暂无可查看的账号。")
        buttons = []
        visible = rows[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE]
        for index, row in enumerate(visible, start=1):
            left = _remaining(row)
            quota = f"剩余 {left:g}%" if left is not None else "额度未知"
            if row.get("quota_error"):
                quota = "额度读取失败"
            elif action == "balance" and left is not None and (reset := _time_label(row["quota"].get("resets_at"))):
                quota += f" · {reset} 重置（北京）"
            reason = self._health(row)
            extra = f" · {reason}" if reason and reason != quota else ""
            lines.append(f"{index}. {_name(row)[:100]} · {self._state(row)} · {quota}{extra}")
            target = f"{action[0]}{page}_{row['id']}"
            buttons.append([_button(f"{index}. {_name(row)[:32]}  ›", f"detail:{target}")])
        buttons.extend(_pages(action, page, len(rows)))
        origin = f"{action}:{page}"
        batch = []
        for operation, label in (("batchcheck", "检查本页"), ("batchconnect", "重连本页离线账号")):
            keys = tuple(row["id"] for row in visible if self._eligible(row, operation))
            if keys:
                batch.append(self._operation(label, operation, origin, keys))
        if batch:
            buttons.append(batch)
        buttons.append([_button("刷新额度", "quota"), _button("推荐账号", "best")])
        buttons.append(_back())
        await self._send(config, "\n\n".join(lines), edit=edit, buttons=buttons)

    def _authorized(self, config: ControlConfig, key: str) -> bool:
        return self._adapter(config) is not None and config.admin in self._admins(key)

    async def _account_row(self, config: ControlConfig, key: str) -> dict[str, Any] | None:
        rows = await self.accounts.list()
        if not self._authorized(config, key):
            return None
        return next((row for row in rows if row["id"] == key), None)

    async def _detail(self, config: ControlConfig, target: str, row: dict[str, Any], edit: str, notice: str = "") -> None:
        origin, _, key = target.partition("_")
        binding = self.accounts.telegram_bot_views([key])[0]
        bot = "未绑定"
        if binding["configured"]:
            username = binding["bot_username"]
            bot = "在线" if binding["connected"] else "离线"
            if username:
                bot = f"@{username} · {bot}"
        pool = self.accounts.account_proxy.pool_view(key)
        status = pool["status"]
        quota = row.get("quota") or {}
        left = _remaining(row)
        balance = f"剩余 {left:g}%" if left is not None else "待刷新"
        if row.get("quota_error"):
            balance = "读取失败，请检查登录和网络"
        lines = [f"👤 {_name(row)}", notice, f"登录状态 · {self._state(row)}", self._health(row), f"周额度 · {balance}"]
        if checked := _time_label(row.get("last_checked_at")):
            lines.append(f"上次检查 · {checked}（北京时间）")
        if left is not None and (reset := _time_label(quota.get("resets_at"))):
            lines.append(f"额度重置 · {reset}（北京时间）")
        lines.extend([f"Telegram Bot · {bot}", f"代理节点 · {_node_label(pool)}"])
        if pool["current"]:
            if not status["usable"]:
                health = "节点不可用"
            elif not status["singbox_running"]:
                health = "代理服务离线"
            elif status["health_ok"] is None:
                health = "待检测"
            elif status["health_ok"]:
                health = "正常"
            else:
                health = "连接异常"
            lines.append(f"节点状态 · {health}")
        buttons = [
            [self._operation("验证登录", "verify", target), self._operation("刷新额度", "refresh", target)],
            [self._operation("重新连接", "reconnect", target), _button("切换节点", f"nodes:{target}")],
            [_button("‹ 返回列表", f"{_LISTS[origin[0]]}:{origin[1:]}"), _button("管理中心", "home")],
        ]
        await self._send(config, "\n".join(filter(None, lines)), edit=edit, buttons=buttons)

    def _eligible(self, row: dict[str, Any], action: str) -> bool:
        if action == "batchconnect":
            return self._state(row) == "离线"
        return self._state(row) in ("在线", "离线")

    async def _batch(self, config: ControlConfig, operation: Operation, edit: str) -> None:
        listing, page = operation.value.split(":")
        back = [_button("‹ 返回原页", operation.value), _button("管理中心", "home")]
        action = operation.action
        rows = await self._rows(config, "/accounts")
        targets = [row for row in rows if row["id"] in operation.accounts and self._eligible(row, action)]
        if not targets:
            await self._dashboard(config, listing, int(page), edit)
            return
        label = "验证登录" if action == "batchcheck" else "重连离线账号"
        names = "\n".join(f"· {_name(row)[:100]}" for row in targets)
        confirm = self._operation("确认执行", "execute", f"{action}:{operation.value}",
                                  tuple(row["id"] for row in targets))
        await self._send(config, f"{label} · {len(targets)} 个\n{names}\n仅处理这些账号，5 分钟内有效。",
                         edit=edit, buttons=[[confirm], back])

    async def _execute(self, config: ControlConfig, operation: Operation, edit: str) -> None:
        action, _, origin = operation.value.partition(":")
        await self._send(config, "正在分批处理，请稍候…", edit=edit)
        limit = asyncio.Semaphore(2)

        async def run(key: str) -> tuple[str, str]:
            async with limit:
                try:
                    row = await self._account_row(config, key)
                    if not row or not self._eligible(row, action) or monotonic() >= operation.deadline:
                        return key, "状态或权限变化，已跳过"
                    result = await self._operate(config, key, "verify" if action == "batchcheck" else "reconnect")
                    return key, result
                except Exception:
                    return key, "操作失败，请单独检查"

        results = await asyncio.gather(*(run(key) for key in operation.accounts))
        names = {row["id"]: _name(row)[:80] for row in await self._rows(config, "/accounts")}
        lines = [f"{names[key]} · {result}" for key, result in results if key in names]
        if len(lines) < len(results):
            lines.append("部分账号已移除或权限变化，结果已隐藏。")
        await self._send(config, "批量操作完成\n" + "\n".join(lines), edit=edit,
                         buttons=[[_button("‹ 返回原页", origin), _button("管理中心", "home")]])

    async def _operate(self, config: ControlConfig, key: str, action: str) -> str:
        try:
            async with asyncio.timeout(30):
                if action == "verify":
                    await self.accounts.verify(key)
                    return "✓ 登录验证通过"
                if action == "refresh":
                    await self.accounts.refresh(key)
                    return ""
                async with self.accounts.use(key) as context:
                    if not self._authorized(config, key):
                        return "权限已变化"
                    status = await self.accounts.reconnect(context, channel="telegram")
                    if status.connected and status.authenticated:
                        return "✓ 网关已重新连接"
                    return "重连未完成，请检查登录和网络。"
        except MuseAuthError:
            return "登录已失效，请在网页重新登录。"
        except TimeoutError:
            return "请求超时，请稍后重新查看详情。"
        except (MuseError, HTTPException, OSError):
            return "操作未完成，请检查账号登录、网络或稍后重试。"

    async def _account(self, config: ControlConfig, action: str, target: str, edit: str) -> None:
        if not re.fullmatch(r"[abi][0-9]{1,6}_(?:default|[0-9a-f]{32})", target):
            await self._send(config, "账号按钮已失效，请重新选择。", edit=edit)
            return
        key = target.partition("_")[2]
        row = await self._account_row(config, key)
        if not row:
            await self._send(config, "账号已移除或访问权限已变化。", edit=edit)
            return
        if action == "nodes":
            await self._nodes(config, target, row, 0, edit)
            return
        notice = ""
        if action != "detail":
            labels = {"verify": "验证登录", "refresh": "刷新额度", "reconnect": "重新连接"}
            await self._send(config, f"{_name(row)} · 正在{labels[action]}…", edit=edit)
            if not self._authorized(config, key):
                return
            notice = await self._operate(config, key, action)
            row = await self._account_row(config, key)
            if not row:
                await self._send(config, "账号已移除或访问权限已变化。", edit=edit)
                return
            if action == "refresh" and _remaining(row) is not None and not notice:
                notice = "✓ 已刷新本账号额度"
        await self._detail(config, target, row, edit, notice)

    async def _nodes(self, config: ControlConfig, target: str, row: dict[str, Any], page: int, edit: str) -> None:
        manager = self.accounts.account_proxy
        key = row["id"]
        async with manager.operations:
            if not self._authorized(config, key):
                return
            revision = manager.pool_revision(key)
            names = manager.usable_nodes()
            current = revision[1]
        selection = NodeSelection(target, revision, names, token_urlsafe(9), monotonic() + 300)
        self._selection = selection
        page = min(page, max(0, (len(names) - 1) // _PAGE_SIZE))
        start = page * _PAGE_SIZE
        text = f"{_name(row)} · 切换节点\n当前 · {_node_label(current)}\n"
        text += f"可用节点 {len(names)} 个 · 第 {page + 1} 页" if names else "请先在网页导入可用节点。"
        buttons = []
        for index, name in enumerate(names[start:start + _PAGE_SIZE], start=start):
            mark = "✓ " if name == current["current"] else ""
            label = name if len(name) <= 38 else f"{name[:25]}…{name[-12:]}"
            buttons.append([_button(f"{mark}{label}", f"picknode:{selection.token}_{index}")])
        buttons.extend(_pages("nodepage", page, len(names), prefix=f"{selection.token}_"))
        modes = []
        if names:
            modes.append(_button("自动选择", f"picknode:{selection.token}_auto"))
        if current["current"]:
            modes.append(_button("跟随全局网络", f"picknode:{selection.token}_global"))
        if modes:
            buttons.append(modes)
        buttons.append([_button("‹ 返回详情", f"detail:{target}")])
        await self._send(config, text, edit=edit, buttons=buttons)

    async def _select_node(self, config: ControlConfig, action: str, value: str, edit: str) -> None:
        selection = self._selection
        token, _, choice = value.rpartition("_")
        if not selection or token != selection.token or monotonic() >= selection.deadline:
            await self._send(config, "节点选择已失效，请重新打开账号详情。")
            return
        target = selection.account
        key = target.partition("_")[2]
        row = await self._account_row(config, key)
        if not row:
            await self._send(config, "账号已移除或访问权限已变化。", edit=edit)
            return
        if action == "nodepage":
            if choice.isdecimal():
                await self._nodes(config, target, row, int(choice), edit)
            return
        if action == "applynode":
            if selection.choice and choice == selection.choice:
                self._selection = None
                await self._apply_node(config, selection, row, edit)
            return
        if choice == "auto":
            label = "自动选择 · 使用已保存的候选池"
        elif choice == "global":
            label = "跟随全局网络 · 解除独立绑定"
        elif choice.isdecimal() and int(choice) < len(selection.names):
            label = f"{selection.names[int(choice)][:180]} · 手动锁定 6 小时"
        else:
            return
        selection.choice = choice
        selection.token = token_urlsafe(9)
        text = (f"确认切换「{_name(row)}」的代理？\n当前 · {_node_label(selection.revision[1])}\n目标 · {label}"
                "\n\n切换会重启共享代理服务，其他账号可能短暂断连。")
        await self._send(config, text, edit=edit, buttons=[[
            _button("确认切换", f"applynode:{selection.token}_{choice}"), _button("取消", f"detail:{target}"),
        ]])

    async def _apply_node(self, config: ControlConfig, selection: NodeSelection, row: dict[str, Any], edit: str) -> None:
        key = row["id"]
        manager = self.accounts.account_proxy

        def valid() -> bool:
            return (self._authorized(config, key) and monotonic() < selection.deadline
                    and manager.pool_revision(key) == selection.revision)

        choice = selection.choice
        body = {"mode": choice} if choice in ("auto", "global") else {"node": selection.names[int(choice)], "manual": True}
        try:
            await self.accounts.update_proxy_pool(key, body, channel="telegram", validate=valid)
            notice = "✓ 节点配置已更新"
        except HTTPException as exc:
            notice = {400: "节点切换失败，请检查订阅和代理服务。", 502: "重载失败，已回滚原节点。",
                      503: "节点回滚未完成，请检查代理服务。"}.get(exc.status_code, "配置已变化，请重新选择节点。")
        current = await self._account_row(config, key)
        if current:
            await self._detail(config, selection.account, current, edit, notice)
        elif self._adapter(config):
            await self._send(config, "账号已移除或访问权限已变化。", edit=edit)

    async def _ask(self, config: ControlConfig, command: str, question: str, edit: str) -> None:
        if not config.pool:
            await self._send(config, "请先在「Telegram 与通知」选择提问账号池。", edit=edit)
            return
        if command == "/ask" and not question:
            await self._begin(config, "智能提问 · 将在账号池中新建独立会话，不带入聊天记录。")
            return
        rows = await self._rows(config, command)
        eligible = [(remaining, row) for row in rows if _online(row)
                    and (remaining := _remaining(row)) is not None and remaining >= config.minimum]
        if not eligible:
            await self._send(config, f"账号池暂无在线且周额度剩余至少 {config.minimum}% 的账号。",
                             edit=edit, buttons=[[_button("查看额度", "quota")], _back()])
            return
        remaining, row = max(eligible, key=lambda item: item[0])
        title = f"{_name(row)} · 剩余 {remaining:g}%"
        if command == "/best":
            await self._send(config, f"推荐账号\n{title}\n提问时将按实时状态重新选择。", edit=edit,
                             buttons=[[_button("💬 智能提问", "ask")], _back()])
            return
        async with self.accounts.acp_account(row["id"]) as context:
            if not self._adapter(config) or config.admin not in self._admins(row["id"]):
                return
            session = await context.muse.create_session("Telegram 独立提问")
            if not session.session_id or not self._adapter(config) or config.admin not in self._admins(row["id"]):
                await self._send(config, "未能建立独立会话，问题未发送。")
                return
            reply = await context.router._send_to_muse(question, session.session_id, None, ChannelType.TELEGRAM)
            if config.admin in self._admins(row["id"]):
                fallback = "回复超时，请在对话台查看。" if reply.timed_out else "请在对话台查看结果。"
                await self._send(config, f"{title}\n{reply.text or fallback}", reply.attachments,
                                 buttons=[[_button("再问一次", "ask"), _button("管理中心", "home")]])

    async def _begin(self, config: ControlConfig, title: str, group: GroupChat | None = None) -> None:
        adapter = self._adapter(config)
        if not adapter:
            return
        prompt = OutboundMessage(
            channel=ChannelType.TELEGRAM, account_id=config.bot, chat_id=config.admin,
            text=f"MuseConnect · 回复此消息\n{title}\n\n5 分钟内回复纯文字。发送 /menu 取消。",
            metadata={"force_reply": True, "plain_text": True},
        )
        async with asyncio.timeout(15):
            message_id = await adapter.send(prompt)
        if message_id and config is self.config:
            self._remember(Prompt(message_id, monotonic() + 300, group.group_id if group else "",
                                  group.updated_at if group else ""))

    def _can_access(self, config: ControlConfig, group: GroupChat, *, write: bool = False) -> bool:
        if group.archived or any(config.admin not in self._admins(member.account_id) for member in group.members):
            return False
        settings = self.service.settings
        allowed_groups = settings.telegram_groups & apply_bot_config(settings, config.bot).telegram_groups
        return any(
            output.enabled and output.channel == ChannelType.TELEGRAM
            and (output.account_id or PRIMARY) == config.bot and (not write or output.inbound_enabled)
            and (output.chat_id == config.admin if output.scope == ChatScope.PRIVATE else output.chat_id in allowed_groups)
            for output in group.outputs
        )

    async def _group(self, config: ControlConfig, key: str, *, write: bool = False) -> GroupChat | None:
        manager = self.service.group_chat
        if not manager:
            return None
        try:
            group = await manager.get_group(key)
        except HTTPException:
            return None
        return group if self._can_access(config, group, write=write) else None

    async def _groups(self, config: ControlConfig, page: int, edit: str) -> None:
        manager = self.service.group_chat
        groups = [group for group in await manager.list_groups() if self._can_access(config, group)] if manager else []
        page = min(page, max(0, (len(groups) - 1) // _PAGE_SIZE))
        text = f"我的群聊 · {len(groups)} 个\n选择群聊查看最近消息或发起讨论。"
        if not groups:
            text = "我的群聊\n暂无可见群聊。请在网页「群聊 → 输出绑定」选择这个 Bot，并检查群白名单与成员权限。"
        buttons = []
        for group in groups[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE]:
            status = "讨论中" if group.running else f"{len(group.members)} 位成员"
            buttons.append([_button(f"{group.name[:28]} · {status}", f"room:{group.group_id}")])
        buttons.extend(_pages("groups", page, len(groups)))
        await self._send(config, text, edit=edit, buttons=[*buttons, _back()])

    async def _room(self, config: ControlConfig, action: str, key: str, edit: str) -> None:
        group = await self._group(config, key, write=action == "write")
        if not group:
            await self._send(config, "该群聊不可用，请检查输出绑定和权限。", edit=edit)
            return
        if action == "write":
            if group.running:
                await self._send(config, "群聊正在讨论，请稍后再试。", edit=edit)
                return
            await self._begin(config, f"向「{group.name[:60]}」发言，可 @成员。下一步会先预览。", group)
            return
        recent = await self.service.group_chat.messages(key, 5)
        names = "、".join(member.display_name[:24] for member in group.members if member.enabled)
        lines = [f"👥 {group.name[:80]} · {'讨论中' if group.running else '空闲'}", f"成员：{names[:180] or '暂无'}"]
        for item in recent["messages"]:
            content = item["text"] or "[附件]"
            lines.append(f"{item['sender_name'][:32]}：{content[:240]}{'…' if len(content) > 240 else ''}")
        if not recent["messages"]:
            lines.append("还没有消息。")
        buttons = [[_button("刷新讨论", f"room:{key}")]]
        if self._can_access(config, group, write=True) and not group.running:
            buttons[0].insert(0, _button("✏️ 群聊发言", f"write:{key}"))
        buttons.append([_button("‹ 我的群聊", "groups"), _button("管理中心", "home")])
        await self._send(config, "\n\n".join(lines), edit=edit, buttons=buttons)

    async def _reply(self, config: ControlConfig, message: InboundMessage) -> None:
        prompt = self._prompt
        if not prompt or prompt.deadline <= monotonic() or prompt.message_id != message.reply_to_message_id or prompt.token:
            await self._send(config, "这条提示已失效，请从管理中心重新开始。")
            return
        self.clear_prompt()
        text = (message.raw.get("message", {}).get("text") or "").strip()
        if not text or message.attachments or text.startswith("/"):
            await self._send(config, "已取消。本次仅支持回复纯文字。")
            return
        if not prompt.group_id:
            await self._ask(config, "/ask", text, "")
            return
        group = await self._group(config, prompt.group_id, write=True)
        if not group or group.updated_at != prompt.revision:
            await self._send(config, "群聊内容或权限有变化，未发送。请重新查看群聊。")
            return
        if len(text) > 1200:
            await self._send(config, "群聊草稿超过 1200 字，未发送。请缩短后重新发起。")
            return
        outputs = [item for item in group.outputs if item.enabled and item.sync_mode != "manual_push"]
        user_count = sum(item.include_user_messages for item in outputs)
        prompt.draft = text
        prompt.token = token_urlsafe(12)
        adapter = self._adapter(config)
        if not adapter:
            return
        preview = OutboundMessage(
            channel=ChannelType.TELEGRAM, account_id=config.bot, chat_id=config.admin,
            text=(f"确认发到「{group.name[:60]}」？\n\n{text}\n\n"
                  f"网页群聊成员可见。原文同步至 {user_count} 个外部目标，回复可能同步至 {len(outputs)} 个目标。"),
            buttons=[[_button("确认发送", f"post:{prompt.token}"), _button("取消", f"cancel:{prompt.token}")]],
            metadata={"plain_text": True},
        )
        async with asyncio.timeout(15):
            await adapter.send(preview)
        if config is self.config:
            self._remember(prompt)

    async def _post(self, config: ControlConfig, token: str, edit: str, *, cancel: bool) -> None:
        prompt = self._prompt
        if not prompt or not token or token != prompt.token or prompt.deadline <= monotonic():
            await self._send(config, "草稿已失效或已处理，没有再次发送。")
            return
        self.clear_prompt()
        if cancel:
            await self._dashboard(config, "home", 0, edit)
            return
        group = await self._group(config, prompt.group_id, write=True)
        if not group or not self._adapter(config):
            await self._send(config, "群聊权限有变化，未发送。", edit=edit)
            return
        try:
            await self.service.group_chat.send_message(group.group_id, prompt.draft, sender_name="Telegram 管理员",
                                                       expected_revision=prompt.revision)
        except HTTPException:
            await self._send(config, "群聊已变化或正在讨论，未发送。请重新查看群聊。", edit=edit)
            return
        await self._send(config, f"已发到「{group.name[:60]}」。点击查看讨论可读取最新回复。", edit=edit,
                         buttons=[[_button("查看讨论", f"room:{group.group_id}")], _back()])

    async def _settings(self, config: ControlConfig, action: str, value: str, edit: str) -> None:
        if (action == "alerts" and value in ("on", "off")) or (action == "settings" and value in ("5", "10", "20", "30")):
            patch = {"alerts": value == "on"} if action == "alerts" else {"minimum": int(value)}
            async with self._writing:
                if not self._adapter(config):
                    return
                config = config.model_copy(update=patch)
                await self._persist(config)
        if action == "alerts":
            status = "已开启" if config.alerts else "已关闭"
            text = f"🔔 消息通知\n\n巡检私聊：{status} · 离线、登录失效、代理异常、额度异常及恢复"
            if not self.watchdog_enabled():
                text += "\n巡检未运行，请在网页「账号管理 → 账号巡检」选择仅告警。"
            text += "\n\nMuse 主动推送另行设置，点击下方按钮查看当前 Bot 的订阅。"
            toggle = self._operation("关闭巡检提醒" if config.alerts else "开启巡检提醒", "alerts", "off" if config.alerts else "on")
            buttons = [[toggle, _button("测试私聊", "test")], [{"text": "当前 Bot 推送设置", "callback_data": "push:status"}]]
        else:
            text = (f"⚙️ 管理设置\n\n提问池：{len(config.pool)} 个账号\n当前周额度下限：{config.minimum}%\n"
                    "选择下限立即保存，仅影响智能提问。账号池成员和管理员请在网页调整。")
            buttons = [[self._operation(f"{'✓ ' if config.minimum == limit else ''}{limit}%", "settings", str(limit))
                        for limit in (5, 10, 20, 30)], [_button("推荐账号", "best"), _button("消息通知", "alerts")]]
        await self._send(config, text, edit=edit, buttons=[*buttons, _back()])

    async def _dispatch(self, config: ControlConfig, message: InboundMessage, action: str, value: str, edit: str) -> None:
        operation = None
        if action == "run":
            operation = self._operations.get(value)
            if not operation or monotonic() >= operation.deadline:
                await self._send(config, "操作已处理或按钮已失效，请使用最新菜单。")
                return
            action, value = operation.action, operation.value
        elif action in _PROTECTED or (action in ("settings", "alerts") and value):
            await self._send(config, "旧版操作按钮已失效，请重新打开菜单。")
            return
        self._operations.clear()
        page = int(value) if re.fullmatch(r"[0-9]{1,6}", value) else 0
        if action in ("picknode", "nodepage", "applynode"):
            await self._select_node(config, action, value, edit)
            return
        self._selection = None
        if operation and action in ("batchcheck", "batchconnect"):
            await self._batch(config, operation, edit)
            return
        if operation and action == "execute":
            await self._execute(config, operation, edit)
            return
        if action in _ACCOUNT_ACTIONS:
            await self._account(config, action, value, edit)
            return
        if action in ("accounts", "quota", "issues", "balance", "home"):
            if action == "home":
                self.clear_prompt()
            await self._dashboard(config, action, page, edit)
        elif action in ("ask", "best"):
            await self._ask(config, f"/{action}", value, edit)
        elif action == "groups":
            await self._groups(config, page, edit)
        elif action in ("room", "write"):
            await self._room(config, action, value, edit)
        elif action == "reply":
            await self._reply(config, message)
        elif action in ("post", "cancel"):
            await self._post(config, value, edit, cancel=action == "cancel")
        elif action in ("alerts", "settings"):
            await self._settings(config, action, value, edit)
        elif action == "test":
            await self.test()

    async def handle(self, message: InboundMessage) -> bool:
        if message.channel != ChannelType.TELEGRAM:
            return False
        words = message.text.strip().split(maxsplit=1)
        command = words[0].partition("@")[0].lower() if words else ""
        if command not in _COMMANDS and command != "/start":
            return False
        config = self.config
        if (message.scope != ChatScope.PRIVATE or message.chat_id != message.user_id
                or message.user_id != config.admin or (message.account_id or PRIMARY) != config.bot
                or not self._adapter(config)):
            return command != "/start"
        edit = ""
        action = command.removeprefix("/")
        value = words[1] if len(words) == 2 and action == "ask" else ""
        if command in ("/start", "/menu"):
            action = "home"
            if callback := message.raw.get("callback_query"):
                data = callback.get("data", "")
                if not data.startswith("mc:"):
                    return True
                action, _, value = data[3:].partition(":")
                edit = message.message_id
                if action == "reply" or (action == "ask" and value):
                    return True
            elif words[1:] == ["reply"] and message.reply_to_message_id:
                action = "reply"
        if (action == "reply" or (action == "ask" and value)) and message.message_id and not await self.service.store.mark_event_handled(
            f"telegram-ask:{config.bot}:{config.admin}:{message.message_id}", "telegram"
        ):
            return True
        try:
            if self._busy.locked():
                await self._send(config, "上一个管理请求尚未完成，请稍后再试。")
            else:
                async with self._busy:
                    await self._dispatch(config, message, action, value, edit)
        except Exception as exc:
            _LOG.warning("Telegram management failed: %s", type(exc).__name__)
            if self._adapter(config):
                try:
                    await self._send(config, "请求未完成，请检查账号状态和对话记录。没有自动重试。")
                except HTTPException:
                    pass
        return True

"""Track watched session cursors and dispatch unhandled Muse events."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timedelta
from math import ceil
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

from muse_connect.core.diagnostics import failure_fields, failure_reason
from muse_connect.models import (
    ApprovalRequest,
    MuseMessage,
    PollEventsResult,
    SessionBinding,
    utc_now,
)
from muse_connect.muse.approvals import ApprovalMonitor, ApprovalReadError
from muse_connect.muse.base import MuseAuthError, MuseClient
from muse_connect.muse.followups import FollowupMessage
from muse_connect.store import StateStore

if TYPE_CHECKING:
    from muse_connect.core.router import MessageRouter

_LOG = logging.getLogger(__name__)
_CURSOR_KEY = "muse:main_last_seq"


def _poll_error_hint(error: Exception) -> str:
    fields = failure_fields(error)
    if status := fields.get("status_code"):
        if status == 429:
            return "Muse 请求过于频繁（HTTP 429），请等待自动重试。"
        return f"Muse 轮询失败（HTTP {status}），将自动重试。"
    if isinstance(error, sqlite3.Error):
        return "本地数据库操作失败，请检查磁盘空间和目录权限。"
    return {
        "timeout": "Muse 轮询超时，请检查网络和代理。",
        "connection": "无法连接 Muse，请检查网络和代理。",
        "proxy": "Muse 代理不可用，请检查代理配置。",
    }.get(fields.get("failure"), "Muse 轮询失败，将自动重试。请在活动记录中查看详情。")


class WatcherGateway:
    """Coordinate watcher reads with the router's in-flight Muse turns."""

    def __init__(self, router: MessageRouter) -> None:
        self.router = router

    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        return (await self.poll_session_events(None, after_seq, include_quoted=False)).messages

    async def poll_session_events(
        self, session_id: str | None, after_seq: int, *, include_quoted: bool = True
    ) -> PollEventsResult:
        return await self.router.poll_session_for_watcher(
            session_id, after_seq, include_quoted=include_quoted
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.router.muse, name)


class MuseWatcher:
    def __init__(
        self,
        muse: MuseClient,
        store: StateStore,
        *,
        on_proactive_message: Callable[[MuseMessage], Awaitable[None]],
        on_approval: Callable[[ApprovalRequest], Awaitable[None]],
        on_auth_error: Callable[[str], Awaitable[None]],
        poll_interval: float = 2.5,
        should_include_quoted: Callable[[], bool] | None = None,
        should_watch_bound_sessions: Callable[[], bool] | None = None,
        on_bound_session_message: Callable[[list[SessionBinding], MuseMessage], Awaitable[Any]] | None = None,
        on_push_enqueued: Callable[[int], Awaitable[None]] | None = None,
        is_push_enabled: Callable[[], bool] | None = None,
        is_yolo_enabled: Callable[[], bool] | None = None,
        followup_cursors: Callable[[], dict[str | None, int]] | None = None,
        on_followup: Callable[[FollowupMessage], Awaitable[bool]] | None = None,
    ) -> None:
        self.muse = muse
        self.store = store
        self.on_proactive_message = on_proactive_message
        self.on_approval = on_approval
        self.on_auth_error = on_auth_error
        self.poll_interval = max(0.01, poll_interval)
        self.main_last_seq: int | None = None
        self.last_poll_at: datetime | None = None
        self.last_error: str | None = None
        self.watched_sessions_count: int = 1
        self.forwarded_count: int = 0
        self.skipped_drafts_count: int = 0
        self._should_include_quoted = should_include_quoted
        self._should_watch_bound_sessions = should_watch_bound_sessions
        self._on_bound_session_message = on_bound_session_message
        self._on_push_enqueued = on_push_enqueued
        self._is_push_enabled = is_push_enabled
        self.approvals = ApprovalMonitor(store, is_yolo_enabled or (lambda: False))
        self._followup_cursors = followup_cursors
        self._on_followup = on_followup
        self._auth_alerted = False
        self._failures = 0
        self._poll_errors = 0
        self._failed_sessions: set[str] = set()
        self._poll_lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._starting = False
        self._stopping = False
        self._bound_tick = 0
        self._session_active: dict[str, datetime] = {}
        self._push_disabled_warned_at: float = 0.0
        self._push_was_disabled: bool = False
        self._resume_snapshots: set[str] = set()
        self._last_approval_only_poll_at: float = 0.0
        self._in_flight_since: dict[str | None, datetime] = {}

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._task is not None and self._task.done():
                if not self._task.cancelled() and self._task.exception():
                    _LOG.warning("Restarting failed Muse watcher")
                self._task = None
            if self._task is not None or self._starting:
                return
            self._starting = True
            self._stopping = False
        # Non-blocking start: first poll runs in the background task so one
        # slow account cannot stall the others or the web console. The
        # persisted cursor prevents replay; a fresh cursor snapshots latest.
        async with self._lifecycle_lock:
            self._starting = False
            stopping, self._stopping = self._stopping, False
            if not stopping and self._task is None:
                self._task = asyncio.create_task(
                    self._run(first_poll=True), name="muse-watcher")

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._stopping = True
            task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def wake(self) -> None:
        self._failures = 0
        self._auth_alerted = False
        self.approvals.wake()
        self._wake_event.set()

    def _poll_delay(self) -> float:
        return min(max(60.0, self.poll_interval), self.poll_interval * 2**self._failures)

    async def _run(self, *, first_poll: bool = False) -> None:
        if first_poll:
            await self.poll_once()
        while True:
            delay = self._poll_delay()
            # Keep the wait in this task: on Python 3.11 wait_for can swallow a
            # simultaneous stop() when its child has just handled a wake().
            with suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._wake_event.wait()
            self._wake_event.clear()
            await self.poll_once()

    async def _load_cursor(self) -> int:
        stored = await self.store.get_kv(_CURSOR_KEY)
        if stored is not None:
            with suppress(ValueError):
                seq = int(stored)
                if seq >= 0:
                    return seq
        if self._followup_cursors:
            baseline = self._followup_cursors().get(None)
            if baseline is not None:
                return baseline
        return await self._snapshot_cursor(None, _CURSOR_KEY)

    async def _snapshot_cursor(self, session_id: str | None, key: str) -> int:
        latest = await self.muse.get_history(session_id=session_id, limit=1)
        seq = max((msg.seq for msg in latest), default=0)
        await self.store.set_kv(key, str(seq))
        return seq

    async def poll_now(self) -> dict[str, Any]:
        # Take the baseline under the same lock as the background poll.
        async with self._poll_lock:
            self._failures = 0
            before = self.forwarded_count
            await self._poll()
            return {
                "ok": self.last_error is None,
                "forwarded": self.forwarded_count - before,
                "watched_sessions": self.watched_sessions_count,
                "last_poll_at": self.last_poll_at.isoformat() if self.last_poll_at else None,
                "error": self.last_error,
            }

    async def poll_once(self) -> None:
        async with self._poll_lock:
            await self._poll()

    @staticmethod
    def _delivery_accepted(result: Any) -> bool:
        # Callbacks returning None are treated as delivered; explicit False/0 asks for retry.
        return result is not False and result != 0

    async def _poll_session(
        self,
        sid: str | None,
        cursor: int,
        *,
        include_quoted: bool,
        push_enabled: bool,
        bindings: list[SessionBinding] | None = None,
        cursor_key: str | None = None,
    ) -> int:
        result = await self.muse.poll_session_events(sid, cursor, include_quoted=include_quoted)
        prefix = "main" if sid is None else f"session:{sid}"
        safe = result.safe_cursor
        if result.skipped_stale_drafts:
            self.skipped_drafts_count += result.skipped_stale_drafts
            await self._network_event(
                "已跳过超时未完成的 Muse 草稿",
                "WATCH_DRAFT_SKIPPED",
                sid,
                level="warn",
                detail=f"已跳过 {result.skipped_stale_drafts} 条超时未完成草稿，游标推进至 #{safe}。",
                metadata={"count": result.skipped_stale_drafts, "seq": safe},
            )
        if result.truncated_history:
            await self._network_event(
                "Muse 读取游标已自动快进",
                "WATCH_CURSOR_FAST_FORWARDED",
                sid,
                level="warn",
                detail=f"历史消息跨度过大，读取游标已从 #{cursor} 同步至 #{safe}。",
                metadata={"seq": safe},
            )
        if result.has_in_flight:
            self._in_flight_since.setdefault(sid, utc_now())
        else:
            self._in_flight_since.pop(sid, None)
        deferred: set[str] = set()
        for msg in sorted(result.messages, key=lambda item: item.seq):
            if msg.seq <= cursor:
                continue
            key = f"{prefix}:seq:{msg.seq}"
            if isinstance(msg, FollowupMessage):
                if await self.store.is_event_handled(key):
                    continue
                if (
                    msg.origin in deferred
                    or not self._on_followup
                    or not await self._on_followup(msg)
                ):
                    deferred.add(msg.origin)
                    safe = min(safe, msg.seq - 1)
                    continue
                await self.store.mark_event_handled(
                    key, origin_channel=msg.origin.partition(":")[0]
                )
                continue
            if await self.store.is_event_handled(key):
                continue
            rows: list[dict[str, Any]] = []
            if push_enabled:
                try:
                    if sid is None:
                        prepared = await self.on_proactive_message(msg)
                    elif self._on_bound_session_message and bindings:
                        prepared = await self._on_bound_session_message(bindings, msg)
                    else:
                        prepared = []
                except Exception:
                    # Prepare (routing/attachment persistence) failed before
                    # anything was consumed: hold the cursor and retry the
                    # whole tail next poll, preserving order.
                    _LOG.exception(
                        "push.prepare_failed sid=%s seq=%s", sid, msg.seq)
                    safe = min(safe, msg.seq - 1)
                    break
                if not self._delivery_accepted(prepared):
                    safe = min(safe, msg.seq - 1)
                    break
                rows = list(prepared or [])
            # Enqueue-first: outbox rows + handled mark + cursor advance in
            # ONE transaction. Push disabled => rows empty => discard.
            try:
                newly, inserted = await self.store.consume_push_event(
                    event_key=key, origin_channel="watcher",
                    cursor_key=cursor_key, cursor_seq=msg.seq, rows=rows)
            except Exception:
                _LOG.exception(
                    "push.consume_failed sid=%s seq=%s", sid, msg.seq)
                safe = min(safe, msg.seq - 1)
                break
            if newly and push_enabled:
                self.forwarded_count += 1
                if inserted and self._on_push_enqueued:
                    await self._on_push_enqueued(inserted)
        return safe

    async def _poll_main(self, *, include_quoted: bool, push_enabled: bool) -> None:
        if self.main_last_seq is None:
            self.main_last_seq = await self._load_cursor()
        cursor = await self._poll_session(
            None, self.main_last_seq, include_quoted=include_quoted,
            push_enabled=push_enabled, cursor_key=_CURSOR_KEY
        )
        if cursor > self.main_last_seq:
            await self.store.set_kv(_CURSOR_KEY, str(cursor))
            self.main_last_seq = cursor

    async def _poll_bound_sessions(self, *, include_quoted: bool, push_enabled: bool) -> None:
        watch_bound = bool(
            push_enabled and self._should_watch_bound_sessions and self._should_watch_bound_sessions()
        )
        direct = self._followup_cursors() if self._followup_cursors else {}
        self._bound_tick += 1
        now = utc_now()
        recent_cutoff = now - timedelta(minutes=10)
        stale_cutoff = now - timedelta(days=1)
        self._session_active = {
            sid: seen for sid, seen in self._session_active.items() if seen >= stale_cutoff
        }
        if not self._on_bound_session_message:
            watch_bound = False
        if not watch_bound and not direct:
            self.watched_sessions_count = 1
            self._failed_sessions.clear()
            return

        by_session: dict[str, list[SessionBinding]] = {}
        if watch_bound:
            for binding in await self.store.list_bindings():
                if (sid := binding.muse_session_id) is not None:
                    by_session.setdefault(sid, []).append(binding)
        for sid in direct:
            if sid is not None:
                by_session.setdefault(sid, [])

        self.watched_sessions_count = 1 + len(by_session)
        self._failed_sessions.intersection_update(by_session)
        for sid, bindings in by_session.items():
            candidates = [b.updated_at for b in bindings if b.updated_at >= recent_cutoff]
            if seen := self._session_active.get(sid):
                candidates.append(seen)
            active_at = max(candidates) if candidates else None
            # Idle historical bindings still poll, just at a reduced cadence.
            if sid not in direct and sid not in self._resume_snapshots and active_at is None and self._bound_tick % 4:
                continue
            try:
                key = f"muse:session_last_seq:{sid}"
                if sid in self._resume_snapshots and sid not in direct:
                    await self._snapshot_cursor(sid, key)
                    self._resume_snapshots.discard(sid)
                    continue
                stored = await self.store.get_kv(key)
                cursor = None
                if stored is not None:
                    try:
                        parsed = int(stored)
                        if parsed < 0:
                            raise ValueError("negative cursor")
                        cursor = parsed
                    except (TypeError, ValueError):
                        stored = None
                if cursor is None and sid not in direct:
                    await self._snapshot_cursor(sid, key)
                else:
                    # For newly created chats, history can already contain the second reply.
                    if cursor is None:
                        cursor = direct[sid]
                    safe = await self._poll_session(
                        sid,
                        cursor,
                        include_quoted=include_quoted,
                        push_enabled=push_enabled and bool(bindings),
                        bindings=bindings,
                        cursor_key=key,
                    )
                    if stored is None or safe > cursor:
                        await self.store.set_kv(key, str(safe))
                    if safe > cursor:
                        self._session_active[sid] = now
            except MuseAuthError:
                raise
            except Exception as exc:
                if sid not in self._failed_sessions:
                    self._failed_sessions.add(sid)
                    _LOG.warning("Muse watcher skipped side chat (%s)", type(exc).__name__)
                    await self._network_event("Muse 子对话轮询失败", "WATCH_SIDE_FAILED", sid, exc)
            else:
                if sid in self._failed_sessions:
                    self._failed_sessions.remove(sid)
                    await self._network_event("Muse 子对话轮询已恢复", "WATCH_SIDE_RECOVERED", sid)
                self._session_active[sid] = now

    async def _network_event(
        self,
        title: str,
        code: str,
        sid: str | None = None,
        error: Exception | None = None,
        *,
        level: Literal["info", "warn", "error", "success"] | None = None,
        detail: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        # A full or temporarily locked database must not stop the polling task.
        with suppress(sqlite3.Error):
            await self.store.record_activity(
                level=level or ("success" if error is None else "warn"),
                kind="network",
                title=title,
                detail=detail,
                session_id=sid,
                metadata={
                    "code": code,
                    **(failure_fields(error) if error else {}),
                    **(metadata or {}),
                },
            )

    async def read_approvals(self) -> list[ApprovalRequest]:
        return await self.approvals.read(self.muse)

    async def _poll_approvals(self) -> None:
        if self.approvals.retry_in:
            return
        try:
            pending = await self.read_approvals()
        except ApprovalReadError:
            # The monitor already scheduled a retry. Chat polling stays on its own cadence.
            return
        for approval in pending:
            # A failed automatic decision must still be eligible for manual notification
            # if the administrator subsequently turns YOLO off.
            if self.approvals.yolo() or await self.store.mark_event_handled(
                f"approval:{approval.approval_id}", origin_channel="watcher"
            ):
                await self.on_approval(approval)

    async def _poll(self) -> None:
        try:
            include_quoted = (
                True if self._should_include_quoted is None else bool(self._should_include_quoted())
            )
            push_enabled = True if self._is_push_enabled is None else bool(self._is_push_enabled())
            if not push_enabled:
                self._push_was_disabled = True
                direct = self._followup_cursors() if self._followup_cursors else {}
                follow_main = None in direct
                if follow_main:
                    self.main_last_seq = max(self.main_last_seq or 0, direct[None])
                    await self._poll_main(include_quoted=True, push_enabled=False)
                if any(session is not None for session in direct):
                    await self._poll_bound_sessions(include_quoted=True, push_enabled=False)
                now = monotonic()
                if now - self._push_disabled_warned_at >= 300:
                    self._push_disabled_warned_at = now
                    _LOG.warning(
                        "push.disabled watcher approval-only polling "
                        "(forwarded_count=%d)", self.forwarded_count,
                    )
                # Approvals are a separate lightweight list call, not the
                # event stream: keep them clickable via MuseConnect at a
                # low cadence without consuming proactive-message traffic.
                if now - self._last_approval_only_poll_at >= 30:
                    self._last_approval_only_poll_at = now
                    await self._poll_approvals()
                # Idle and approval-only ticks cannot confirm that chat reads recovered.
                if follow_main:
                    await self._poll_succeeded()
                return
            if self._push_was_disabled:
                self._resume_snapshots = {
                    binding.muse_session_id for binding in await self.store.list_bindings()
                    if binding.muse_session_id is not None
                }
                if self._followup_cursors:
                    self._resume_snapshots.difference_update(self._followup_cursors())
                self.main_last_seq = await self._snapshot_cursor(None, _CURSOR_KEY)
                self._push_was_disabled = False
            await self._poll_main(include_quoted=include_quoted, push_enabled=push_enabled)
            await self._poll_bound_sessions(include_quoted=include_quoted, push_enabled=push_enabled)

            await self._poll_approvals()
        except MuseAuthError as exc:
            self.last_error = str(exc)
            self._failures = min(6, self._failures + 1)
            if not self._auth_alerted:
                self._auth_alerted = True
                try:
                    await self.on_auth_error(self.last_error)
                except Exception as error:
                    _LOG.warning("Muse auth alert failed (%s)", type(error).__name__)
        except Exception as exc:
            self.last_error = _poll_error_hint(exc)
            self._failures = min(6, self._failures + 1)
            self._poll_errors += 1
            if self._poll_errors == 1:
                retry_sec = ceil(self._poll_delay())
                _LOG.warning(
                    "Muse watcher will retry (%s, reason=%s, retry_sec=%d)",
                    type(exc).__name__, failure_reason(exc), retry_sec,
                )
                await self._network_event(
                    "Muse 消息轮询失败", "WATCH_POLL_FAILED", error=exc,
                    detail=self.last_error, metadata={"retry_sec": retry_sec},
                )
        else:
            await self._poll_succeeded()
        finally:
            self.last_poll_at = utc_now()

    async def _poll_succeeded(self) -> None:
        if self._poll_errors:
            _LOG.info("Muse watcher recovered (failures=%d)", self._poll_errors)
            await self._network_event(
                "Muse 消息轮询已恢复", "WATCH_POLL_RECOVERED",
                metadata={"failures": self._poll_errors},
            )
            self._poll_errors = 0
        self.last_error = None
        self._auth_alerted = False
        self._failures = 0

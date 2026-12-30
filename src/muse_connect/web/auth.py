"""Administrator authentication shared by the console API and media endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from hmac import compare_digest
from time import monotonic

from fastapi import HTTPException, Request, Response

from muse_connect.config import Settings

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
_PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip", "x-forwarded-host", "cf-connecting-ip")
_SESSION_COOKIE = "muse_console"
_SESSION_SECONDS = 12 * 3600


def token_matches(candidate: str, expected: str) -> bool:
    return compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


@dataclass(slots=True)
class _StreamTicket:
    scope: str
    expires_at: float
    one_time: bool


class StreamTicketStore:
    """Bounded, self-expiring tickets for short-lived stream and download URLs."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 60.0,
        max_entries: int = 2048,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._tickets: dict[str, _StreamTicket] = {}

    def _prune(self, now: float) -> None:
        for token in [token for token, ticket in self._tickets.items() if ticket.expires_at <= now]:
            self._tickets.pop(token, None)
        while len(self._tickets) >= self.max_entries:
            self._tickets.pop(next(iter(self._tickets)), None)

    def issue(self, *, scope: str = "stream", one_time: bool = False) -> str:
        now = self._clock()
        self._prune(now)
        token = secrets.token_urlsafe(32)
        self._tickets[token] = _StreamTicket(scope, now + self.ttl_seconds, one_time)
        return token

    def verify(self, token: str, *, scope: str | None = None) -> bool:
        if not isinstance(token, str) or not token or not token.isascii():
            return False
        now = self._clock()
        self._prune(now)
        matched = ""
        for candidate in self._tickets:
            if compare_digest(candidate, token):
                matched = candidate
                break
        if not matched:
            return False
        ticket = self._tickets[matched]
        if ticket.expires_at <= now:
            self._tickets.pop(matched, None)
            return False
        if scope is not None and ticket.scope != scope:
            return False
        if ticket.one_time:
            self._tickets.pop(matched, None)
        return True

    def revoke(self, token: str) -> None:
        self._tickets.pop(token, None)


def _password_hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 << 20)


class ConsoleAuth:
    def __init__(self, settings: Settings) -> None:
        self.path = settings.data_dir / "console-admin.json"
        self.sessions = StreamTicketStore(ttl_seconds=_SESSION_SECONDS, max_entries=128)
        self.lock = asyncio.Lock()
        self.username = ""
        self.salt = secrets.token_bytes(16)
        self.digest = b""
        password = settings.admin_password.get_secret_value()
        if password:
            self.username = settings.admin_username.strip()
            if not 1 <= len(self.username) <= 64 or not 12 <= len(password) <= 256:
                raise ValueError("ADMIN_USERNAME 须为 1–64 个字符，ADMIN_PASSWORD 须为 12–256 个字符。")
            self.digest = _password_hash(password, self.salt)
        elif self.path.exists():
            record = json.loads(self.path.read_text(encoding="utf-8"))
            self.username = record["username"]
            self.salt = bytes.fromhex(record["salt"])
            self.digest = bytes.fromhex(record["digest"])
            if not self.username or len(self.salt) != 16 or len(self.digest) != 64:
                raise ValueError("控制台账号文件无效，请检查备份或设置 ADMIN_PASSWORD。")

    def mode(self, request: Request) -> str:
        if self.digest:
            return "login"
        if (
            request.client and request.client.host in _LOCAL_HOSTS
            and request.url.hostname in _LOCAL_HOSTS
            and not any(header in request.headers for header in (*_PROXY_HEADERS, "x-forwarded-proto"))
        ):
            return "setup"
        return "unconfigured"

    def authenticated(self, request: Request) -> bool:
        return self.sessions.verify(request.cookies.get(_SESSION_COOKIE, ""), scope="console")

    @staticmethod
    def check_write(request: Request, origin: str) -> None:
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            return
        if (
            request.headers.get("x-muse-console") != "1"
            or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
            or request.headers.get("origin", origin) != origin
        ):
            raise HTTPException(403, "请从控制台页面提交操作。")

    async def login(self, request: Request, body: dict, response: Response, *, secure: bool) -> None:
        username, password = body.get("username"), body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            raise HTTPException(400, "请填写账号和密码。")
        username = username.strip()
        if not 1 <= len(username) <= 64 or not 1 <= len(password) <= 256:
            raise HTTPException(400, "请检查账号和密码长度。")
        mode = self.mode(request)
        if body.get("setup") is True:
            if mode != "setup":
                raise HTTPException(403, "无法初始化，请刷新页面。")
            if len(password) < 12:
                raise HTTPException(400, "密码至少需要 12 个字符。")
            digest = await asyncio.to_thread(_password_hash, password, self.salt)
            record = {"username": username, "salt": self.salt.hex(), "digest": digest.hex()}
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
                with os.fdopen(os.open(self.path, flags, 0o600), "w", encoding="utf-8") as output:
                    json.dump(record, output)
            except FileExistsError:
                raise HTTPException(409, "管理员已创建，请刷新页面。") from None
            except OSError:
                raise HTTPException(500, "无法保存管理员，请检查数据目录写入权限。") from None
            self.username, self.digest = username, digest
        else:
            if mode != "login":
                raise HTTPException(403, "请先配置控制台管理员。")
            digest = await asyncio.to_thread(_password_hash, password, self.salt)
            if not compare_digest(self.digest, digest) or not token_matches(username, self.username):
                raise HTTPException(401, "账号或密码错误。")
        self.sessions.revoke(request.cookies.get(_SESSION_COOKIE, ""))
        response.set_cookie(
            _SESSION_COOKIE, self.sessions.issue(scope="console"), max_age=_SESSION_SECONDS,
            httponly=True, secure=secure, samesite="strict",
        )

    def logout(self, request: Request, response: Response) -> None:
        self.sessions.revoke(request.cookies.get(_SESSION_COOKIE, ""))
        response.delete_cookie(_SESSION_COOKIE, httponly=True, samesite="strict")


async def session_stream(request: Request, events: AsyncGenerator[str, None]) -> AsyncIterator[str]:
    auth = getattr(request.state, "console_auth", None)
    async with aclosing(events):
        async for event in events:
            if auth is not None and not auth.authenticated(request):
                return
            yield event


def verify_admin_request(
    request: Request, settings: Settings, *, allow_query_token: bool = False
) -> None:
    expected = settings.admin_token
    if not expected:
        forwarded = any(header in request.headers for header in _PROXY_HEADERS)
        if (
            not forwarded
            and request.client is not None
            and request.client.host in _LOCAL_HOSTS
        ):
            return
        raise HTTPException(403, "请设置 ADMIN_TOKEN 后从其他主机访问管理接口。")

    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token_matches(token.strip(), expected):
        return
    if allow_query_token and token_matches(request.query_params.get("token", ""), expected):
        return
    raise HTTPException(401, "Invalid admin token")

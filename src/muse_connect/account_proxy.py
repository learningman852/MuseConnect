"""Per-account airport (Clash subscription) proxy nodes via local sing-box.

Design (astra-reviewed): one sing-box process, one loopback HTTP inbound per
selected node, route rules pin inbound tag -> node outbound. Each account's
Muse gateway resolves its own local proxy port; unbound accounts keep the
global MUSE_PROXY. Telegram traffic never touches this module.

Secrets: subscription URL and node credentials are never logged or returned
in views. Subscription cache and generated sing-box config are written 0600.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import httpx
from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)

# hysteria2 needs UDP, which the current egress blocks (field-tested: all dead).
_UNUSABLE_REASONS = {
    "hysteria2": "hysteria2 走 UDP，当前出口被挡，不可用",
    "hysteria": "hysteria 走 UDP，当前出口被挡，不可用",
    "tuic": "tuic 走 UDP，当前出口被挡，不可用",
}
_SUPPORTED = {"vless"}
_REGION_HINTS = (
    ("日本", ("日本", "东京", "大阪", "JP", "Japan", "Tokyo")),
    ("美国", ("美国", "洛杉矶", "圣何塞", "US", "USA", "America", "Los Angeles")),
    ("新加坡", ("新加坡", "SG", "Singapore")),
    ("香港", ("香港", "HK", "Hong Kong")),
    ("台湾", ("台湾", "台北", "TW", "Taiwan")),
)


class AccountProxyError(RuntimeError):
    """Bound account proxy is missing/unusable (fail-closed, no silent fallback)."""


@dataclass
class ProxyNode:
    name: str
    type: str
    raw: dict[str, Any] = field(repr=False)
    region: str = ""
    usable: bool = True
    reason: str = ""

    def view(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "region": self.region,
            "usable": self.usable,
            "reason": self.reason,
        }


def _region_of(name: str) -> str:
    for region, hints in _REGION_HINTS:
        if any(h.lower() in name.lower() for h in hints):
            return region
    return ""


def parse_clash_yaml(text: str) -> list[ProxyNode]:
    """Parse Clash/mihomo YAML proxies list. Errors never echo node secrets."""
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise AccountProxyError("缺少 PyYAML，无法解析订阅。") from exc
    try:
        data = yaml.safe_load(text)
    except Exception as exc:
        raise AccountProxyError(f"订阅 YAML 解析失败（{type(exc).__name__}）。") from None
    if not isinstance(data, dict) or not isinstance(data.get("proxies"), list):
        raise AccountProxyError("订阅内容不是 Clash YAML（缺 proxies 列表）。")
    nodes: list[ProxyNode] = []
    seen: set[str] = set()
    for item in data["proxies"]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        ntype = str(item.get("type") or "").strip().lower()
        if not name or name in seen:
            continue
        seen.add(name)
        usable, reason = True, ""
        if ntype in _UNUSABLE_REASONS:
            usable, reason = False, _UNUSABLE_REASONS[ntype]
        elif ntype not in _SUPPORTED:
            usable, reason = False, f"暂不支持的节点类型 {ntype or '未知'}"
        elif not item.get("server") or not item.get("uuid"):
            usable, reason = False, "节点缺 server/uuid"
        nodes.append(
            ProxyNode(name=name, type=ntype, raw=dict(item), region=_region_of(name),
                      usable=usable, reason=reason)
        )
    return nodes


def _detour_outbound(url: str) -> dict[str, Any]:
    """Existing egress proxy URL -> sing-box outbound used as detour."""
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "socks5", "socks5h") or not parsed.hostname:
        raise AccountProxyError("detour 出口代理地址无效（仅支持 http/socks5）。")
    out: dict[str, Any] = {
        "type": "socks" if scheme.startswith("socks") else "http",
        "tag": "upstream",
        "server": parsed.hostname,
        "server_port": parsed.port or (1080 if scheme.startswith("socks") else 8080),
    }
    if parsed.username:
        out["username"] = parsed.username
    if parsed.password:
        out["password"] = parsed.password
    if scheme == "https":
        out["tls"] = {"enabled": True, "server_name": parsed.hostname}
    return out


def vless_outbound(node: ProxyNode, *, tag: str, detour: bool) -> dict[str, Any]:
    """Clash vless node -> sing-box outbound. Unknown critical fields fail loud."""
    raw = node.raw
    out: dict[str, Any] = {
        "type": "vless",
        "tag": tag,
        "server": str(raw["server"]),
        "server_port": int(raw.get("port") or 443),
        "uuid": str(raw["uuid"]),
    }
    if raw.get("flow"):
        out["flow"] = str(raw["flow"])
    if detour:
        out["detour"] = "upstream"
    network = str(raw.get("network") or "tcp").lower()
    tls_on = bool(raw.get("tls")) or bool(raw.get("reality-opts"))
    if tls_on:
        tls: dict[str, Any] = {"enabled": True}
        servername = raw.get("servername") or raw.get("sni")
        if servername:
            tls["server_name"] = str(servername)
        if raw.get("skip-cert-verify"):
            tls["insecure"] = True
        fingerprint = raw.get("client-fingerprint")
        if fingerprint:
            tls["utls"] = {"enabled": True, "fingerprint": str(fingerprint)}
        reality = raw.get("reality-opts") or {}
        if reality:
            if not reality.get("public-key"):
                raise AccountProxyError(f"节点 {node.name} reality 缺 public-key。")
            tls["reality"] = {
                "enabled": True,
                "public_key": str(reality["public-key"]),
                "short_id": str(reality.get("short-id") or ""),
            }
        alpn = raw.get("alpn")
        if alpn:
            tls["alpn"] = [str(a) for a in alpn] if isinstance(alpn, list) else [str(alpn)]
        out["tls"] = tls
    if network == "ws":
        ws = raw.get("ws-opts") or {}
        transport: dict[str, Any] = {"type": "ws", "path": str(ws.get("path") or "/")}
        headers = ws.get("headers") or {}
        if headers:
            transport["headers"] = {str(k): str(v) for k, v in headers.items()}
        out["transport"] = transport
    elif network == "grpc":
        grpc = raw.get("grpc-opts") or {}
        out["transport"] = {
            "type": "grpc",
            "service_name": str(grpc.get("grpc-service-name") or ""),
        }
    elif network in ("tcp", ""):
        pass
    else:
        raise AccountProxyError(f"节点 {node.name} 传输方式 {network} 暂不支持。")
    return out


def build_singbox_config(
    selected: list[tuple[str, int, ProxyNode]], *, detour_url: str = ""
) -> dict[str, Any]:
    """selected: [(account_id, local_port, node)] -> sing-box config dict."""
    inbounds, outbounds, rules = [], [], []
    if detour_url.strip():
        outbounds.append(_detour_outbound(detour_url))
    for account_id, port, node in selected:
        in_tag = f"in-{account_id}"
        out_tag = f"node-{account_id}"
        inbounds.append({
            "type": "mixed", "tag": in_tag,
            "listen": "127.0.0.1", "listen_port": port,
        })
        # Self-hosted nodes may opt out with `detour: false` when chaining
        # through the egress proxy breaks them; airport nodes keep detour.
        use_detour = bool(detour_url.strip()) and node.raw.get("detour") is not False
        outbounds.append(vless_outbound(node, tag=out_tag, detour=use_detour))
        rules.append({"inbound": [in_tag], "outbound": out_tag})
    outbounds.append({"type": "block", "tag": "block"})
    return {
        "log": {"level": "warn"},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {"rules": rules, "final": "block"},
    }


def _public_socket(address: tuple) -> socket.socket:
    family, kind, proto, _, target = address
    ip = ipaddress.ip_address(target[0])
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local:
        raise OSError("非公网地址")
    return socket.socket(family, kind, proto)


async def _download_subscription(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.fragment:
        raise AccountProxyError("仅支持公网 HTTPS 订阅地址，不接受用户名、密码或片段。")
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(socket_factory=_public_socket),
        timeout=aiohttp.ClientTimeout(total=25), trust_env=False, auto_decompress=False,
        headers={"User-Agent": "clash.meta", "Accept-Encoding": "identity"},
    ) as client, client.get(url, allow_redirects=False) as response:
        if response.status != 200:
            raise AccountProxyError("订阅下载失败，请使用无需跳转的直接地址。")
        content = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            content.extend(chunk)
            if len(content) > 4 * 1024 * 1024:
                raise AccountProxyError("订阅超过 4 MiB。")
        return content.decode("utf-8-sig")


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as output:
            output.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass
class _Health:
    ok: bool | None = None
    latency_ms: int | None = None
    detail: str = "未检测"
    checked_at: float = 0.0


class AccountProxyManager:
    """Owns subscription, node selection, sing-box process and health state."""

    def __init__(
        self,
        settings: Any,
        *,
        process_runner: Callable[..., Any] | None = None,
        http_client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._settings = settings
        self._runner = process_runner or subprocess.Popen
        self._client_factory = http_client_factory or httpx.AsyncClient
        self._nodes: dict[str, ProxyNode] = {}
        self._ports: dict[str, int] = {}  # account_id -> local port
        self._health: dict[str, _Health] = {}
        self.operations = asyncio.Lock()
        self._probe_lock = asyncio.Lock()
        self._proc: Any = None
        self._load_error = ""
        self._loaded_at = 0.0
        self.source_cipher: Callable[..., Fernet] | None = None
        # Per-account proxy pool: {account:{mode,pool,current,sticky}}
        self._pools: dict[str, dict[str, Any]] = {}
        self._pools_loaded = False
        from muse_connect.core.extras import ProxyQuality
        self.quality = ProxyQuality()

    # -- config ---------------------------------------------------------
    @property
    def bindings(self) -> dict[str, str]:
        # Pool current selection overrides env binding per account.
        base = dict(self._settings.account_proxy_bindings())
        self._load_pools()
        for account_id, cfg in self._pools.items():
            if cfg.get("mode") == "global":
                base.pop(account_id, None)
            elif cfg.get("current"):
                base[account_id] = cfg["current"]
        return base

    # -- per-account proxy pool -----------------------------------------
    def _pools_path(self) -> Path:
        return self._dir / "pools.json"

    def _load_pools(self) -> None:
        if self._pools_loaded:
            return
        self._pools_loaded = True
        try:
            data = json.loads(self._pools_path().read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._pools = {str(k): v for k, v in data.items()
                               if isinstance(v, dict)}
        except Exception:
            self._pools = {}

    def _save_pools(self) -> None:
        _write_private(self._pools_path(),
                       json.dumps(self._pools, ensure_ascii=False, indent=2))

    def pool_config(self, account_id: str) -> dict[str, Any]:
        self._load_pools()
        cfg = dict(self._pools.get(account_id) or {})
        cfg.setdefault("mode", "manual")  # default: keep current binding
        cfg.setdefault("pool", [])
        cfg.setdefault("current", self._settings.account_proxy_bindings().get(account_id, ""))
        cfg.setdefault("sticky", True)
        return cfg

    def pool_candidates(self, account_id: str) -> list[str]:
        cfg = self.pool_config(account_id)
        pool = [n for n in cfg.get("pool") or []
                if n in self._nodes and self._nodes[n].usable]
        if cfg.get("pool"):
            return pool
        return self.usable_nodes()

    def usable_nodes(self) -> list[str]:
        return [node.name for node in self._nodes.values() if node.usable]

    def pool_revision(self, account_id: str) -> tuple[float, dict[str, Any]]:
        return self._loaded_at, self.pool_config(account_id)

    # A node picked by hand in the console is respected by the watchdog
    # auto-swap for this long (watchdog checks manual_lock_until).
    MANUAL_LOCK_SECONDS = 6 * 3600

    def set_pool(self, account_id: str, *, mode: str | None = None,
                 pool: list[str] | None = None, node: str | None = None,
                 sticky: bool | None = None,
                 manual: bool = False) -> dict[str, Any]:
        """Manual bind / auto switch / pool edit. Restarts sing-box.

        manual=True marks a hand-picked node from the console: mode is
        pinned to manual and manual_lock_until is set so the watchdog
        does not swap it away. If sing-box fails to stay up with the new
        selection, the previous binding is restored and an error raised.
        """
        cfg = self.pool_config(account_id)
        if mode == "global" and node is None and manual is False and pool is None and sticky is None:
            cfg.update(mode="global", current="", manual_lock_until=None)
            self._apply_pools({account_id: cfg})
            return self.pool_view(account_id)
        if (mode not in (None, "manual", "auto") or not isinstance(manual, bool)
                or (sticky is not None and not isinstance(sticky, bool))
                or (node is not None and (not isinstance(node, str) or not node or mode == "auto"))
                or (manual and not node)):
            raise AccountProxyError("节点策略无效。")
        if pool is not None:
            if not isinstance(pool, list) or any(not isinstance(name, str) or name not in self._nodes or not self._nodes[name].usable for name in pool):
                raise AccountProxyError("候选池包含不可用节点。")
            cfg["pool"] = list(dict.fromkeys(pool))
        if sticky is not None:
            cfg["sticky"] = bool(sticky)
        if node:
            if node not in self._nodes or not self._nodes[node].usable:
                raise AccountProxyError(f"节点「{node}」不存在或不可用。")
            cfg["current"] = node
            cfg["mode"] = "manual"
            if manual:
                cfg["manual_lock_until"] = time.time() + self.MANUAL_LOCK_SECONDS
        if mode in ("auto", "manual"):
            cfg["mode"] = mode
            if mode == "auto":
                cfg.pop("manual_lock_until", None)
        self._apply_pools({account_id: cfg})
        return self.pool_view(account_id)

    def bind_nodes(self, bindings: dict[str, str]) -> None:
        changes = {}
        for key, name in bindings.items():
            if not isinstance(name, str) or name not in self._nodes or not self._nodes[name].usable:
                raise AccountProxyError("分配中包含不可用节点，请重新选择。")
            changes[key] = dict(self.pool_config(key), current=name, mode="manual",
                                manual_lock_until=time.time() + self.MANUAL_LOCK_SECONDS)
        self._apply_pools(changes)

    def _apply_pools(self, changes: dict[str, dict[str, Any]], *, repick: bool = True) -> None:
        previous = self._pools.copy()
        previous_sticky = self.quality.sticky.copy()
        try:
            self._pools.update(changes)
            for account_id, cfg in changes.items():
                if repick and cfg["mode"] == "auto":
                    if not self._auto_pick(account_id):
                        raise AccountProxyError("没有可用的候选节点。")
                elif cfg.get("current"):
                    self.quality.sticky[account_id] = cfg["current"]
                else:
                    self.quality.sticky.pop(account_id, None)
        except AccountProxyError:
            self._pools = previous
            self.quality.sticky = previous_sticky
            raise
        try:
            self._save_pools()
            self._restart_checked()
        except (AccountProxyError, OSError, ValueError, KeyError, TypeError, AttributeError):
            self._pools = previous
            self.quality.sticky = previous_sticky
            try:
                self._save_pools()
                self._restart_checked()
            except (AccountProxyError, OSError, ValueError, KeyError, TypeError, AttributeError):
                raise AccountProxyError("节点切换失败，恢复服务失败，请检查 sing-box 和配置目录。") from None
            raise AccountProxyError("sing-box 启动失败，已回滚到原节点绑定。") from None
        for key in changes:
            self._health.pop(key, None)

    def restore_pool(self, account_id: str, previous: dict[str, Any]) -> None:
        self._apply_pools({account_id: previous}, repick=False)

    def _auto_pick(self, account_id: str) -> str | None:
        cfg = self.pool_config(account_id)
        candidates = self.pool_candidates(account_id)
        if not candidates:
            return None
        if cfg.get("sticky") and cfg.get("current") in candidates:
            self.quality.sticky[account_id] = cfg["current"]
        else:
            self.quality.sticky.pop(account_id, None)
        best = self.quality.pick(account_id, candidates)
        if best and best != cfg.get("current"):
            cfg["current"] = best
            self._pools[account_id] = cfg
            logger.info("proxy pool auto-pick %s -> %s", account_id, best)
        return best

    async def test_node(self, node_name: str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Speed-test one node via a temporary sing-box inbound."""
        node = self._nodes.get(node_name)
        if node is None or not node.usable:
            return {"node": node_name, "ok": False, "latency_ms": None,
                    "detail": "节点不存在或不可用"}
        async with self._probe_lock:
            return await self._probe_node(node, timeout)

    async def _probe_node(self, node: ProxyNode, timeout: float) -> dict[str, Any]:
        node_name = node.name
        port = next(number for number in range(18901, 65536) if number not in self._ports.values())
        config = build_singbox_config(
            [("test", port, node)], detour_url=self._detour_url())
        cfg_path = self._dir / "singbox-test.json"
        _write_private(cfg_path, json.dumps(config, ensure_ascii=False))
        binary = (getattr(self._settings, "singbox_bin", "") or "sing-box").strip()
        proc = None
        latency = 0
        ok, detail = False, ""
        try:
            proc = self._runner([binary, "run", "-c", str(cfg_path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            await asyncio.sleep(0.8)
            if proc.poll() is not None:
                raise AccountProxyError("测速代理启动失败")
            started = time.perf_counter()
            async with self._client_factory(
                    proxy=f"http://127.0.0.1:{port}", trust_env=False,
                    timeout=timeout, follow_redirects=True) as client:
                resp = await client.get("https://muse.ai/")
            latency = max(1, int((time.perf_counter() - started) * 1000))
            ok = resp.status_code < 500
            detail = f"HTTP {resp.status_code}"
        except Exception as exc:
            detail = f"连接失败（{type(exc).__name__}）"
        finally:
            try:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        await asyncio.to_thread(proc.wait, timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        await asyncio.to_thread(proc.wait, timeout=5)
            finally:
                cfg_path.unlink(missing_ok=True)
        stat = self.quality.record(node_name, ok, latency if ok else 0)
        return {"node": node_name, "ok": ok, "latency_ms": latency if ok else None,
                "detail": detail, "score": stat.score}

    async def test_pool(self, account_id: str) -> dict[str, Any]:
        results = []
        for name in self.pool_candidates(account_id):
            results.append(await self.test_node(name))
        cfg = self.pool_config(account_id)
        picked = cfg.get("current")
        return {"account_id": account_id, "results": results,
                "picked": picked, "pool": self.pool_view(account_id)}

    def pool_view(self, account_id: str) -> dict[str, Any]:
        cfg = self.pool_config(account_id)
        lock_until = cfg.get("manual_lock_until") or None
        return {
            "account_id": account_id,
            "mode": cfg.get("mode"),
            "sticky": cfg.get("sticky"),
            "current": cfg.get("current"),
            "manual_lock_until": lock_until,
            "manual_locked": bool(lock_until and lock_until > time.time()),
            "pool": cfg.get("pool") or [],
            "candidates": self.pool_candidates(account_id),
            "quality": self.quality.view(),
            "status": self.account_status(account_id),
        }

    def pools_view(self) -> dict[str, Any]:
        accounts = sorted(set(self.bindings) | set(self._pools))
        return {
            "enabled": self.enabled,
            "load_error": self._load_error,
            "nodes": [n.view() for n in self._nodes.values()],
            "accounts": [self.pool_view(a) for a in accounts],
            "quality": self.quality.view(),
            "source": self.source,
            "loaded_at": self._loaded_at or None,
        }

    @property
    def enabled(self) -> bool:
        return bool(self.bindings)

    @property
    def _dir(self) -> Path:
        return self._settings.data_dir / ("mock-account-proxy" if self._settings.muse_connect_mock else "account-proxy")

    def _detour_url(self) -> str:
        explicit = (getattr(self._settings, "account_proxy_detour", "") or "").strip()
        if explicit:
            return explicit
        # Default: chain through the existing egress (global muse proxy).
        return (self._settings.effective_proxy or "").strip()

    # -- subscription ---------------------------------------------------
    def _merge_extra_nodes(self) -> None:
        """Merge self-hosted nodes from a local Clash YAML file, if configured."""
        path = (
            getattr(self._settings, "account_proxy_extra_nodes_file", "") or ""
        ).strip()
        if not path:
            return
        try:
            nodes = parse_clash_yaml(Path(path).expanduser().read_text(encoding="utf-8"))
            for node in nodes:
                self._nodes[node.name] = node
            self._loaded_at = max(self._loaded_at, time.time())
            logger.info("extra proxy nodes loaded: %d nodes", len(nodes))
        except Exception as exc:  # never log node credentials
            detail = f"额外节点导入失败（{type(exc).__name__}）"
            self._load_error = f"{self._load_error}；{detail}" if self._load_error else detail
            logger.warning("extra proxy nodes import failed: %s", type(exc).__name__)

    @property
    def _override(self) -> Path:
        return self._dir / "source.enc"

    @property
    def source(self) -> str:
        if self._override.is_file():
            return "console"
        if self._settings.airport_subscription_file:
            return "file"
        if self._settings.airport_subscription_url:
            return "env"
        return "extra" if self._settings.account_proxy_extra_nodes_file else "none"

    def _saved_source(self) -> dict[str, str]:
        if not self._override.is_file():
            return {}
        if not self.source_cipher:
            raise AccountProxyError("订阅密钥不可用。")
        return json.loads(self.source_cipher().decrypt(self._override.read_bytes()))

    async def _fetch(self, override: str) -> str:
        if override:
            return await _download_subscription(override)
        file_path = self._settings.airport_subscription_file.strip()
        if file_path:
            return Path(file_path).expanduser().read_text(encoding="utf-8")
        url = self._settings.airport_subscription_url.strip()
        if not url:
            return ""
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as client:
            async with client.get(url, headers={"User-Agent": "clash.meta"}) as response:
                response.raise_for_status()
                return await response.text()

    def _restart_checked(self) -> None:
        self.start()
        if self.enabled and self._selected():
            time.sleep(0.6)
            if self._proc is None or self._proc.poll() is not None:
                raise AccountProxyError("sing-box 启动失败。")

    def _commit_source(self, url: str, text: str, nodes: list[ProxyNode], live: bool) -> None:
        previous = self._nodes, self._loaded_at, self._load_error
        self._nodes = {node.name: node for node in nodes}
        self._load_error = ""
        self._merge_extra_nodes()
        restarted = False
        try:
            if live or (url and self._override.is_file()):
                if not any(node.usable for node in self._nodes.values()) and (url or self.enabled or text):
                    raise AccountProxyError("订阅中没有可用节点。")
                if any(name not in self._nodes or not self._nodes[name].usable for name in self.bindings.values()):
                    raise AccountProxyError("新订阅缺少已绑定节点，请先调整绑定。")
            if live:
                restarted = self.enabled
                self._restart_checked()
            if url:
                if not self.source_cipher:
                    raise AccountProxyError("订阅密钥不可用。")
                payload = json.dumps({"url": url, "yaml": text}, ensure_ascii=False).encode()
                _write_private(self._override, self.source_cipher(create=True).encrypt(payload).decode())
            elif text:
                _write_private(self._dir / "subscription.yaml", text)
            if not url:
                self._override.unlink(missing_ok=True)
            self._loaded_at = time.time() if self._nodes else 0
            self._health.clear()
            self.quality.stats.clear()
        except Exception:
            self._nodes, self._loaded_at, self._load_error = previous
            if restarted:
                self._restart_checked()
            raise

    async def refresh_subscription(self, *, replace: str | None = None, live: bool = False) -> None:
        saved = {}
        try:
            if replace is None:
                saved = self._saved_source()
            url = replace if replace is not None else saved.get("url", "")
            text = await self._fetch(url)
            if not text and (url or self._settings.airport_subscription_file or self._settings.airport_subscription_url):
                raise AccountProxyError("订阅内容为空。")
            if not text and not self._settings.account_proxy_extra_nodes_file and replace is None:
                raise AccountProxyError("请先设置订阅来源。")
            nodes = await asyncio.to_thread(parse_clash_yaml, text) if text else []
            if text and not any(node.usable for node in nodes):
                raise AccountProxyError("订阅中没有可用节点。")
            commit = asyncio.create_task(asyncio.to_thread(self._commit_source, url, text, nodes, live))
            try:
                await asyncio.shield(commit)
            except asyncio.CancelledError:
                await commit
                raise
            return
        except Exception as exc:
            if live:
                if isinstance(exc, AccountProxyError):
                    raise
                raise AccountProxyError("导入失败，请检查订阅、数据目录与代理服务。") from None
            self._load_error = "订阅导入失败，尝试本地缓存"
            logger.warning("airport subscription import failed: %s", type(exc).__name__)
        cache = self._dir / "subscription.yaml"
        if self._override.is_file():
            cache = self._override
        if cache.is_file():
            try:
                text = saved["yaml"] if cache == self._override else cache.read_text(encoding="utf-8")
                nodes = parse_clash_yaml(text)
                self._nodes = {n.name: n for n in nodes}
                self._loaded_at = cache.stat().st_mtime
                self._merge_extra_nodes()
                return
            except Exception as exc:
                self._load_error = f"订阅缓存也不可用（{type(exc).__name__}）"
        self._merge_extra_nodes()
        if not self._nodes and not self._load_error:
            self._load_error = "未配置订阅来源（AIRPORT_SUBSCRIPTION_URL/FILE）"

    # -- lifecycle ------------------------------------------------------
    def _selected(self) -> list[tuple[str, int, ProxyNode]]:
        base = int(getattr(self._settings, "account_proxy_port_base", 17901) or 17901)
        selected = []
        ordered = sorted(self.bindings.items(), key=lambda kv: (kv[0] != "default", kv[0]))
        available = (port for port in range(base, 65536) if port not in self._ports.values())
        for account_id, node_name in ordered:
            if account_id not in self._ports:
                port = next(available, None)
                if port is None:
                    raise AccountProxyError("账号代理端口不足。")
                self._ports[account_id] = port
            port = self._ports[account_id]
            node = self._nodes.get(node_name)
            if node is None or not node.usable:
                continue  # surfaced via status/resolver fail-closed
            selected.append((account_id, port, node))
        return selected

    def start(self) -> None:
        """(Re)start sing-box for currently selected nodes. No-op if unbound."""
        self.stop()
        if not self.enabled:
            (self._dir / "singbox.json").unlink(missing_ok=True)
            return
        selected = self._selected()
        if not selected:
            return
        config = build_singbox_config(selected, detour_url=self._detour_url())
        config_path = self._dir / "singbox.json"
        _write_private(config_path, json.dumps(config, ensure_ascii=False, indent=2))
        binary = (getattr(self._settings, "singbox_bin", "") or "sing-box").strip()
        self._proc = self._runner(
            [binary, "run", "-c", str(config_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        logger.info("account proxy sing-box started for %d accounts", len(selected))

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    async def initialize(self) -> None:
        async with self.operations:
            if self._loaded_at or (not self.enabled and self.source == "none"):
                return
            await self.refresh_subscription()
            self.start()

    def close(self) -> None:
        self.stop()

    # -- resolution -----------------------------------------------------
    def proxy_url_for_account(self, account_id: str) -> str | None:
        """Local proxy URL for a bound account; None = unbound (global proxy).

        Bound but node missing/unusable/process down -> AccountProxyError
        (fail-closed: never silently change the account's egress IP).
        """
        node_name = self.bindings.get(account_id)
        if not node_name:
            return None
        node = self._nodes.get(node_name)
        if node is None:
            raise AccountProxyError(
                f"账号绑定的节点「{node_name}」不在订阅里（{self._load_error or '订阅未加载'}）。"
            )
        if not node.usable:
            raise AccountProxyError(f"账号绑定的节点「{node_name}」不可用：{node.reason}。")
        port = self._ports.get(account_id)
        if port is None or self._proc is None or self._proc.poll() is not None:
            raise AccountProxyError("账号代理 sing-box 未运行，请检查服务状态。")
        return f"http://127.0.0.1:{port}"

    def resolver_for(self, account_id: str) -> Callable[[], str | None]:
        return lambda: self.proxy_url_for_account(account_id)

    # -- health / status --------------------------------------------------
    async def check_health(self, account_id: str, *, timeout: float = 8.0) -> dict[str, Any]:
        health = self._health.setdefault(account_id, _Health())
        try:
            proxy = self.proxy_url_for_account(account_id)
        except AccountProxyError as exc:
            health.ok, health.detail = False, str(exc)
            health.checked_at = time.time()
            return self.account_status(account_id)
        if proxy is None:
            health.ok, health.detail = None, "未绑定节点，走全局代理"
            health.checked_at = time.time()
            return self.account_status(account_id)
        started = time.perf_counter()
        try:
            async with self._client_factory(
                proxy=proxy, trust_env=False, timeout=timeout, follow_redirects=True
            ) as client:
                resp = await client.get("https://muse.ai/")
            health.latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            health.ok = resp.status_code < 500
            health.detail = f"HTTP {resp.status_code}"
        except Exception as exc:
            health.latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            health.ok, health.detail = False, f"连接失败（{type(exc).__name__}）"
        health.checked_at = time.time()
        node_name = self.bindings.get(account_id, "")
        if node_name:
            self.quality.record(node_name, bool(health.ok),
                                health.latency_ms or 0)
        return self.account_status(account_id)

    def failover(self, account_id: str) -> str | None:
        cfg = self.pool_config(account_id)
        if cfg["mode"] != "auto" or (cfg.get("manual_lock_until") or 0) > time.time():
            return None
        others = [name for name in self.pool_candidates(account_id) if name != cfg["current"]]
        if not others:
            return None
        scores = {row["node"]: row["score"] for row in self.quality.view()}
        target = max(others, key=lambda name: scores.get(name, 50))
        cfg["current"] = target
        self._apply_pools({account_id: cfg}, repick=False)
        return target

    async def check_all_health(self) -> list[dict[str, Any]]:
        return list(await asyncio.gather(
            *(self.check_health(a) for a in sorted(self.bindings))
        ))

    def account_status(self, account_id: str) -> dict[str, Any]:
        node_name = self.bindings.get(account_id, "")
        node = self._nodes.get(node_name)
        health = self._health.get(account_id, _Health())
        return {
            "account_id": account_id,
            "node": node_name,
            "region": node.region if node else "",
            "type": node.type if node else "",
            "usable": bool(node and node.usable),
            "reason": (node.reason if node else ("节点不在订阅里" if node_name else "")),
            "local_port": self._ports.get(account_id),
            "singbox_running": bool(self._proc is not None and self._proc.poll() is None),
            "health_ok": health.ok,
            "latency_ms": health.latency_ms,
            "health_detail": health.detail,
            "checked_at": health.checked_at or None,
        }

    def status_view(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "load_error": self._load_error,
            "loaded_at": self._loaded_at or None,
            "nodes": [n.view() for n in self._nodes.values()],
            "accounts": [self.account_status(a) for a in sorted(self.bindings)],
            "pools": self.pools_view()["accounts"],
            "quality": self.quality.view(),
        }

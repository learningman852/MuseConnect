"""Mock tests for per-account airport proxy nodes. No network, fake nodes only."""
import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muse_connect.account_proxy import (
    AccountProxyError,
    AccountProxyManager,
    _download_subscription,
    _public_socket,
    build_singbox_config,
    parse_clash_yaml,
)
from muse_connect.config import Settings

MOCK_YAML = """
proxies:
  - name: 日本东京 01
    type: vless
    server: jp.example.com
    port: 443
    uuid: 11111111-1111-1111-1111-111111111111
    flow: xtls-rprx-vision
    tls: true
    servername: www.example.com
    client-fingerprint: chrome
    reality-opts:
      public-key: FAKEPUBKEY
      short-id: ab12
  - name: 美国洛杉矶 01
    type: vless
    server: us.example.com
    port: 8443
    uuid: 22222222-2222-2222-2222-222222222222
    tls: true
    servername: us.example.com
    detour: false
    network: ws
    ws-opts:
      path: /ws
      headers: {Host: us.example.com}
  - name: 香港 hysteria2 01
    type: hysteria2
    server: hk.example.com
    port: 443
    password: fakepass
"""


class FakeProc:
    def __init__(self):
        self.terminated = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminated = True


def make_settings(tmp_path, **kw):
    sub = tmp_path / "sub.yaml"
    sub.write_text(MOCK_YAML, encoding="utf-8")
    return Settings(
        muse_connect_data_dir=tmp_path / "data",
        airport_subscription_file=str(sub),
        account_proxy_nodes="default=日本东京 01;acct1=美国洛杉矶 01",
        account_proxy_detour="http://127.0.0.1:7890",
        **kw,
    )


def test_parse_and_usable_flags():
    nodes = parse_clash_yaml(MOCK_YAML)
    by_name = {n.name: n for n in nodes}
    assert by_name["日本东京 01"].usable and by_name["日本东京 01"].region == "日本"
    assert by_name["美国洛杉矶 01"].region == "美国"
    hk = by_name["香港 hysteria2 01"]
    assert not hk.usable and "UDP" in hk.reason
    # view must not leak credentials
    blob = json.dumps([n.view() for n in nodes])
    assert "11111111" not in blob and "fakepass" not in blob and "FAKEPUBKEY" not in blob


def test_singbox_config_shape():
    nodes = {n.name: n for n in parse_clash_yaml(MOCK_YAML)}
    cfg = build_singbox_config(
        [("default", 17901, nodes["日本东京 01"]), ("acct1", 17902, nodes["美国洛杉矶 01"])],
        detour_url="http://127.0.0.1:7890",
    )
    assert [i["listen_port"] for i in cfg["inbounds"]] == [17901, 17902]
    assert all(i["listen"] == "127.0.0.1" for i in cfg["inbounds"])
    outs = {o["tag"]: o for o in cfg["outbounds"]}
    jp = outs["node-default"]
    assert jp["detour"] == "upstream" and jp["flow"] == "xtls-rprx-vision"
    assert jp["tls"]["reality"]["public_key"] == "FAKEPUBKEY"
    assert jp["tls"]["utls"]["fingerprint"] == "chrome"
    us = outs["node-acct1"]
    assert "detour" not in us  # self-hosted node opted out of egress detour
    assert us["transport"] == {"type": "ws", "path": "/ws",
                                "headers": {"Host": "us.example.com"}}
    assert outs["upstream"]["type"] == "http"
    assert cfg["route"]["rules"] == [
        {"inbound": ["in-default"], "outbound": "node-default"},
        {"inbound": ["in-acct1"], "outbound": "node-acct1"},
    ]


def test_manager_lifecycle_and_fail_closed(tmp_path):
    async def run():
        settings = make_settings(tmp_path)
        started = {}

        def fake_runner(cmd, **kw):
            started["cmd"] = cmd
            return FakeProc()

        mgr = AccountProxyManager(settings, process_runner=fake_runner)
        await mgr.initialize()
        assert mgr.proxy_url_for_account("default") == "http://127.0.0.1:17901"
        assert mgr.proxy_url_for_account("acct1") == "http://127.0.0.1:17902"
        assert mgr.proxy_url_for_account("unbound") is None  # global fallback
        # cache + singbox config are 0600
        for name in ("subscription.yaml", "singbox.json"):
            path = settings.data_dir / "account-proxy" / name
            assert path.is_file() and path.stat().st_size > 0
            if os.name == "posix":
                mode = stat.S_IMODE(path.stat().st_mode)
                assert mode == 0o600, (name, oct(mode))
        # status view leaks nothing
        blob = json.dumps(mgr.status_view(), ensure_ascii=False)
        assert "11111111" not in blob and "FAKEPUBKEY" not in blob
        mgr.close()
        # bound but process down -> fail closed
        try:
            mgr.proxy_url_for_account("default")
            raise AssertionError("should fail closed")
        except AccountProxyError:
            pass

    asyncio.run(run())


def test_bound_unusable_or_missing_node(tmp_path):
    async def run():
        settings = make_settings(tmp_path)
        settings.account_proxy_nodes = "default=香港 hysteria2 01;acct1=不存在的节点"
        mgr = AccountProxyManager(settings, process_runner=lambda *a, **k: FakeProc())
        await mgr.initialize()
        for account in ("default", "acct1"):
            try:
                mgr.proxy_url_for_account(account)
                raise AssertionError(account)
            except AccountProxyError:
                pass
        status = {a["account_id"]: a for a in mgr.status_view()["accounts"]}
        assert status["default"]["usable"] is False
        assert status["acct1"]["reason"] == "节点不在订阅里"

    asyncio.run(run())


def test_health_check_mock(tmp_path):
    async def run():
        settings = make_settings(tmp_path)

        class FakeResp:
            status_code = 302

        class FakeClient:
            def __init__(self, **kw):
                self.kw = kw

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url):
                assert url == "https://muse.ai/"
                assert self.kw["proxy"] == "http://127.0.0.1:17901"
                return FakeResp()

        mgr = AccountProxyManager(
            settings, process_runner=lambda *a, **k: FakeProc(),
            http_client_factory=FakeClient,
        )
        await mgr.initialize()
        result = await mgr.check_health("default")
        assert result["health_ok"] is True and result["latency_ms"] >= 1
        mgr.close()

    asyncio.run(run())


def test_config_parse():
    s = Settings(account_proxy_nodes="default=日本 01;acct1=美国 01")
    assert s.account_proxy_bindings() == {"default": "日本 01", "acct1": "美国 01"}
    try:
        Settings(account_proxy_nodes="a=x;a=y").account_proxy_bindings()
        raise AssertionError("dup")
    except ValueError:
        pass


async def test_subscription_rejects_non_public_sources():
    for url in ("http://example.invalid/", "https://user:pass@example.invalid/", "file:///dev/null"):
        with pytest.raises(AccountProxyError):
            await _download_subscription(url)
    for host in ("127.0.0.1", "::1", "169.254.169.254", "192.168.0.1", "::ffff:10.0.0.1", "224.0.0.1"):
        with pytest.raises(OSError):
            _public_socket((0, 0, 0, "", (host, 443)))


async def test_probe_failure_cleans_up_without_changing_binding(tmp_path):
    def unavailable(*args, **kwargs):
        raise FileNotFoundError("private path")

    manager = AccountProxyManager(make_settings(tmp_path), process_runner=unavailable)
    await manager.refresh_subscription()
    before = manager.bindings
    result = await manager.test_node("日本东京 01")
    assert not result["ok"] and "private" not in result["detail"]
    assert not (manager._dir / "singbox-test.json").exists()
    assert manager.bindings == before


async def test_pool_limits_failover_and_preserves_ports(tmp_path, monkeypatch):
    manager = AccountProxyManager(make_settings(tmp_path), process_runner=lambda *args, **kwargs: FakeProc())
    monkeypatch.setattr("muse_connect.account_proxy.time.sleep", lambda seconds: None)
    await manager.initialize()
    before = manager.proxy_url_for_account("acct1")
    manager.bind_nodes({"aaa": "日本东京 01"})
    assert manager.proxy_url_for_account("acct1") == before
    manager.set_pool("default", mode="auto", pool=["日本东京 01"])
    assert manager.failover("default") is None
    manager.set_pool("default", mode="auto", pool=[])
    assert manager.failover("default") == "美国洛杉矶 01"
    assert manager.bindings["default"] == "美国洛杉矶 01"
    manager.set_pool("default", node="日本东京 01", manual=True)
    assert manager.failover("default") is None
    with pytest.raises(AccountProxyError):
        manager.set_pool("default", mode="auto", sticky="false")
    manager.set_pool("default", mode="global")
    assert manager.proxy_url_for_account("default") is None
    assert "default" not in AccountProxyManager(manager._settings).bindings
    manager.close()


def test_manual_bind_lock_and_rollback(tmp_path):
    async def run():
        settings = make_settings(tmp_path)
        mgr = AccountProxyManager(settings, process_runner=lambda *a, **k: FakeProc())
        await mgr.initialize()
        # hand-picked node from the console: manual mode + watchdog lock
        view = mgr.set_pool("default", node="美国洛杉矶 01", manual=True)
        assert view["current"] == "美国洛杉矶 01"
        assert view["mode"] == "manual" and view["manual_locked"] is True
        assert view["manual_lock_until"] > 0
        # other account untouched
        assert mgr.pool_view("acct1")["current"] == "美国洛杉矶 01"
        assert mgr.pool_view("acct1")["manual_locked"] is False
        # auto mode clears the lock
        view = mgr.set_pool("default", mode="auto")
        assert view["mode"] == "auto" and view["manual_locked"] is False
        # unusable node rejected, binding unchanged
        try:
            mgr.set_pool("default", node="香港 hysteria2 01", manual=True)
            raise AssertionError("unusable")
        except AccountProxyError:
            pass
        mgr.close()

        # sing-box dying on the new config rolls back to the previous node
        class DeadProc(FakeProc):
            def poll(self):
                return 1

        mgr2 = AccountProxyManager(settings, process_runner=lambda *a, **k: DeadProc())
        await mgr2.refresh_subscription()
        before = mgr2.pool_view("acct1")["current"]
        try:
            mgr2.set_pool("acct1", node="日本东京 01", manual=True)
            raise AssertionError("rollback")
        except AccountProxyError:
            pass
        assert mgr2.pool_view("acct1")["current"] == before
        mgr2.close()

    asyncio.run(run())

import test from "node:test";
import assert from "node:assert/strict";
import {
  FAILOVER_STRATEGIES, failoverChanged, normalizeFailover, parseQuotaThreshold, togglePoolMember,
} from "../src/lib/failover.ts";
import { backupDownloadPath, createApi, login, logout, session } from "../src/lib/api.ts";

test("console sends password only on login and scopes bot and proxy changes to the target", async (context) => {
  const calls = [];
  context.mock.method(globalThis, "fetch", async (url, options) => {
    calls.push({ url, ...options });
    return Response.json({ ok: true });
  });
  await login("operator", "test password", false);
  await session();
  const api = createApi("default");
  await api.bindBot("second", "bot-secret");
  await api.setNode("second", "Tokyo");
  await api.setNode("second", null);
  await logout();
  assert.deepEqual(calls.map((call) => call.url), [
    "/api/auth/login", "/api/auth/session", "/api/accounts/second/telegram-bot",
    "/api/proxy/pool/second", "/api/proxy/pool/second", "/api/auth/logout",
  ]);
  for (const call of calls) {
    assert.equal(call.headers.has("Authorization"), false);
    if (call.method) assert.equal(call.headers.get("X-Muse-Console"), "1");
  }
  assert.deepEqual(JSON.parse(calls[0].body), { username: "operator", password: "test password", setup: false });
  assert.ok(calls.slice(1).every((call) => !call.body?.includes("test password")));
  assert.deepEqual(JSON.parse(calls[2].body), { bot_token: "bot-secret" });
  assert.deepEqual(JSON.parse(calls[3].body), { node: "Tokyo", manual: true });
  assert.deepEqual(JSON.parse(calls[4].body), { mode: "auto" });
});

test("scopes batch operations and keeps the subscription out of URLs", async (context) => {
  const calls = [];
  context.mock.method(globalThis, "fetch", async (url, options) => {
    calls.push([url, JSON.parse(options.body)]);
    return Response.json({ ok: true });
  });
  const api = createApi("default");
  await api.batchAccounts(["second"], "verify");
  await api.bindNodes({ second: "Tokyo" });
  await api.setNode("second", null, { sticky: false, pool: ["Tokyo"] });
  await api.setSubscription("https://example.invalid/private");
  await api.setSubscription(null);
  await api.checkWatchdog();
  const control = { bot: "default", admin: "20", pool: ["second"], minimum: 25, alerts: true };
  await api.moveAccounts(["second"], "备用");
  await api.saveTelegramControl(control);
  await api.testTelegramControl();
  assert.deepEqual(calls, [
    ["/api/account-batch", { ids: ["second"], action: "verify" }],
    ["/api/proxy/bindings", { bindings: { second: "Tokyo" } }],
    ["/api/proxy/pool/second", { mode: "auto", sticky: false, pool: ["Tokyo"] }],
    ["/api/proxy/subscription", { url: "https://example.invalid/private" }],
    ["/api/proxy/subscription", { reset: true }],
    ["/api/watchdog/check", {}],
    ["/api/account-group", { ids: ["second"], group: "备用" }],
    ["/api/telegram-control", control],
    ["/api/telegram-control/test", {}],
  ]);
});

test("normalizes failover policy defaults and invalid fields", () => {
  assert.deepEqual(normalizeFailover(undefined), {
    enabled: false, strategy: "priority", pool: [], quota_threshold_percent: 95,
  });
  assert.deepEqual(normalizeFailover({
    enabled: true, strategy: "least_used", pool: ["a", "a", "b"], quota_threshold_percent: 80,
  }), {
    enabled: true, strategy: "least_used", pool: ["a", "b"], quota_threshold_percent: 80,
  });
  assert.equal(FAILOVER_STRATEGIES.length, 3);
  assert.equal(normalizeFailover({ strategy: "unknown", quota_threshold_percent: 120 }).strategy, "priority");
  assert.equal(normalizeFailover({ quota_threshold_percent: 120 }).quota_threshold_percent, 95);
});

test("validates quota thresholds and edits the account pool", () => {
  assert.equal(parseQuotaThreshold(" 95 "), 95);
  assert.equal(parseQuotaThreshold("1.5"), 1.5);
  for (const value of ["", "0", "100.1", "nan", "abc"]) assert.equal(parseQuotaThreshold(value), null);
  assert.deepEqual(togglePoolMember(["a"], "b", true), ["a", "b"]);
  assert.deepEqual(togglePoolMember(["a", "b"], "a", true), ["a", "b"]);
  assert.deepEqual(togglePoolMember(["a", "b"], "a", false), ["b"]);
});

test("detects failover changes including pool order", () => {
  const saved = { enabled: true, strategy: "round_robin", pool: ["a", "b"], quota_threshold_percent: 90 };
  assert.equal(failoverChanged(saved, { ...saved, pool: ["a", "b"] }), false);
  assert.equal(failoverChanged(saved, { ...saved, pool: ["b", "a"] }), true);
  assert.equal(failoverChanged(saved, { ...saved, strategy: "priority" }), true);
  assert.equal(failoverChanged(saved, { ...saved, quota_threshold_percent: 91 }), true);
});

test("builds backup download paths with encoded one-time tickets", () => {
  assert.equal(
    backupDownloadPath("a b.zip", "ticket/+="),
    "/api/system/backups/a%20b.zip/download?ticket=ticket%2F%2B%3D",
  );
  assert.equal(backupDownloadPath("backup.zip"), "/api/system/backups/backup.zip/download");
});

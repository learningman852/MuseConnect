"""A/C/D/E 核心: 每bot配置隔离/回推/共享记忆/运维 (任务编排已停用).

Design (astra): single-process + existing SQLite + asyncio, no Redis.
All state in the primary store DB (notebook tables) or per-account
profile stores (bot config), never shared mutable globals.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# ---------- A: per-bot config isolation ----------
BOT_CONFIG_FIELDS = (
    "telegram_admin_users", "telegram_allowed_users", "telegram_allowed_groups",
    "telegram_parse_mode", "telegram_reactions_enabled", "proxy_only",
    "stt_model", "stt_language", "tts_provider", "tts_voice", "tts_rate",
    "tts_language",
)

def parse_account_configs(raw: str) -> dict[str, dict[str, Any]]:
    """TELEGRAM_ACCOUNT_CONFIGS JSON: {account_id: {field: value}}."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for acct, cfg in data.items():
        if isinstance(cfg, dict):
            out[str(acct)] = {k: v for k, v in cfg.items() if k in BOT_CONFIG_FIELDS}
    return out

def apply_bot_config(settings: Any, account_id: str) -> Any:
    """Deep-copy settings with this bot's overrides; never mutate shared."""
    overrides = parse_account_configs(
        getattr(settings, "telegram_account_configs", "") or ""
    ).get(account_id, {})
    if not overrides:
        return settings.model_copy(deep=True)
    return settings.model_copy(deep=True, update=overrides)

# ---------- C: push modes ----------
PUSH_MODES = ("all", "summary", "both")

def quota_ranking(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unknown quota sorts last, never treated as full/zero."""
    def key(a: dict[str, Any]):
        rem = a.get("quota_remaining_percent")
        return (rem is None, -(rem or 0))
    return sorted(accounts, key=key)

def best_account(accounts: list[dict[str, Any]]) -> dict[str, Any] | None:
    for a in quota_ranking(accounts):
        if a.get("connected") and not a.get("expired") \
                and (a.get("quota_remaining_percent") or 0) > 0:
            return a
    return None

# ---------- D: shared context / roles / conclusions / notebook ----------
class Notebook:
    """Versioned notes; AI edit/delete needs confirm, soft-delete, undo."""
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE IF NOT EXISTS memory_items(
            id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT,
            account_id TEXT, deleted INT DEFAULT 0, version INT DEFAULT 1,
            updated_at REAL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS memory_versions(
            item_id TEXT, version INT, body TEXT, actor TEXT, created_at REAL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS pending_actions(
            id TEXT PRIMARY KEY, item_id TEXT, action TEXT, payload TEXT,
            actor TEXT, created_at REAL, expires_at REAL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS account_roles(
            account_id TEXT PRIMARY KEY, role TEXT, prompt TEXT)""")
        return conn
    def add(self, kind: str, title: str, body: str, actor: str = "") -> str:
        item_id = uuid.uuid4().hex[:12]
        conn = self._conn()
        try:
            conn.execute("INSERT INTO memory_items VALUES (?,?,?,?,?,0,1,?)",
                         (item_id, kind, title, body, actor, time.time()))
            conn.execute("INSERT INTO memory_versions VALUES (?,?,?,?,?)",
                         (item_id, 1, body, actor, time.time()))
            conn.commit()
            return item_id
        finally:
            conn.close()
    def list(self, kind: str = "", limit: int = 50) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            sql = "SELECT * FROM memory_items WHERE deleted=0"
            args: list[Any] = []
            if kind:
                sql += " AND kind=?"
                args.append(kind)
            sql += " ORDER BY updated_at DESC LIMIT ?"
            args.append(limit)
            return [dict(r) for r in conn.execute(sql, args)]
        finally:
            conn.close()
    def propose(self, item_id: str, action: str, payload: str, actor: str) -> str:
        """Edit/delete by AI: pending until user confirms."""
        pid = uuid.uuid4().hex[:12]
        conn = self._conn()
        try:
            conn.execute("INSERT INTO pending_actions VALUES (?,?,?,?,?,?,?)",
                         (pid, item_id, action, payload, actor,
                          time.time(), time.time() + 86400))
            conn.commit()
            return pid
        finally:
            conn.close()
    def confirm(self, pending_id: str) -> bool:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM pending_actions WHERE id=?",
                               (pending_id,)).fetchone()
            if not row or row["expires_at"] < time.time():
                return False
            item = conn.execute("SELECT * FROM memory_items WHERE id=?",
                                (row["item_id"],)).fetchone()
            if not item:
                return False
            version = item["version"] + 1
            if row["action"] == "delete":
                conn.execute("UPDATE memory_items SET deleted=1,version=?,updated_at=? WHERE id=?",
                             (version, time.time(), row["item_id"]))
            else:
                conn.execute("UPDATE memory_items SET body=?,version=?,updated_at=? WHERE id=?",
                             (row["payload"], version, time.time(), row["item_id"]))
            conn.execute("INSERT INTO memory_versions VALUES (?,?,?,?,?)",
                         (row["item_id"], version, row["payload"], row["actor"], time.time()))
            conn.execute("DELETE FROM pending_actions WHERE id=?", (pending_id,))
            conn.commit()
            return True
        finally:
            conn.close()
    def undo(self, item_id: str) -> bool:
        conn = self._conn()
        try:
            item = conn.execute("SELECT * FROM memory_items WHERE id=?",
                                (item_id,)).fetchone()
            if not item:
                return False
            prev = conn.execute(
                "SELECT * FROM memory_versions WHERE item_id=? AND version<? "
                "ORDER BY version DESC LIMIT 1",
                (item_id, item["version"])).fetchone()
            version = item["version"] + 1
            conn.execute(
                "UPDATE memory_items SET body=?,deleted=0,version=?,updated_at=? WHERE id=?",
                (prev["body"] if prev else item["body"], version, time.time(), item_id))
            conn.execute("INSERT INTO memory_versions VALUES (?,?,?,?,?)",
                         (item_id, version, prev["body"] if prev else item["body"],
                          "undo", time.time()))
            conn.commit()
            return True
        finally:
            conn.close()
    def set_role(self, account_id: str, role: str, prompt: str = "") -> None:
        conn = self._conn()
        try:
            conn.execute("INSERT OR REPLACE INTO account_roles VALUES (?,?,?)",
                         (account_id, role, prompt))
            conn.commit()
        finally:
            conn.close()
    def context_for(self, account_id: str) -> str:
        conn = self._conn()
        try:
            role = conn.execute("SELECT * FROM account_roles WHERE account_id=?",
                                (account_id,)).fetchone()
            parts = []
            if role:
                parts.append(f"你的角色: {role['role']} {role['prompt']}")
            for kind in ("conclusion", "note", "context"):
                for r in conn.execute(
                        "SELECT title,body FROM memory_items WHERE deleted=0 AND kind=? "
                        "ORDER BY updated_at DESC LIMIT 10", (kind,)):
                    parts.append(f"[{kind}] {r['title']}: {r['body']}")
            return "\n".join(parts)
        finally:
            conn.close()

# ---------- E: proxy quality / login health / backup / search ----------
@dataclass
class ProxyStat:
    node: str
    ok: int = 0
    fail: int = 0
    latency_ms: float = 0.0
    consecutive_fail: int = 0
    @property
    def score(self) -> float:
        total = self.ok + self.fail
        rate = self.ok / total if total else 0.5
        lat = 1.0 / (1.0 + self.latency_ms / 2000.0) if self.latency_ms else 0.5
        return round(100 * (0.7 * rate + 0.3 * lat)
                     - 10 * min(self.consecutive_fail, 5), 1)

class ProxyQuality:
    """Score + sticky binding: keep node unless it keeps failing."""
    def __init__(self):
        self.stats: dict[str, ProxyStat] = {}
        self.sticky: dict[str, str] = {}
    def record(self, node: str, ok: bool, latency_ms: float = 0) -> ProxyStat:
        s = self.stats.setdefault(node, ProxyStat(node))
        if ok:
            s.ok += 1
            s.consecutive_fail = 0
            s.latency_ms = latency_ms or s.latency_ms
        else:
            s.fail += 1
            s.consecutive_fail += 1
        return s
    def pick(self, account_id: str, candidates: list[str]) -> str | None:
        current = self.sticky.get(account_id)
        if current in candidates:
            stat = self.stats.get(current)
            if stat is None or stat.consecutive_fail < 3:
                return current  # sticky
        best = max(candidates,
                   key=lambda n: self.stats.get(n, ProxyStat(n)).score,
                   default=None)
        if best:
            self.sticky[account_id] = best
        return best
    def view(self) -> list[dict[str, Any]]:
        return [{"node": s.node, "score": s.score, "ok": s.ok, "fail": s.fail,
                 "latency_ms": s.latency_ms,
                 "consecutive_fail": s.consecutive_fail}
                for s in sorted(self.stats.values(), key=lambda x: -x.score)]

def login_health(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for a in accounts:
        if a.get("expired"):
            state = "expired"
        elif not a.get("connected"):
            state = "disconnected"
        elif a.get("quota_remaining_percent") is not None and a["quota_remaining_percent"] <= 0:
            state = "quota_empty"
        else:
            state = "healthy"
        out.append({"account_id": a.get("account_id"), "health": state,
                    "connected": bool(a.get("connected")),
                    "expired": bool(a.get("expired")),
                    "quota_remaining_percent": a.get("quota_remaining_percent")})
    return out

def encrypted_backup(db_path: Path, out_path: Path, key: bytes) -> dict[str, Any]:
    from cryptography.fernet import Fernet
    data = Path(db_path).read_bytes()
    token = Fernet(key).encrypt(data)
    Path(out_path).write_bytes(token)
    return {"path": str(out_path), "bytes": len(token),
            "sha256": hashlib.sha256(token).hexdigest()}

def decrypt_backup(path: Path, key: bytes) -> bytes:
    from cryptography.fernet import Fernet
    return Fernet(key).decrypt(Path(path).read_bytes())

class SearchIndex:
    """FTS5 full-text search + export over notebook/task/activity text."""
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search_fts "
                         "USING fts5(title, body, kind, ref_id)")
        except sqlite3.OperationalError:
            conn.execute("CREATE TABLE IF NOT EXISTS search_fts("
                         "title TEXT, body TEXT, kind TEXT, ref_id TEXT)")
        return conn
    def index(self, title: str, body: str, kind: str, ref_id: str) -> None:
        conn = self._conn()
        try:
            conn.execute("DELETE FROM search_fts WHERE ref_id=?", (ref_id,))
            conn.execute("INSERT INTO search_fts VALUES (?,?,?,?)",
                         (title, body, kind, ref_id))
            conn.commit()
        finally:
            conn.close()
    def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            try:
                rows = conn.execute(
                    "SELECT title,body,kind,ref_id FROM search_fts "
                    "WHERE search_fts MATCH ? LIMIT ?", (query, limit)).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(
                    "SELECT title,body,kind,ref_id FROM search_fts "
                    "WHERE title LIKE ? OR body LIKE ? LIMIT ?",
                    (f"%{query}%", f"%{query}%", limit)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    def export(self, fmt: str = "md") -> str:
        conn = self._conn()
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT title,body,kind,ref_id FROM search_fts")]
        finally:
            conn.close()
        if fmt == "json":
            return json.dumps(rows, ensure_ascii=False, indent=2)
        if fmt == "csv":
            def esc(value):
                return '"' + str(value).replace('"', '""') + '"'

            lines = ["kind,ref_id,title,body"]
            for r in rows:
                lines.append(",".join(esc(r[k]) for k in
                                      ("kind", "ref_id", "title", "body")))
            return "\n".join(lines)
        return "\n\n".join(f"## [{r['kind']}] {r['title']}\n{r['body']}"
                           for r in rows)

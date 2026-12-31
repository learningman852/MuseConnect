import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from cryptography.fernet import Fernet

import muse_connect.core.extras as extras
from muse_connect.core.extras import (
    Notebook,
    ProxyQuality,
    SearchIndex,
    best_account,
    decrypt_backup,
    encrypted_backup,
    login_health,
    parse_account_configs,
    quota_ranking,
)


def test_bot_config_parse():
    cfg = parse_account_configs('{"a":{"telegram_parse_mode":"Markdown","evil":1}}')
    assert cfg == {"a": {"telegram_parse_mode": "Markdown"}}
    assert parse_account_configs("bad") == {}

def test_task_orchestration_retired():
    # /all /lead dispatch removed 2026-12-20; group chat modes stay.
    assert not hasattr(extras, "Orchestrator")
    assert not hasattr(extras, "TaskStore")
    assert not hasattr(extras, "format_run")
    from muse_connect.core.router import _ADMIN_COMMANDS, _KNOWN_COMMANDS, _RETIRED_COMMANDS
    assert _RETIRED_COMMANDS == {"/all", "/lead"}
    assert not (_RETIRED_COMMANDS & _ADMIN_COMMANDS)
    assert _RETIRED_COMMANDS <= _KNOWN_COMMANDS
    from muse_connect.core.group_chat import GroupChat
    ann = str(GroupChat.model_fields["orchestration_mode"].annotation)
    for mode in ("mention_or_all", "round_robin", "moderator"):
        assert mode in ann

def test_notebook_confirm_undo(tmp_path):
    nb = Notebook(tmp_path/"n.db")
    item = nb.add("note", "t", "v1", "ai")
    pid = nb.propose(item, "edit", "v2", "ai")
    assert nb.list()[0]["body"] == "v1"  # not applied before confirm
    assert nb.confirm(pid) and nb.list()[0]["body"] == "v2"
    assert nb.undo(item) and nb.list()[0]["body"] == "v1"
    nb.set_role("a", "主持人")
    assert "主持人" in nb.context_for("a")

def test_proxy_quota_health(tmp_path):
    pq = ProxyQuality()
    pq.record("n1", True, 1000)
    pq.record("n2", False)
    assert pq.pick("a", ["n1", "n2"]) == "n1"
    assert pq.pick("a", ["n1", "n2"]) == "n1"  # sticky
    rows = [{"account_id":"a","connected":True,"quota_remaining_percent":10},
            {"account_id":"b","connected":True,"quota_remaining_percent":None},
            {"account_id":"c","connected":True,"quota_remaining_percent":90}]
    assert [r["account_id"] for r in quota_ranking(rows)] == ["c","a","b"]
    assert best_account(rows)["account_id"] == "c"
    assert login_health(rows)[0]["health"] == "healthy"

def test_backup_search(tmp_path):
    db = tmp_path/"x.db"
    db.write_bytes(b"hello-db")
    key = Fernet.generate_key()
    info = encrypted_backup(db, tmp_path/"b.bin", key)
    assert info["bytes"] == (tmp_path / "b.bin").stat().st_size
    assert decrypt_backup(tmp_path/"b.bin", key) == b"hello-db"
    si = SearchIndex(tmp_path/"s.db")
    si.index("标题", "油亮丝袜内容", "note", "1")
    assert si.search("丝袜") or si.search("标题")
    assert "标题" in si.export("md") and "标题" in si.export("json")

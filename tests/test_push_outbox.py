"""Unit tests: push error classification, transactional outbox, persistence."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muse_connect.core.push_errors import classify_push_error
from muse_connect.store import StateStore


class FakeTGError(RuntimeError):
    def __init__(self, msg, status_code=None, retry_after=0):
        super().__init__(msg)
        self.status_code = status_code
        self.retry_after = retry_after


def test_classification():
    assert classify_push_error(FakeTGError("Unauthorized", 401)).kind == "blocked"
    assert classify_push_error(FakeTGError("Forbidden: bot was blocked", 403)).kind == "blocked"
    assert classify_push_error(FakeTGError("Bad Request: chat not found", 400)).kind == "blocked"
    assert classify_push_error(FakeTGError("Too Many Requests", 429, 17)).kind == "rate_limited"
    assert classify_push_error(FakeTGError("Too Many Requests", 429, 17)).retry_after == 17
    assert classify_push_error(FakeTGError("Bad Request: message is too long", 400)).kind == "permanent"
    assert classify_push_error(FakeTGError("Bad Gateway", 502)).kind == "transient"
    assert classify_push_error(ValueError("telegram 频道未启用或未连接。")).kind == "not_connected"
    assert classify_push_error(TimeoutError("x")).kind == "transient"


def _row(dedup="k1", account="default"):
    return dict(dedup_key=dedup, account_id=account, channel="telegram",
                scope="private", chat_id="42", thread_id="",
                payload={"text": "hi", "attachments": []})


def test_consume_atomic_and_dedup(tmp_path):
    async def run():
        store = StateStore(tmp_path / "t.db")
        await store.initialize()
        newly, inserted = await store.consume_push_event(
            event_key="main:seq:1", cursor_key="muse:main_last_seq",
            cursor_seq=1, rows=[_row()])
        assert newly and inserted == 1
        # replay: no new row, cursor does not go backwards
        newly, inserted = await store.consume_push_event(
            event_key="main:seq:1", cursor_key="muse:main_last_seq",
            cursor_seq=1, rows=[_row()])
        assert not newly and inserted == 0
        assert await store.get_kv("muse:main_last_seq") == "1"
        health = await store.outbox_health(account_id="default")
        assert health["pending"] == 1 and health["due"] == 1
        await store.close()
    asyncio.run(run())


def test_claim_lease_and_blocked_requeue(tmp_path):
    async def run():
        store = StateStore(tmp_path / "t.db")
        await store.initialize()
        await store.consume_push_event(event_key="e1", rows=[_row()])
        due = await store.outbox_due(account_id="default")
        row_id = due[0]["id"]
        assert await store.outbox_claim(row_id, lease_token="a")
        assert not await store.outbox_claim(row_id, lease_token="b")
        # stale lease token cannot mark sent
        assert not await store.outbox_mark_sent(row_id, lease_token="b")
        await store.outbox_mark_retry(
            row_id, attempts=1, delay=0, error="403", state="blocked",
            error_class="http_403", lease_token="a")
        assert await store.outbox_due(account_id="default") == []
        health = await store.outbox_health(account_id="default")
        assert health["blocked"] == 1
        assert health["blocked_by_class"] == {"http_403": 1}
        assert await store.outbox_requeue(account_id="default") == 1
        assert (await store.outbox_health(account_id="default"))["pending"] == 1
        # discard on disable
        assert await store.outbox_discard_pending(account_id="default") == 1
        assert (await store.outbox_health(account_id="default"))["dead"] == 1
        await store.close()
    asyncio.run(run())


def test_attachment_persistence(tmp_path):
    from muse_connect.channels.base import ChannelRegistry
    from muse_connect.config import Settings
    from muse_connect.core.router import MessageRouter
    from muse_connect.models import Attachment, AttachmentKind

    async def run():
        src = tmp_path / "clip.mp4"
        src.write_bytes(b"fake-video-bytes" * 100)
        settings = Settings(muse_connect_data_dir=tmp_path / "data")
        settings.ensure_dirs()
        store = StateStore(settings.db_path)
        await store.initialize()
        router = MessageRouter(settings, muse=None, store=store,
                               channels=ChannelRegistry())
        router.account_id = "default"
        att = Attachment(kind=AttachmentKind.VIDEO, filename="clip.mp4",
                         mime_type="video/mp4", local_path=str(src))
        payload = await router._persist_attachments([att])
        assert payload[0]["sha256"]
        assert payload[0]["persisted_rel"].startswith("push_outbox_media/")
        # source deleted (media retention): persisted copy still loads
        src.unlink()
        usable, lost = router._load_payload_attachments(
            {"attachments": payload})
        assert lost == 0 and len(usable) == 1
        assert Path(usable[0].local_path).is_file()
        await store.close()
    asyncio.run(run())

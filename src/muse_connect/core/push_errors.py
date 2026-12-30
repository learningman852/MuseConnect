"""Classify push delivery failures: blocked / permanent / rate / transient."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PushErrorClass:
    kind: str  # blocked | permanent | rate_limited | transient | not_connected
    retry_after: float = 0.0
    label: str = ""


_BLOCKED_PHRASES = (
    "chat not found",
    "bot was blocked",
    "bot was kicked",
    "user is deactivated",
    "group chat was deactivated",
    "chat_id is empty",
    "message thread not found",
    "thread not found",
    "topic was closed",
    "topic_closed",
    "not enough rights",
    "have no rights",
    "bot is not a member",
    "peer_id_invalid",
    "user_id_invalid",
)
_PERMANENT_PHRASES = (
    "message is too long",
    "message text is empty",
    "file is too big",
    "file too large",
    "wrong file identifier",
    "wrong type of the web page content",
    "failed to get http url content",
    "invalid file id",
    "media_empty",
    "photo_invalid_dimensions",
    "video file is too big",
)


def classify_push_error(exc: BaseException) -> PushErrorClass:
    """Map a delivery exception to a retry policy.

    Works for _TelegramAPIError (status_code/retry_after attributes),
    _PartialDeliveryError (carries the first cause's status/retry_after),
    and plain network/adapter errors.
    """
    status = getattr(exc, "status_code", None)
    retry_after = float(getattr(exc, "retry_after", 0) or 0)
    detail = str(exc).lower()
    if status == 429 or "too many requests" in detail:
        return PushErrorClass("rate_limited", retry_after or 5.0, "rate_limited")
    if status in (401, 403):
        return PushErrorClass("blocked", 0.0, f"http_{status}")
    if any(p in detail for p in _BLOCKED_PHRASES):
        return PushErrorClass("blocked", 0.0, "target_blocked")
    if status == 400 and any(p in detail for p in _PERMANENT_PHRASES):
        return PushErrorClass("permanent", 0.0, "bad_request")
    if status is not None and 400 <= status < 500:
        # Other 4xx will not fix themselves by retrying the same payload.
        return PushErrorClass("permanent", 0.0, f"http_{status}")
    if "未启用或未连接" in str(exc) or "not connected" in detail:
        return PushErrorClass("not_connected", 0.0, "channel_not_connected")
    if isinstance(exc, (ValueError,)) and "no file or url" in detail:
        return PushErrorClass("permanent", 0.0, "attachment_missing")
    return PushErrorClass("transient", retry_after, type(exc).__name__)

from datetime import datetime
from typing import Any

from muse_connect.models import utc_now


def remaining(row: dict[str, Any]) -> float | None:
    quota = row.get("quota")
    if not quota or row.get("quota_error"):
        return None
    try:
        now = utc_now()
        age = (now - datetime.fromisoformat(quota["checked_at"])).total_seconds()
        if not 0 <= age < 300:
            return None
        if quota.get("resets_at") and datetime.fromisoformat(quota["resets_at"]) <= now:
            return None
        value = float(quota["remaining_percent"])
        return value if 0 <= value <= 100 else None
    except (ValueError, TypeError, KeyError):
        return None


def warning(row: dict[str, Any], status: dict[str, Any]) -> str:
    if status.get("node") and (not status["usable"] or not status["singbox_running"] or status["health_ok"] is False):
        return "代理异常"
    if row.get("quota_error"):
        return "额度读取失败"
    if remaining(row) == 0:
        return "周额度已用完"
    return ""

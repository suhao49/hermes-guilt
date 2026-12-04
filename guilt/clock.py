"""Sleep window and waking-time accounting.

Ported from Hermes_Soul_patch ``schedule.py`` and ``Contact.waking_seconds``. Time inside the
agent's own sleep window does not count as the owner's absence.
"""
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

MAX_LOOKBACK_SECONDS = 14 * 86400


def resolve_zone(name: str | None) -> tzinfo:
    """Return the configured IANA zone, or the host's local zone when none is set."""
    if name:
        return ZoneInfo(name)
    local = datetime.now().astimezone().tzinfo
    return local or timezone.utc


def sleep_until(schedule: dict | None, now: float, zone: tzinfo) -> float | None:
    """End timestamp of the sleep window containing ``now``; ``None`` when awake or disabled.

    Start is inclusive, end exclusive; windows may wrap midnight.
    """
    rule = schedule or {}
    if not rule.get("enabled", False):
        return None
    start = datetime.strptime(rule["start"], "%H:%M").time()
    end = datetime.strptime(rule["end"], "%H:%M").time()
    if start == end:
        raise ValueError("sleep_schedule start and end must differ")
    local = datetime.fromtimestamp(now, zone)
    current = local.time().replace(tzinfo=None)
    inside = start <= current < end if start < end else (current >= start or current < end)
    if not inside:
        return None
    end_date = local.date() + timedelta(days=int(start > end and current >= start))
    return datetime.combine(end_date, end, zone).timestamp()


def is_asleep(schedule: dict | None, now: float, zone: tzinfo) -> bool:
    return sleep_until(schedule, now, zone) is not None


def waking_seconds(schedule: dict | None, since: float, now: float, zone: tzinfo) -> float:
    """Seconds between ``since`` and ``now`` that fall outside the sleep window (5-minute grid)."""
    since = max(since, now - MAX_LOOKBACK_SECONDS)
    total, t = 0.0, since
    while t < now:
        until = sleep_until(schedule, t, zone)
        if until:
            t = until
            continue
        step = min(now, t + 300.0)
        total += step - t
        t = step
    return total

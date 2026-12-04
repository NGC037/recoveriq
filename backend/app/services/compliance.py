from datetime import datetime, time, timezone
from typing import Mapping


def is_within_contact_window(policy_config: Mapping[str, object] | None, at: datetime | time | int | None = None) -> bool:
    """Return whether a contact time is outside configured quiet hours."""
    policy = policy_config or {}
    start = int(policy.get("quiet_hours_start", 19))
    end = int(policy.get("quiet_hours_end", 8))

    if at is None:
        at = datetime.now(timezone.utc)
    if isinstance(at, datetime):
        hour = at.hour
    elif isinstance(at, time):
        hour = at.hour
    else:
        hour = int(at) % 24

    if start == end:
        return True
    if start < end:
        return not (start <= hour < end)
    return not (hour >= start or hour < end)


def check_nudge_eligibility(
    policy_config: Mapping[str, object] | None,
    nudges_today: int = 0,
    consent_granted: bool = True,
) -> bool:
    """Return whether another policy-compliant nudge may be sent."""
    policy = policy_config or {}
    daily_cap = int(policy.get("daily_nudge_cap", 2))
    return bool(consent_granted) and nudges_today < daily_cap

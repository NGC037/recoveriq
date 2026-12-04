from datetime import datetime, time, timezone
from typing import Mapping


def is_within_contact_window(policy_config: Mapping[str, object] | None, at: datetime | time | int | None = None) -> bool:
    """Return whether a contact time is outside configured quiet hours."""
    if isinstance(policy_config, int) and at is None:
        at = policy_config
        policy_config = None

    policy = policy_config or {}
    if not isinstance(policy, Mapping):
        policy = {}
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
    channel: str | None = None,
    hour_24: int | None = None,
    sent_today_count: int = 0,
    daily_cap: int | None = None,
    nudges_today: int | None = None,
    consent_granted: bool = True,
):
    """Return (allowed, reason) for a policy-compliant borrower nudge."""
    policy = policy_config or {}
    if isinstance(policy_config, Mapping) and channel:
        consent = policy_config.get(channel)
        if consent is False:
            return False, f"BLOCKED_OPT_OUT:{channel}"
        if consent is not True:
            consent_granted = False

    if nudges_today is not None:
        sent_today_count = nudges_today

    start = int(policy.get("quiet_hours_start", 19))
    end = int(policy.get("quiet_hours_end", 8))
    if hour_24 is not None:
        hour_24 = int(hour_24) % 24
        in_quiet_hours = (
            start <= hour_24 < end if start < end
            else hour_24 >= start or hour_24 < end
        )
        if in_quiet_hours:
            return False, "BLOCKED_QUIET_HOURS"

    effective_cap = daily_cap if daily_cap is not None else int(policy.get("daily_nudge_cap", 2))
    if sent_today_count >= effective_cap:
        return False, "BLOCKED_FREQUENCY_CAP"

    if not consent_granted:
        return False, f"BLOCKED_OPT_OUT:{channel or 'channel'}"

    return True, "PERMITTED"

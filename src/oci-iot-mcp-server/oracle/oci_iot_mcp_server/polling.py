import re
from datetime import datetime

RAW_COMMAND_TERMINAL_SUCCESS = {"COMPLETED"}
RAW_COMMAND_TERMINAL_FAILURE = {
    "REFUSED",
    "EXPIRED",
    "NOT_RESPONDED",
    "REJECTED",
    "BAD_RESPONSE",
}


_OBSERVATION_TIME = re.compile(
    r"(\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:[0-5]\d)",
    re.ASCII,
)


def observation_time_key(value: object) -> tuple[datetime, str] | None:
    """Order observations by whole instant and then by the full fractional part."""
    if not isinstance(value, str) or not (match := _OBSERVATION_TIME.fullmatch(value)):
        return None
    seconds, fraction, offset = match.groups()
    try:
        instant = datetime.fromisoformat(seconds + offset.upper())
    except ValueError:
        return None
    return instant, (fraction or "").rstrip("0")


def command_outcome(status: str) -> str:
    if status in RAW_COMMAND_TERMINAL_SUCCESS:
        return "completed"
    if status in RAW_COMMAND_TERMINAL_FAILURE:
        return "failed"
    return "unconfirmed"


def wait_for_snapshot_update(
    *,
    fetch_rows,
    since: str,
    timeout_seconds: int,
    sleep,
    monotonic,
) -> dict:
    observed_after = observation_time_key(since)
    if observed_after is None:
        raise ValueError("since must be an RFC 3339 timestamp")
    deadline = monotonic() + timeout_seconds
    while monotonic() < deadline:
        rows = fetch_rows(deadline)
        if monotonic() >= deadline:
            break
        for row in rows:
            observed_time = observation_time_key(row.get("time_observed"))
            if observed_time is not None and observed_time > observed_after:
                return row
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        sleep(min(2, remaining))

    return {"timed_out": True}

"""Failed writes (D82): when to try again and how much to say about it. Pure Python, no Home Assistant.

A write that fails is owed, not applied. The room is evaluated again after a short delay (growing with each failure
that follows another, up to the periodic poll), and the log says so once, then now and again, then once more when it
recovers. Nothing here knows what the write was: the room names it with a key.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

LOG_FIRST = "first"  # the first failure of a write: say so
LOG_AGAIN = "again"  # still failing and the quiet period is over: say so, with the count
LOG_QUIET = "quiet"  # still failing, said recently: stay silent


def retry_delay(attempt: int, base_s: float, cap_s: float) -> float:
    """Seconds before the next try: `base_s` for the first, then doubled for each failure in a row, never above `cap_s`.

    `attempt` counts the retries already scheduled without an evaluation that wrote everything it owed (0 = the first).
    The cap is never below the base, so a poll interval shorter than the base does not shorten the first delay.
    """
    cap = max(cap_s, base_s)
    return min(cap, base_s * (2 ** max(0, attempt)))


@dataclass
class Failure:
    """One write that is failing."""

    first_at: datetime
    last_logged_at: datetime
    count: int = 1
    quiet: int = 0  # failures since the last line was logged


class WriteFailures:
    """What is failing right now, by key, and whether this failure is worth a log line."""

    def __init__(self) -> None:
        self._by_key: dict[str, Failure] = {}

    def failed(self, key: str, now: datetime, log_every: timedelta) -> tuple[str, Failure]:
        """Note a failure. Returns what to do about the log (`LOG_*`) and the record, whose `count` includes this one."""
        failure = self._by_key.get(key)
        if failure is None:
            failure = self._by_key[key] = Failure(first_at=now, last_logged_at=now)
            return LOG_FIRST, failure
        failure.count += 1
        if now - failure.last_logged_at >= log_every:
            failure.last_logged_at = now
            failure.quiet = 0
            return LOG_AGAIN, failure
        failure.quiet += 1
        return LOG_QUIET, failure

    def succeeded(self, key: str) -> Failure | None:
        """The write went through. Returns what had been failing (so recovery can be logged once), or None if nothing was."""
        return self._by_key.pop(key, None)

    def clear(self, key: str) -> None:
        self._by_key.pop(key, None)

    def owed(self) -> list[str]:
        return sorted(self._by_key)

    def to_dict(self) -> dict[str, dict]:
        return {k: {"since": f.first_at.isoformat(), "failures": f.count} for k, f in sorted(self._by_key.items())}

    def __bool__(self) -> bool:
        return bool(self._by_key)

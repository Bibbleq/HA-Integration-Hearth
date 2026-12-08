"""D82: the retry delay and the failure log policy, with no Home Assistant."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from custom_components.hearth.core.retry import LOG_AGAIN, LOG_FIRST, LOG_QUIET, WriteFailures, retry_delay

T0 = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)
EVERY = timedelta(minutes=15)


def test_the_delay_starts_at_the_base_and_doubles() -> None:
    assert [retry_delay(n, 30, 300) for n in range(5)] == [30, 60, 120, 240, 300]


def test_the_delay_never_exceeds_the_cap_however_long_it_fails() -> None:
    assert retry_delay(50, 30, 300) == 300
    assert retry_delay(1000, 30, 300) == 300


def test_a_cap_below_the_base_does_not_shorten_the_first_delay() -> None:
    assert retry_delay(0, 30, 10) == 30 and retry_delay(3, 30, 10) == 30


def test_a_negative_attempt_is_the_first() -> None:
    assert retry_delay(-1, 30, 300) == 30


def test_the_first_failure_is_logged_then_quiet_until_the_period_is_up() -> None:
    failures = WriteFailures()
    verdict, record = failures.failed("preset", T0, EVERY)
    assert verdict == LOG_FIRST and record.count == 1
    for minutes in (1, 2, 5, 14):
        verdict, record = failures.failed("preset", T0 + timedelta(minutes=minutes), EVERY)
        assert verdict == LOG_QUIET
    assert record.count == 5 and record.quiet == 4
    verdict, record = failures.failed("preset", T0 + timedelta(minutes=15), EVERY)
    assert verdict == LOG_AGAIN and record.count == 6 and record.quiet == 0
    verdict, _ = failures.failed("preset", T0 + timedelta(minutes=20), EVERY)
    assert verdict == LOG_QUIET  # the period runs from the last line logged, not from the first failure
    verdict, _ = failures.failed("preset", T0 + timedelta(minutes=30), EVERY)
    assert verdict == LOG_AGAIN


def test_keys_are_independent() -> None:
    failures = WriteFailures()
    assert failures.failed("preset", T0, EVERY)[0] == LOG_FIRST
    assert failures.failed("target", T0, EVERY)[0] == LOG_FIRST
    assert failures.failed("preset", T0, EVERY)[0] == LOG_QUIET
    assert failures.owed() == ["preset", "target"]


def test_success_returns_what_was_failing_once_and_resets_the_log() -> None:
    failures = WriteFailures()
    failures.failed("preset", T0, EVERY)
    failures.failed("preset", T0 + timedelta(minutes=1), EVERY)
    done = failures.succeeded("preset")
    assert done is not None and done.count == 2
    assert failures.succeeded("preset") is None  # nothing to say the second time
    assert not failures and failures.owed() == []
    assert failures.failed("preset", T0 + timedelta(minutes=2), EVERY)[0] == LOG_FIRST  # a new run of failures is said afresh


def test_a_success_for_something_that_never_failed_is_nothing() -> None:
    assert WriteFailures().succeeded("preset") is None


def test_to_dict_is_for_diagnostics() -> None:
    failures = WriteFailures()
    failures.failed("preset", T0, EVERY)
    failures.failed("preset", T0, EVERY)
    assert failures.to_dict() == {"preset": {"since": T0.isoformat(), "failures": 2}}

"""Wave 18 regression tests for CircuitBreaker open-state cooldown stability."""

from __future__ import annotations

import pytest

from lokarpg.translators.base import CircuitBreaker, CircuitBreakerOpenError


def test_late_failure_while_open_does_not_extend_cooldown() -> None:
    now = [100.0]
    rng_calls = 0

    def fake_rng() -> float:
        nonlocal rng_calls
        rng_calls += 1
        return 0.5

    cb = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=30.0,
        jitter_ratio=0.2,
        clock=lambda: now[0],
        rng=fake_rng,
    )
    cb.record_failure()
    cb.record_failure()
    assert cb.state == "open"
    opened_until = cb._opened_until
    assert opened_until == pytest.approx(133.0)
    assert rng_calls == 1

    now[0] = 120.0
    cb.record_failure()
    assert cb.state == "open"
    assert cb._opened_until == pytest.approx(opened_until)
    assert cb.remaining_cooldown_seconds() == pytest.approx(13.0)
    assert rng_calls == 1


def test_half_open_probe_failure_reopens_for_fresh_cooldown() -> None:
    now = [0.0]
    cb = CircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=10.0,
        jitter_ratio=0.0,
        clock=lambda: now[0],
    )
    cb.record_failure()
    assert cb.state == "open"
    assert cb._opened_until == pytest.approx(10.0)

    now[0] = 12.0
    assert cb.try_enter() is True
    assert cb.state == "half_open"

    cb.record_failure()
    assert cb.state == "open"
    assert cb._opened_until == pytest.approx(22.0)
    assert cb.remaining_cooldown_seconds() == pytest.approx(10.0)
    assert cb.is_half_open_probe_in_flight() is False


def test_try_enter_rejects_concurrent_call_during_half_open_probe() -> None:
    now = [0.0]
    cb = CircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=10.0,
        jitter_ratio=0.0,
        clock=lambda: now[0],
    )
    cb.record_failure()
    now[0] = 10.0
    assert cb.try_enter() is True
    assert cb.is_half_open_probe_in_flight() is True
    with pytest.raises(CircuitBreakerOpenError):
        cb.try_enter()


def test_closed_to_open_transition_at_failure_threshold() -> None:
    now = [50.0]
    cb = CircuitBreaker(
        failure_threshold=3,
        cooldown_seconds=20.0,
        jitter_ratio=0.0,
        clock=lambda: now[0],
    )
    assert cb.state == "closed"
    cb.record_failure()
    assert cb.state == "closed"
    cb.record_failure()
    assert cb.state == "closed"
    cb.record_failure()
    assert cb.state == "open"
    assert cb._opened_until == pytest.approx(70.0)
    assert cb.remaining_cooldown_seconds() == pytest.approx(20.0)

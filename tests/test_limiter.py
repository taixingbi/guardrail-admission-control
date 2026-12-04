import asyncio
import math

import pytest

from gasc.limiter import StrongLimiter


def test_tenant_b_reserved_share_not_eaten_by_a():
    limiter = StrongLimiter(inflight_limit=5, queue_max=0, reserved_share={"A": 0.0, "B": 0.4})

    async def run() -> None:
        # B reserved = max(1, round(0.4*5)) = 2. Shared = 3.
        for _ in range(3):
            got = await limiter.acquire("A")
            assert got.ok
        # A cannot take B's reserved 2 slots
        denied = await limiter.acquire("A")
        assert not denied.ok
        b1 = await limiter.acquire("B")
        b2 = await limiter.acquire("B")
        assert b1.ok and b2.ok
        b3 = await limiter.acquire("B")
        assert not b3.ok
        await limiter.release("A")
        await limiter.release("A")
        await limiter.release("A")
        await limiter.release("B")
        await limiter.release("B")

    asyncio.run(run())


def test_token_bucket_rejects_when_bg_exhausted():
    limiter = StrongLimiter(inflight_limit=8, queue_max=0, bg_rps=100.0, burst=1, overflow_mode="reject")

    async def run() -> None:
        first = await limiter.acquire("A")
        assert first.ok
        second = await limiter.acquire("A")
        assert not second.ok
        assert second.reason == "strong_full"
        await limiter.release("A")

    asyncio.run(run())


def test_sensitive_reserved_tokens_not_stolen_while_busy():
    limiter = StrongLimiter(
        inflight_limit=8,
        queue_max=0,
        reserved_share={"A": 0.0, "B": 0.5},
        bg_rps=100.0,
        burst=1,
        overflow_mode="reject",
    )

    async def run() -> None:
        a = await limiter.acquire("A")
        b = await limiter.acquire("B")
        assert a.ok and b.ok
        a2 = await limiter.acquire("A")
        assert not a2.ok
        b2 = await limiter.acquire("B")
        assert not b2.ok
        await limiter.release("A")
        await limiter.release("B")

    asyncio.run(run())


def test_idle_reserved_tokens_are_stealable():
    limiter = StrongLimiter(
        inflight_limit=8,
        queue_max=0,
        reserved_share={"A": 0.0, "B": 0.5},
        bg_rps=100.0,
        burst=1,
        overflow_mode="reject",
    )

    async def run() -> None:
        a = await limiter.acquire("A")
        assert a.ok
        stolen = await limiter.acquire("A")
        assert stolen.ok
        await limiter.release("A")
        await limiter.release("A")

    asyncio.run(run())


def test_present_tenant_reserved_not_stolen_after_idle_release():
    limiter = StrongLimiter(
        inflight_limit=8,
        queue_max=0,
        reserved_share={"A": 0.0, "B": 0.5},
        bg_rps=100.0,
        burst=1,
        overflow_mode="reject",
    )

    async def run() -> None:
        assert limiter.strong_available("B")
        a = await limiter.acquire("A")
        assert a.ok
        stolen = await limiter.acquire("A")
        assert not stolen.ok
        await limiter.release("A")

    asyncio.run(run())


# ------------------------------------------------------------ wait estimate


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _drained(wait_model: str, clock: FakeClock, **kw) -> StrongLimiter:
    """Bg=0.4, B reserves 0.4 (shared pool refills at 0.24/s). B is present; A has used the shared token."""
    limiter = StrongLimiter(
        inflight_limit=kw.pop("inflight_limit", 4),
        queue_max=16,
        reserved_share={"A": 0.0, "B": 0.4},
        bg_rps=0.4,
        burst=1,
        overflow_mode=kw.pop("overflow_mode", "reject"),
        wait_model=wait_model,  # type: ignore[arg-type]
        clock=clock,
    )
    limiter.strong_available("B")

    async def take() -> None:
        assert (await limiter.acquire("A")).ok
        await limiter.release("A")

    asyncio.run(take())
    return limiter


def test_binary_wait_is_a_full_interval_regardless_of_refill():
    clock = FakeClock()
    limiter = _drained("binary", clock)
    clock.t += 4.0  # shared pool is at 0.96 tokens
    assert limiter.estimated_wait_ms("A") == pytest.approx(2500.0)


def test_refill_wait_counts_partial_tokens():
    clock = FakeClock()
    limiter = _drained("refill", clock)
    assert limiter.estimated_wait_ms("A") == pytest.approx(1 / 0.24 * 1000)
    clock.t += 2.0  # 0.48 tokens
    assert limiter.estimated_wait_ms("A") == pytest.approx(0.52 / 0.24 * 1000)
    clock.t += 2.0  # 0.96 tokens
    assert limiter.estimated_wait_ms("A") == pytest.approx(0.04 / 0.24 * 1000)
    clock.t += 1.0  # full
    assert limiter.estimated_wait_ms("A") == 0.0


def test_refill_wait_takes_earliest_bucket_for_reserved_tenant():
    clock = FakeClock()
    limiter = _drained("refill", clock)

    async def take_b() -> None:
        assert (await limiter.acquire("B")).ok  # B spends its reserved token
        await limiter.release("B")

    asyncio.run(take_b())
    clock.t += 2.0  # shared 0.48 (rate 0.24), B's own 0.32 (rate 0.16)
    shared = 0.52 / 0.24
    own = 0.68 / 0.16
    assert limiter.estimated_wait_ms("B") == pytest.approx(min(shared, own) * 1000)


def test_refill_wait_counts_requests_queued_ahead():
    clock = FakeClock()
    limiter = _drained("refill", clock, overflow_mode="queue")

    async def scenario() -> float:
        waiter = asyncio.create_task(limiter.acquire("A"))
        await asyncio.sleep(0.01)  # frozen clock: the waiter stays queued
        assert limiter.waiting == 1
        est = limiter.estimated_wait_ms("A")
        waiter.cancel()
        return est

    assert asyncio.run(scenario()) == pytest.approx(2 / 0.24 * 1000)


def test_refill_wait_includes_busy_slots():
    limiter = StrongLimiter(inflight_limit=1, queue_max=0, wait_model="refill")

    async def scenario() -> tuple[float, float]:
        free = limiter.estimated_wait_ms("A", service_ms=215)
        assert (await limiter.acquire("A")).ok
        busy = limiter.estimated_wait_ms("A", service_ms=215)
        await limiter.release("A")
        return free, busy

    assert asyncio.run(scenario()) == (0.0, 215.0)


def test_refill_wait_is_infinite_without_any_bucket():
    limiter = StrongLimiter(
        inflight_limit=4, queue_max=0, reserved_share={"B": 1.0}, bg_rps=0.4, wait_model="refill"
    )
    limiter.strong_available("B")
    assert limiter.estimated_wait_ms("A") == math.inf


def test_unknown_wait_model_rejected():
    with pytest.raises(ValueError):
        StrongLimiter(inflight_limit=1, queue_max=0, wait_model="exact")  # type: ignore[arg-type]

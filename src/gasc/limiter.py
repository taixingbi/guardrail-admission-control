from __future__ import annotations

import asyncio
import time
import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

WaitModel = Literal["binary", "refill"]


@dataclass
class AcquireResult:
    ok: bool
    reason: str
    waited_s: float = 0.0


class StrongLimiter:
    """ApplyGuardrail inflight + gateway safety-budget token bucket (Bg), with tenant floors."""

    def __init__(
        self,
        inflight_limit: int,
        queue_max: int,
        *,
        reserved_share: dict[str, float] | None = None,
        overflow_mode: str = "reject",
        bg_rps: float | None = None,
        burst: int = 1,
        wait_model: WaitModel = "binary",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """wait_model: how estimated_wait_ms predicts the wait for a strong check.

        "binary" (default, the PSBD 2026 paper path): 0 if a token is available now,
        else one full refill interval of the tenant's bucket. Ignores partial
        tokens, other buckets, the queue and busy slots. Kept so the paper's runs
        stay reproducible.
        "refill": time until the earliest bucket the tenant may draw from holds a
        token for it after the requests already queued, or until a slot frees up,
        whichever is later. See _refill_wait_ms.
        """
        if wait_model not in {"binary", "refill"}:
            raise ValueError(f"unknown wait_model: {wait_model}")
        self._wait_model = wait_model
        self._clock = clock
        self._limit = max(int(inflight_limit), 1)
        self._queue_max = max(int(queue_max), 0)
        mode = str(overflow_mode or "reject").strip().lower()
        if mode not in {"queue", "reject"}:
            raise ValueError(f"unknown overflow_mode: {overflow_mode}")
        self._overflow_mode = mode
        self._reserved_share = dict(reserved_share or {})
        self._bg_rps = float(bg_rps) if bg_rps and bg_rps > 0 else None
        self._burst = max(int(burst), 1)
        self._shared_tokens = float(self._burst)
        self._reserved_tokens: dict[str, float] = {
            tid: float(self._burst) if float(frac or 0) > 0 else 0.0
            for tid, frac in dict(reserved_share or {}).items()
        }
        self._last_refill = clock()
        self._inflight = 0
        self._waiting = 0
        self._tenant_waiting: dict[str, int] = defaultdict(int)
        self._tenant_inflight: dict[str, int] = defaultdict(int)
        self._present: set[str] = set()
        self._cond = asyncio.Condition()

    @property
    def inflight(self) -> int:
        return self._inflight

    @property
    def waiting(self) -> int:
        return self._waiting

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def wait_model(self) -> WaitModel:
        return self._wait_model  # type: ignore[return-value]

    def estimated_wait_ms(self, tenant: str | None = None, *, service_ms: float = 0.0) -> float:
        """Predicted wait before a strong check can start. service_ms is used by "refill" only."""
        if self._wait_model == "refill" and tenant:
            return self._refill_wait_ms(tenant, service_ms)
        if not self._bg_rps:
            return 0.0
        if tenant:
            self._refill()
            if self._rate_ok(tenant):
                return 0.0
            share = max(0.0, float(self._reserved_share.get(tenant, 0.0) or 0.0))
            rate = self._bg_rps * share if share > 0 else self._bg_rps
            if rate <= 0:
                return (self._waiting / self._bg_rps) * 1000.0
            tokens = self._reserved_tokens.get(tenant, 0.0)
            return max(0.0, (1.0 - tokens) / rate) * 1000.0
        return (self._waiting / self._bg_rps) * 1000.0

    def _refill_wait_ms(self, tenant: str, service_ms: float) -> float:
        """Max of (token wait, slot wait); inf if the tenant can never get a token.

        Token wait: for each bucket the tenant may draw from (its own reservation,
        the shared pool, and reservations of tenants that never showed up), the time
        for that bucket to accrue 1 token for this request plus one for each request
        already queued ahead on it, at that bucket's refill rate. Take the earliest.
        Partial tokens count, so the wait shrinks as the bucket fills.

        Slot wait: if every slot this tenant may use is busy, one in-flight check
        must finish (≤ service_ms), plus service_ms per full round of the queue.
        """
        token_s = 0.0
        if self._bg_rps:
            self._refill()
            options: list[float] = []
            share = max(0.0, float(self._reserved_share.get(tenant, 0.0) or 0.0))
            if share > 0:
                need = 1.0 + self._tenant_waiting[tenant] - self._reserved_tokens.get(tenant, 0.0)
                options.append(max(0.0, need) / (self._bg_rps * share))
            reserved_frac = sum(max(0.0, float(f or 0)) for f in self._reserved_share.values())
            shared_rate = self._bg_rps * max(0.0, 1.0 - reserved_frac)
            if shared_rate > 0:
                # Everyone queued may draw from the shared pool, so all of them are ahead.
                need = 1.0 + self._waiting - self._shared_tokens
                options.append(max(0.0, need) / shared_rate)
            for other, tok in self._reserved_tokens.items():
                f = max(0.0, float(self._reserved_share.get(other, 0.0) or 0.0))
                if other != tenant and f > 0 and self._idle(other):
                    options.append(max(0.0, 1.0 - tok) / (self._bg_rps * f))
            token_s = min(options) if options else math.inf
        slot_ms = 0.0
        if not self._tenant_ok(tenant):
            slot_ms = max(0.0, service_ms) * (1 + self._waiting // self._limit)
        return max(token_s * 1000.0, slot_ms)

    def strong_available(self, tenant: str) -> bool:
        self._present.add(tenant)
        return self._can_admit(tenant)

    def reserved_slots(self, tenant: str) -> int:
        share = float(self._reserved_share.get(tenant, 0.0) or 0.0)
        if share <= 0:
            return 0
        return max(1, round(share * self._limit))

    def _shared_cap(self) -> int:
        reserved = sum(self.reserved_slots(t) for t in self._reserved_share)
        return max(0, self._limit - reserved)

    def _reserved_used(self) -> int:
        used = 0
        for tenant, n in self._tenant_inflight.items():
            used += min(n, self.reserved_slots(tenant))
        return used

    def _refill(self) -> None:
        if self._bg_rps is None:
            return
        now = self._clock()
        dt = now - self._last_refill
        self._last_refill = now
        reserved_frac = sum(max(0.0, float(f or 0)) for f in self._reserved_share.values())
        shared_rate = self._bg_rps * max(0.0, 1.0 - reserved_frac)
        self._shared_tokens = min(self._burst, self._shared_tokens + dt * shared_rate)
        for tid, frac in self._reserved_share.items():
            f = max(0.0, float(frac or 0))
            if f <= 0:
                continue
            self._reserved_tokens[tid] = min(
                self._burst, self._reserved_tokens.get(tid, 0.0) + dt * self._bg_rps * f
            )

    def _idle(self, tenant: str) -> bool:
        # Once a tenant has appeared in this cell, unused reserved tokens stay
        # theirs. Idle steal is only for tenants that never showed up (E1 A-only).
        if tenant in self._present:
            return False
        return self._tenant_waiting[tenant] == 0 and self._tenant_inflight[tenant] == 0

    def _rate_ok(self, tenant: str) -> bool:
        if self._bg_rps is None:
            return True
        self._refill()
        if self._reserved_tokens.get(tenant, 0.0) >= 1.0:
            return True
        if self._shared_tokens >= 1.0:
            return True
        return any(
            other != tenant
            and tok >= 1.0
            and self._idle(other)
            for other, tok in self._reserved_tokens.items()
        )

    def _take_rate(self, tenant: str) -> None:
        if self._bg_rps is None:
            return
        if self._reserved_tokens.get(tenant, 0.0) >= 1.0:
            self._reserved_tokens[tenant] -= 1.0
            return
        if self._shared_tokens >= 1.0:
            self._shared_tokens -= 1.0
            return
        for other, tok in self._reserved_tokens.items():
            if other != tenant and tok >= 1.0 and self._idle(other):
                self._reserved_tokens[other] -= 1.0
                return

    def _tenant_ok(self, tenant: str) -> bool:
        if self._inflight >= self._limit:
            return False
        reserved = self.reserved_slots(tenant)
        held = self._tenant_inflight[tenant]
        if held < reserved:
            return True
        shared_used = max(0, self._inflight - self._reserved_used())
        return shared_used < self._shared_cap()

    def _can_admit(self, tenant: str) -> bool:
        return self._rate_ok(tenant) and self._tenant_ok(tenant)

    def _take(self, tenant: str) -> None:
        self._take_rate(tenant)
        self._inflight += 1
        self._tenant_inflight[tenant] += 1

    async def acquire(self, tenant: str, timeout_s: float | None = None) -> AcquireResult:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        async with self._cond:
            self._present.add(tenant)
            if self._overflow_mode == "reject":
                if not self._can_admit(tenant):
                    return AcquireResult(ok=False, reason="strong_full")
                self._take(tenant)
                return AcquireResult(ok=True, reason="admitted", waited_s=loop.time() - t0)
            if not self._can_admit(tenant) and self._waiting >= self._queue_max:
                return AcquireResult(ok=False, reason="queue_full")
            self._waiting += 1
            self._tenant_waiting[tenant] += 1
            try:
                while True:
                    if self._can_admit(tenant):
                        self._take(tenant)
                        return AcquireResult(ok=True, reason="admitted", waited_s=loop.time() - t0)
                    token_wait = 0.05 if self._bg_rps else None
                    if timeout_s is None and token_wait is None:
                        await self._cond.wait()
                        continue
                    remaining = None if timeout_s is None else timeout_s - (loop.time() - t0)
                    if remaining is not None and remaining <= 0:
                        return AcquireResult(ok=False, reason="queue_timeout", waited_s=loop.time() - t0)
                    waits = [w for w in (remaining, token_wait) if w is not None]
                    slice_s = min(waits) if waits else 0.05
                    try:
                        await asyncio.wait_for(self._cond.wait(), timeout=max(slice_s, 0.001))
                    except TimeoutError:
                        continue
            finally:
                self._waiting -= 1
                self._tenant_waiting[tenant] = max(0, self._tenant_waiting[tenant] - 1)

    async def release(self, tenant: str) -> None:
        async with self._cond:
            self._inflight = max(0, self._inflight - 1)
            self._tenant_inflight[tenant] = max(0, self._tenant_inflight[tenant] - 1)
            self._cond.notify_all()

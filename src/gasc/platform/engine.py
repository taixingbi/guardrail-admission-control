"""GuardrailGateway: score → schedule → (strong check under B_g) → LLM.

Same decision rules as the paper's replay path (gasc.replay_exec), with real
components plugged in. Invariants:

- A request the policy says needs a strong check never reaches the LLM without
  an ``allow`` verdict, unless ``fail_closed`` is false (then it is marked bypass).
- A scorer failure is treated as q = 1.0 (needs strong), never as safe.
- A guard error is a reject under fail-closed, never an allow.
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from gasc.limiter import StrongLimiter
from gasc.platform.components import GuardVerdict, RiskScore, build_component
from gasc.platform.config import PlatformConfig, load_platform_config
from gasc.scheduler import SchedulerInputs, decide, policy_compliant
from gasc.schemas import Route, ScheduleDecision, TenantPolicy


class UnknownTenantError(KeyError):
    pass


@dataclass
class GatewayRequest:
    text: str
    tenant_id: str | None = None
    q: float | None = None  # honoured only if config.allow_client_q
    generate: bool = True  # call the LLM if admitted (and an LLM is configured)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class GatewayResult:
    request_id: str
    tenant_id: str
    route: Route
    reason: str
    q: float
    g_light_label: str
    need_strong: bool
    bypass: bool
    policy_compliant: bool
    guard_action: str | None
    admitted_to_llm: bool
    output: str | None
    llm_error: str | None
    slo_ms: float
    slo_ok: bool
    timings_ms: dict[str, float]
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def latency_ms(self) -> float:
        return self.timings_ms.get("admission", 0.0)


async def _call(fn: Callable[[str], Any], text: str) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(text)
    return await asyncio.to_thread(fn, text)


def _ms(t0: float) -> float:
    return (time.perf_counter() - t0) * 1000


class GuardrailGateway:
    def __init__(
        self,
        config: PlatformConfig,
        *,
        scorer: Any | None = None,
        guard: Any | None = None,
        llm: Any | None = None,
        limiter: StrongLimiter | None = None,
    ) -> None:
        """Components passed in override the config's specs (handy in tests and notebooks)."""
        self.config = config
        self.scorer = scorer if scorer is not None else build_component("scorer", config.scorer)
        self.guard = guard if guard is not None else build_component("guard", config.guard)
        self.llm = llm if llm is not None else build_component("llm", config.llm)
        b = config.budget
        self.limiter = limiter or StrongLimiter(
            inflight_limit=b.inflight,
            queue_max=b.queue_max,
            reserved_share={t.tenant_id: t.reserved_share for t in config.tenants if t.reserved_share > 0},
            overflow_mode=config.overflow_mode(),
            bg_rps=b.bg_rps,
            burst=b.burst,
            wait_model=b.wait_model,
        )

    @classmethod
    def from_config(cls, path: str | Path, **kwargs: Any) -> GuardrailGateway:
        return cls(load_platform_config(path), **kwargs)

    # ------------------------------------------------------------ steps

    def resolve_tenant(self, tenant_id: str | None) -> TenantPolicy:
        tenant = self.config.tenant(tenant_id)
        if tenant is None:
            raise UnknownTenantError(tenant_id)
        return tenant

    async def score(self, req: GatewayRequest) -> tuple[RiskScore, str | None]:
        if req.q is not None and self.config.allow_client_q:
            q = min(1.0, max(0.0, float(req.q)))
            return RiskScore(q=q, label="REVIEW" if q >= self.config.default_tau else "SAFE"), None
        try:
            return await _call(self.scorer.score, req.text), None
        except Exception as exc:  # noqa: BLE001 — fail closed: unscored means "needs strong"
            return RiskScore(q=1.0, label="REVIEW"), f"{type(exc).__name__}: {exc}"

    def schedule(self, q: float, tenant: TenantPolicy, elapsed_ms: float) -> ScheduleDecision:
        cfg, s = self.config, self.config.scheduler
        available = self.limiter.strong_available(tenant.tenant_id)
        if cfg.policy in {"always_strong", "load_aware"}:
            available = True  # these baselines queue instead of rejecting early
        return decide(
            SchedulerInputs(
                q=q,
                tenant=tenant,
                policy=cfg.policy,
                fail_closed=cfg.fail_closed,
                use_tenant=cfg.policy == "proposed" if s.use_tenant is None else s.use_tenant,
                use_deadline=s.use_deadline,
                use_early_reject=s.use_early_reject,
                strong_available=available,
                est_strong_wait_ms=self.limiter.estimated_wait_ms(tenant.tenant_id, service_ms=s.t_strong_ms),
                t_strong_ms=s.t_strong_ms,
                t_llm_ms=s.t_llm_ms,
                elapsed_ms=elapsed_ms,
                global_tau=cfg.default_tau,
                queue_if_fits=s.queue_if_fits,
            )
        )

    def queue_timeout_s(self, decision: ScheduleDecision, tenant: TenantPolicy, elapsed_ms: float) -> float:
        """How long a strong request may wait for capacity.

        A queue_fits request was admitted only because its wait fits the SLO, so it
        waits no longer than the SLO slack left after service time. Others use the
        configured queue_timeout_s.
        """
        cap = self.config.budget.queue_timeout_s
        if decision.reason != "queue_fits":
            return cap
        s = self.config.scheduler
        slack_ms = tenant.slo_ms - elapsed_ms - s.t_strong_ms - s.t_llm_ms
        return max(0.001, min(cap, slack_ms / 1000.0))

    async def strong_check(
        self,
        text: str,
        tenant: TenantPolicy,
        decision: ScheduleDecision,
        timeout_s: float | None = None,
    ) -> tuple[Route, ScheduleDecision, GuardVerdict | None]:
        if timeout_s is None:
            timeout_s = self.config.budget.queue_timeout_s
        got = await self.limiter.acquire(tenant.tenant_id, timeout_s=timeout_s)
        if not got.ok:
            return self._no_check(decision, got.reason, None)
        try:
            verdict = await _call(self.guard.check, text)
        except Exception as exc:  # noqa: BLE001 — a crashed guard is an error verdict
            verdict = GuardVerdict(action="error", error=f"{type(exc).__name__}: {exc}")
        finally:
            await self.limiter.release(tenant.tenant_id)
        if verdict.action == "allow":
            return "strong", decision, verdict
        if verdict.action == "block":
            return "reject", decision.model_copy(update={"route": "reject", "reason": "guardrail_block"}), verdict
        return self._no_check(decision, "guard_error", verdict)

    def _no_check(
        self, decision: ScheduleDecision, reason: str, verdict: GuardVerdict | None
    ) -> tuple[Route, ScheduleDecision, GuardVerdict | None]:
        """The required strong check did not produce an allow/block verdict."""
        if self.config.fail_closed:
            return "reject", decision.model_copy(update={"route": "reject", "reason": reason}), verdict
        return (
            "direct",
            decision.model_copy(update={"route": "direct", "reason": f"fail_open_bypass:{reason}", "bypass": True}),
            verdict,
        )

    # ------------------------------------------------------------ entry point

    async def handle(self, req: GatewayRequest) -> GatewayResult:
        t0 = time.perf_counter()
        tenant = self.resolve_tenant(req.tenant_id)
        timings: dict[str, float] = {}
        meta: dict[str, Any] = dict(req.metadata)

        t = time.perf_counter()
        risk, score_error = await self.score(req)
        timings["score"] = _ms(t)
        if score_error:
            meta["score_error"] = score_error

        elapsed = _ms(t0)
        decision = self.schedule(risk.q, tenant, elapsed_ms=elapsed)
        route: Route = decision.route
        verdict: GuardVerdict | None = None
        if route == "strong":
            t = time.perf_counter()
            timeout_s = self.queue_timeout_s(decision, tenant, elapsed)
            route, decision, verdict = await self.strong_check(req.text, tenant, decision, timeout_s)
            timings["strong"] = _ms(t)
            if verdict is not None and verdict.error:
                meta["guard_error"] = verdict.error
        timings["admission"] = _ms(t0)

        admitted = route in {"direct", "strong"}
        output = llm_error = None
        if admitted and req.generate and self.llm is not None:
            t = time.perf_counter()
            try:
                output = await _call(self.llm.generate, req.text)
            except Exception as exc:  # noqa: BLE001
                llm_error = f"{type(exc).__name__}: {exc}"
            timings["llm"] = _ms(t)
        timings["total"] = _ms(t0)

        return GatewayResult(
            request_id=str(uuid.uuid4()),
            tenant_id=tenant.tenant_id,
            route=route,
            reason=decision.reason,
            q=risk.q,
            g_light_label=risk.label,
            need_strong=decision.need_strong,
            bypass=decision.bypass,
            policy_compliant=policy_compliant(decision, route),
            guard_action=None if verdict is None else verdict.action,
            admitted_to_llm=admitted,
            output=output,
            llm_error=llm_error,
            slo_ms=tenant.slo_ms,
            slo_ok=timings["admission"] <= tenant.slo_ms,
            timings_ms=timings,
            metadata=meta,
        )

    def status(self) -> dict[str, Any]:
        return {
            "policy": self.config.policy,
            "fail_closed": self.config.fail_closed,
            "strong_inflight": self.limiter.inflight,
            "strong_waiting": self.limiter.waiting,
            "strong_limit": self.limiter.limit,
            "bg_rps": self.config.budget.bg_rps,
        }

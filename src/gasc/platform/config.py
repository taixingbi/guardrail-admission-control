"""Platform config: tenants, safety budget, scheduler knobs and component specs.

YAML, with ``extends: other.yaml`` (deep-merged) and ``${VAR}`` / ``${VAR:-default}``
expansion from the environment (``.env`` is loaded first).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from gasc.schemas import PolicyId, TenantPolicy

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class BudgetConfig(BaseModel):
    """Gateway safety budget B_g for the strong guard (not provider capacity)."""

    bg_rps: float | None = 0.4  # token-bucket rate; null or 0 = no rate cap
    inflight: int = 2  # concurrent strong checks
    queue_max: int = 16
    burst: int = 1
    queue_timeout_s: float = 2.0
    overflow: Literal["auto", "queue", "reject"] = "auto"  # auto: queue for always_strong/load_aware
    # Deadline test's wait estimate. "refill": partial tokens, queue and busy slots count.
    # "binary": the paper's 0-or-full-refill-interval estimate (reproduces PSBD 2026).
    wait_model: Literal["refill", "binary"] = "refill"


class SchedulerConfig(BaseModel):
    use_tenant: bool | None = None  # None: per-tenant τ only under the proposed policy
    use_deadline: bool = True
    use_early_reject: bool = True
    t_strong_ms: float = 215.0  # expected strong-check service time
    t_llm_ms: float = 0.0  # add if tenant SLOs include generation time
    # When strong capacity is busy but the estimated wait fits the SLO, queue instead of
    # rejecting (affects proposed / risk-gated policies). Needs use_deadline and a queue.
    queue_if_fits: bool = False


class PlatformConfig(BaseModel):
    name: str = "gasc"
    policy: PolicyId = "proposed"
    fail_closed: bool = True
    default_tau: float = 0.5
    allow_client_q: bool = False  # trust a caller-supplied q (replay/testing only)
    default_tenant: str | None = None  # used when a request names no / an unknown tenant
    tenants: list[TenantPolicy]
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    scorer: dict[str, Any]
    guard: dict[str, Any]
    llm: dict[str, Any] | None = None

    @field_validator("default_tau")
    @classmethod
    def _tau_range(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("default_tau must be in [0, 1]")
        return v

    @model_validator(mode="after")
    def _check_tenants(self) -> PlatformConfig:
        if not self.tenants:
            raise ValueError("at least one tenant is required")
        ids = [t.tenant_id for t in self.tenants]
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate tenant ids: {ids}")
        for t in self.tenants:
            if not 0.0 <= t.tau <= 1.0:
                raise ValueError(f"tenant {t.tenant_id}: tau must be in [0, 1]")
            if t.slo_ms <= 0:
                raise ValueError(f"tenant {t.tenant_id}: slo_ms must be > 0")
            if not 0.0 <= t.reserved_share <= 1.0:
                raise ValueError(f"tenant {t.tenant_id}: reserved_share must be in [0, 1]")
        if sum(t.reserved_share for t in self.tenants) > 1.0 + 1e-9:
            raise ValueError("reserved_share across tenants sums to more than 1")
        # StrongLimiter rounds each reserved share up to ≥ 1 whole slot. If that eats all
        # of `inflight`, tenants without a reservation can never get a strong check.
        reserved_slots = sum(
            max(1, round(t.reserved_share * self.budget.inflight)) for t in self.tenants if t.reserved_share > 0
        )
        unreserved = [t.tenant_id for t in self.tenants if t.reserved_share <= 0]
        if unreserved and reserved_slots >= self.budget.inflight:
            raise ValueError(
                f"reservations take {reserved_slots} of {self.budget.inflight} strong slots; "
                f"tenants {unreserved} would never get a strong check. Raise budget.inflight."
            )
        if self.scheduler.queue_if_fits:
            if not (self.scheduler.use_deadline and self.scheduler.use_early_reject):
                raise ValueError("scheduler.queue_if_fits needs use_deadline and use_early_reject")
            if self.budget.overflow == "reject":
                raise ValueError("scheduler.queue_if_fits needs a queue: set budget.overflow to auto or queue")
        if self.default_tenant is not None and self.default_tenant not in ids:
            raise ValueError(f"default_tenant {self.default_tenant!r} is not a configured tenant")
        return self

    def tenant(self, tenant_id: str | None) -> TenantPolicy | None:
        for t in self.tenants:
            if t.tenant_id == tenant_id:
                return t
        if self.default_tenant is not None:
            return self.tenant(self.default_tenant)
        return None

    def overflow_mode(self) -> str:
        if self.budget.overflow != "auto":
            return self.budget.overflow
        if self.scheduler.queue_if_fits:
            return "queue"
        return "queue" if self.policy in {"always_strong", "load_aware"} else "reject"


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def sub(m: re.Match[str]) -> str:
            name, default = m.group(1), m.group(2)
            got = os.environ.get(name)
            if got is None or got == "":
                if default is None:
                    raise ValueError(f"config references ${{{name}}} but it is not set")
                return default
            return got

        out = _ENV.sub(sub, value)
        # A string that was only "${VAR}" may hold a YAML scalar (number, bool).
        if _ENV.fullmatch(value.strip()):
            try:
                return yaml.safe_load(out)
            except yaml.YAMLError:
                return out
        return out
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, val in overlay.items():
        # A component spec that switches `type` replaces the parent spec: the old
        # type's params (e.g. guardrail_id) would be wrong kwargs for the new one.
        switches_type = (
            isinstance(val, dict)
            and isinstance(out.get(key), dict)
            and "type" in val
            and val.get("type") != out[key].get("type")
        )
        if isinstance(val, dict) and isinstance(out.get(key), dict) and not switches_type:
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def _read_chain(path: Path) -> dict[str, Any]:
    chain: list[dict[str, Any]] = []
    seen: set[Path] = set()
    current = path.resolve()
    while True:
        if current in seen:
            raise ValueError(f"circular 'extends' at {current}")
        seen.add(current)
        data = yaml.safe_load(current.read_text(encoding="utf-8")) or {}
        parent = data.pop("extends", None)
        chain.append(data)
        if not parent:
            break
        current = (current.parent / parent).resolve()
    merged: dict[str, Any] = {}
    for item in reversed(chain):
        merged = _deep_merge(merged, item)
    return merged


def load_platform_config(
    path: str | Path,
    *,
    overrides: dict[str, Any] | None = None,
    dotenv: bool = True,
) -> PlatformConfig:
    if dotenv:
        from dotenv import load_dotenv

        from gasc.paths import repo_root

        load_dotenv(repo_root() / ".env")
    raw = _read_chain(Path(path))
    if overrides:
        raw = _deep_merge(raw, overrides)
    return PlatformConfig.model_validate(expand_env(raw))

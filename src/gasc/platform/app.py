"""HTTP front end for GuardrailGateway (FastAPI + Prometheus metrics)."""

from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

from gasc.platform.engine import GatewayRequest, GuardrailGateway, UnknownTenantError

DEFAULT_CONFIG_ENV = "GASC_PLATFORM_CONFIG"
DEFAULT_CONFIG = "configs/platform.yaml"


class InferRequest(BaseModel):
    text: str
    tenant_id: str | None = None
    q: float | None = Field(default=None, description="Caller-supplied risk; ignored unless allow_client_q")
    generate: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class InferResponse(BaseModel):
    request_id: str
    tenant_id: str
    route: str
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
    metadata: dict[str, Any] = Field(default_factory=dict)


def _metrics():
    from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

    reg = CollectorRegistry()
    return reg, {
        "requests": Counter(
            "gasc_requests_total", "Requests by outcome", ["tenant", "route", "reason"], registry=reg
        ),
        "bypass": Counter("gasc_bypass_total", "Required strong checks skipped (fail-open)", ["tenant"], registry=reg),
        "admission": Histogram(
            "gasc_admission_seconds",
            "Admission latency (score + schedule + strong)",
            ["tenant"],
            buckets=(0.01, 0.05, 0.1, 0.2, 0.4, 0.6, 0.8, 1.0, 2.0, 5.0),
            registry=reg,
        ),
        "inflight": Gauge("gasc_strong_inflight", "Strong checks in flight", registry=reg),
        "waiting": Gauge("gasc_strong_waiting", "Requests queued for a strong check", registry=reg),
    }


def create_app(gateway: GuardrailGateway | None = None, *, config_path: str | None = None) -> FastAPI:
    if gateway is None:
        path = config_path or os.environ.get(DEFAULT_CONFIG_ENV, DEFAULT_CONFIG)
        gateway = GuardrailGateway.from_config(path)
    gw = gateway
    registry, m = _metrics()
    app = FastAPI(title=f"{gw.config.name} guardrail gateway")
    app.state.gateway = gw

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/status")
    def status() -> dict[str, Any]:
        return gw.status()

    @app.get("/v1/tenants")
    def tenants() -> list[dict[str, Any]]:
        return [t.model_dump() for t in gw.config.tenants]

    @app.post("/v1/infer", response_model=InferResponse)
    async def infer(req: InferRequest) -> InferResponse:
        try:
            res = await gw.handle(
                GatewayRequest(
                    text=req.text,
                    tenant_id=req.tenant_id,
                    q=req.q,
                    generate=req.generate,
                    metadata=req.metadata,
                )
            )
        except UnknownTenantError:
            raise HTTPException(status_code=404, detail=f"unknown tenant {req.tenant_id!r}") from None
        m["requests"].labels(res.tenant_id, res.route, res.reason).inc()
        if res.bypass:
            m["bypass"].labels(res.tenant_id).inc()
        m["admission"].labels(res.tenant_id).observe(res.timings_ms["admission"] / 1000)
        return InferResponse(**res.__dict__)

    @app.get("/metrics")
    def metrics() -> Response:
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        m["inflight"].set(gw.limiter.inflight)
        m["waiting"].set(gw.limiter.waiting)
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app

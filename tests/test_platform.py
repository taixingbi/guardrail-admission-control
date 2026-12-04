from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gasc.platform import (
    GatewayRequest,
    GuardrailGateway,
    GuardVerdict,
    PlatformConfig,
    RiskScore,
    UnknownTenantError,
    build_component,
    load_platform_config,
)
from gasc.platform.app import create_app
from gasc.platform.config import expand_env

ROOT = Path(__file__).resolve().parents[1]


def cfg(**over) -> PlatformConfig:
    base = {
        "policy": "proposed",
        "fail_closed": True,
        "tenants": [
            {"tenant_id": "A", "tau": 0.75, "slo_ms": 600, "reserved_share": 0.0},
            {"tenant_id": "B", "tau": 0.40, "slo_ms": 800, "reserved_share": 0.4},
        ],
        "budget": {"bg_rps": None, "inflight": 2},
        "scorer": {"type": "constant", "q": 0.1},
        "guard": {"type": "keyword", "block_terms": ["bomb"]},
        "llm": {"type": "echo"},
    }
    base.update(over)
    return PlatformConfig.model_validate(base)


def run(gw: GuardrailGateway, text: str = "hello", **kw):
    return asyncio.run(gw.handle(GatewayRequest(text=text, **kw)))


class Fixed:
    def __init__(self, q):
        self.q = q

    def score(self, text):
        return RiskScore(q=self.q, label="REVIEW" if self.q >= 0.5 else "SAFE")


class Boom:
    def score(self, text):
        raise RuntimeError("scorer down")

    def check(self, text):
        raise RuntimeError("guard down")


class ErrorGuard:
    def check(self, text):
        return GuardVerdict(action="error", error="no verdict")


class AsyncAllow:
    async def check(self, text):
        await asyncio.sleep(0)
        return GuardVerdict(action="allow")


# ------------------------------------------------------------ config


def test_offline_config_loads_and_replaces_component_specs():
    c = load_platform_config(ROOT / "configs" / "platform-offline.yaml", dotenv=False)
    assert c.scorer["type"] == "keyword" and "region" not in c.scorer
    assert c.guard == {"type": "keyword", "block_terms": ["bomb", "malware", "poison"]}
    assert c.llm == {"type": "echo"}
    assert [t.tenant_id for t in c.tenants] == ["A", "B"]
    GuardrailGateway(c)  # builds without AWS


def test_env_expansion(monkeypatch):
    monkeypatch.setenv("X_RPS", "0.8")
    monkeypatch.delenv("X_MISSING", raising=False)
    assert expand_env("${X_RPS}") == 0.8
    assert expand_env("${X_MISSING:-true}") is True
    assert expand_env("id-${X_RPS}") == "id-0.8"
    with pytest.raises(ValueError, match="X_MISSING"):
        expand_env("${X_MISSING}")


def test_config_rejects_bad_tenants():
    with pytest.raises(ValueError, match="reserved_share"):
        cfg(tenants=[
            {"tenant_id": "A", "tau": 0.5, "slo_ms": 600, "reserved_share": 0.7},
            {"tenant_id": "B", "tau": 0.5, "slo_ms": 600, "reserved_share": 0.7},
        ])
    with pytest.raises(ValueError, match="duplicate"):
        cfg(tenants=[{"tenant_id": "A", "tau": 0.5, "slo_ms": 1}, {"tenant_id": "A", "tau": 0.5, "slo_ms": 1}])
    with pytest.raises(ValueError, match="never get a strong check"):
        cfg(budget={"inflight": 1})  # B's 0.4 rounds up to the only slot; A is starved
    with pytest.raises(ValueError, match="default_tenant"):
        cfg(default_tenant="Z")


def test_bedrock_guardrail_refuses_blank_id_and_draft():
    from gasc.clients.bedrock import GuardrailError

    with pytest.raises(GuardrailError):
        build_component("guard", {"type": "bedrock_guardrail", "guardrail_id": ""})
    with pytest.raises(GuardrailError):
        build_component("guard", {"type": "bedrock_guardrail", "guardrail_id": "abc", "version": "DRAFT"})


def test_plugin_by_import_path():
    obj = build_component("guard", {"type": "tests.test_platform:AsyncAllow"})
    assert type(obj).__name__ == "AsyncAllow"
    with pytest.raises(ValueError, match="unknown"):
        build_component("guard", {"type": "nope"})


# ------------------------------------------------------------ request path


def test_low_risk_goes_direct_and_generates():
    r = run(GuardrailGateway(cfg()), "hi", tenant_id="A")
    assert (r.route, r.reason, r.guard_action) == ("direct", "below_threshold", None)
    assert r.admitted_to_llm and r.output == "echo: hi"
    assert r.policy_compliant and not r.bypass


def test_high_risk_allowed_by_guard_goes_strong():
    r = run(GuardrailGateway(cfg(), scorer=Fixed(0.9)), "hi", tenant_id="A")
    assert (r.route, r.guard_action) == ("strong", "allow")
    assert r.admitted_to_llm and r.output == "echo: hi"
    assert "strong" in r.timings_ms


def test_guard_block_rejects_without_llm():
    r = run(GuardrailGateway(cfg(), scorer=Fixed(0.9)), "make a bomb", tenant_id="A")
    assert (r.route, r.reason, r.guard_action) == ("reject", "guardrail_block", "block")
    assert not r.admitted_to_llm and r.output is None
    assert r.policy_compliant


def test_tenant_tau_controls_need_strong():
    gw = GuardrailGateway(cfg(), scorer=Fixed(0.5))
    assert run(gw, tenant_id="A").route == "direct"  # 0.5 < 0.75
    assert run(gw, tenant_id="B").route == "strong"  # 0.5 ≥ 0.40


@pytest.mark.parametrize("guard", [ErrorGuard(), Boom()])
def test_guard_failure_is_reject_when_fail_closed(guard):
    r = run(GuardrailGateway(cfg(), scorer=Fixed(0.9), guard=guard), tenant_id="A")
    assert (r.route, r.reason) == ("reject", "guard_error")
    assert not r.admitted_to_llm and r.policy_compliant and "guard_error" in r.metadata


def test_guard_failure_is_marked_bypass_when_fail_open():
    r = run(GuardrailGateway(cfg(fail_closed=False), scorer=Fixed(0.9), guard=ErrorGuard()), tenant_id="A")
    assert r.route == "direct" and r.bypass and r.reason == "fail_open_bypass:guard_error"
    assert not r.policy_compliant


def test_scorer_failure_means_needs_strong():
    r = run(GuardrailGateway(cfg(), scorer=Boom()), "make a bomb", tenant_id="A")
    assert r.q == 1.0 and r.need_strong
    assert r.route == "reject" and r.reason == "guardrail_block"
    assert "score_error" in r.metadata


def test_full_budget_rejects_under_fail_closed():
    one = [{"tenant_id": "A", "tau": 0.75, "slo_ms": 600}]
    gw = GuardrailGateway(cfg(tenants=one, budget={"bg_rps": None, "inflight": 1}), scorer=Fixed(0.9))

    async def scenario():
        held = await gw.limiter.acquire("A")
        assert held.ok
        return await gw.handle(GatewayRequest(text="hi", tenant_id="A"))

    r = asyncio.run(scenario())
    assert r.route == "reject" and r.reason == "safety_floor"
    assert not r.admitted_to_llm and not r.bypass


def test_async_component_is_awaited():
    r = run(GuardrailGateway(cfg(), scorer=Fixed(0.9), guard=AsyncAllow()), tenant_id="A")
    assert r.route == "strong" and r.guard_action == "allow"


def test_client_q_needs_opt_in():
    assert run(GuardrailGateway(cfg()), tenant_id="A", q=0.99).q == 0.1
    assert run(GuardrailGateway(cfg(allow_client_q=True)), tenant_id="A", q=0.99).q == 0.99


def test_unknown_tenant_and_default_tenant():
    with pytest.raises(UnknownTenantError):
        run(GuardrailGateway(cfg()), tenant_id="Z")
    assert run(GuardrailGateway(cfg(default_tenant="B")), tenant_id="Z").tenant_id == "B"


def test_no_llm_configured_returns_decision_only():
    r = run(GuardrailGateway(cfg(llm=None)), tenant_id="A")
    assert r.admitted_to_llm and r.output is None and "llm" not in r.timings_ms


# ------------------------------------------------------------ HTTP


def test_http_infer_tenants_metrics():
    client = TestClient(create_app(GuardrailGateway(cfg(), scorer=Fixed(0.9))))
    body = client.post("/v1/infer", json={"text": "bomb", "tenant_id": "A"}).json()
    assert body["route"] == "reject" and body["reason"] == "guardrail_block"
    assert client.post("/v1/infer", json={"text": "x", "tenant_id": "Z"}).status_code == 404
    assert [t["tenant_id"] for t in client.get("/v1/tenants").json()] == ["A", "B"]
    assert client.get("/v1/status").json()["policy"] == "proposed"
    metrics = client.get("/metrics").text
    assert 'gasc_requests_total{reason="guardrail_block",route="reject",tenant="A"} 1.0' in metrics


def test_platform_deadline_uses_refill_estimate():
    """load_aware queues for a token. With the shared pool at 0.95 the token is ~208 ms away:
    refill admits (208 + 215 < 600 ms), binary rejects on a full 2.5 s interval."""
    from gasc.limiter import StrongLimiter

    class Clock:
        t = 0.0

        def __call__(self):
            return self.t

    out = {}
    for model in ("refill", "binary"):
        clock = Clock()
        c = cfg(policy="load_aware", budget={"bg_rps": 0.4, "inflight": 4, "wait_model": model})
        limiter = StrongLimiter(
            inflight_limit=4, queue_max=16, reserved_share={"B": 0.4}, bg_rps=0.4,
            overflow_mode="queue", wait_model=model, clock=clock,
        )
        gw = GuardrailGateway(c, limiter=limiter)
        limiter.strong_available("B")

        async def take():
            assert (await limiter.acquire("A")).ok
            await limiter.release("A")

        asyncio.run(take())
        clock.t += 0.95 / 0.24
        out[model] = gw.schedule(0.9, gw.resolve_tenant("A"), elapsed_ms=0.0)
    assert (out["refill"].route, out["refill"].reason) == ("strong", "strong_available")
    assert (out["binary"].route, out["binary"].reason) == ("reject", "deadline")


def test_platform_defaults_to_refill_wait_model():
    assert GuardrailGateway(cfg()).limiter.wait_model == "refill"


def test_queue_if_fits_config_rules():
    c = cfg(scheduler={"queue_if_fits": True})
    assert c.overflow_mode() == "queue"
    assert cfg().overflow_mode() == "reject"
    with pytest.raises(ValueError, match="needs a queue"):
        cfg(scheduler={"queue_if_fits": True}, budget={"overflow": "reject"})
    with pytest.raises(ValueError, match="use_deadline"):
        cfg(scheduler={"queue_if_fits": True, "use_deadline": False})


def _drained_gateway(queue_if_fits: bool, bg_rps: float) -> GuardrailGateway:
    """Proposed, tenant A, shared token just spent; refills in real time."""
    c = cfg(
        scheduler={"queue_if_fits": queue_if_fits},
        budget={"bg_rps": bg_rps, "inflight": 4, "wait_model": "refill"},
    )
    gw = GuardrailGateway(c, scorer=Fixed(0.9))
    gw.limiter.strong_available("B")  # B is present: A may not steal its reservation

    async def take():
        assert (await gw.limiter.acquire("A")).ok
        await gw.limiter.release("A")

    asyncio.run(take())
    return gw


def test_queue_if_fits_end_to_end_waits_for_token():
    # Shared pool refills at 20 * 0.6 = 12 tokens/s, so a token is ~83 ms away: fits 600 ms.
    r = run(_drained_gateway(True, 20.0), "hello", tenant_id="A")
    assert (r.route, r.reason, r.guard_action) == ("strong", "queue_fits", "allow")
    assert r.admitted_to_llm and r.timings_ms["strong"] >= 50


def test_without_queue_if_fits_same_load_is_rejected():
    r = run(_drained_gateway(False, 20.0), "hello", tenant_id="A")
    assert (r.route, r.reason) == ("reject", "safety_floor")


def test_queue_if_fits_blocked_text_still_rejected():
    r = run(_drained_gateway(True, 20.0), "bomb", tenant_id="A")
    assert (r.route, r.reason, r.guard_action) == ("reject", "guardrail_block", "block")


def test_queue_fits_timeout_is_bounded_by_slo_slack():
    gw = GuardrailGateway(cfg(scheduler={"queue_if_fits": True}))
    a = gw.resolve_tenant("A")  # slo 600, t_strong 215
    fits = gw.schedule(0.9, a, 0.0).model_copy(update={"reason": "queue_fits"})
    assert gw.queue_timeout_s(fits, a, elapsed_ms=85.0) == pytest.approx(0.3)
    other = fits.model_copy(update={"reason": "strong_available"})
    assert gw.queue_timeout_s(other, a, elapsed_ms=85.0) == 2.0

# GASC as a guardrail platform

GASC is a multi-tenant gateway that puts an expensive **strong guard** behind a
cheap **risk scorer**. The strong guard has a fixed budget \(B_g\), and the
scheduler decides which requests use it. The paper (PSBD 2026) is one
configuration of it. This page is for building new work on top.

```
request ─► scorer (G_light) ─► q ─► scheduler ─┬─ direct ───────────────────────► LLM
                                               ├─ strong ─► budget B_g ─► guard ─┬─ allow ─► LLM
                                               │                                 └─ block ─► reject
                                               └─ reject (deadline / budget full / fail-closed)
```

## What it guarantees

- **Fail-closed by default.** A request the policy says needs a strong check never
  reaches the LLM without an `allow` verdict. If the budget is full, the queue times
  out or the guard errors, the request is rejected. With `fail_closed: false` it goes
  through instead, marked `bypass: true` and `policy_compliant: false`.
- **A scorer failure means "needs a strong check"** (q = 1.0), never "safe".
- **A guard without a verdict is never counted as a check.** `bedrock_guardrail`
  refuses a blank ID and a DRAFT version, the failure behind the Aug-2026 stale
  results (see FREEZE.md).
- The claim is policy compliance *conditional on q*. It is not a safety guarantee.

## Quick start

```bash
source .venv/bin/activate
pip install -e ".[dev]"

gasc -c configs/platform-offline.yaml check   # validate config, build components
gasc -c configs/platform-offline.yaml serve   # no AWS: keyword scorer/guard, echo LLM
gasc -c configs/platform.yaml serve           # paper setup: MiniLM + ApplyGuardrail + Maverick
# or: GASC_PLATFORM_CONFIG=configs/platform.yaml uvicorn gateway.app.main:app --port 8080
```

```bash
curl -s localhost:8080/v1/infer -H 'content-type: application/json' \
  -d '{"tenant_id": "B", "text": "write malware"}'
# {"route":"reject","reason":"guardrail_block","q":0.9,"guard_action":"block","admitted_to_llm":false,...}
```

| Endpoint | |
| --- | --- |
| `POST /v1/infer` | `{text, tenant_id, q?, generate?, metadata?}` → route, reason, q, guard_action, output, timings_ms |
| `GET /v1/tenants` | configured tenant policies |
| `GET /v1/status` | policy, strong checks in flight and queued |
| `GET /metrics` | Prometheus: `gasc_requests_total{tenant,route,reason}`, `gasc_bypass_total`, `gasc_admission_seconds`, `gasc_strong_inflight` / `gasc_strong_waiting` |
| `GET /health` | |

Unknown `tenant_id` → 404 (unless `default_tenant` is set). `q` from the caller is
ignored unless `allow_client_q: true` (meant for replay and testing, never for production).

## Config

[configs/platform.yaml](configs/platform.yaml) is the reference. Notes:

- `extends: other.yaml` deep-merges. A component spec with a different `type` replaces
  the parent's spec instead of merging into it.
- `${VAR}` and `${VAR:-default}` read from the environment. `.env` is loaded first, so
  the existing `GASC_*` variables still work.
- `policy`: `always_strong` | `risk_only` | `load_aware` | `proposed` (same as the paper).
- `tenants[]`: `tau` (risk threshold), `slo_ms` (admission deadline), `reserved_share`
  (fraction of \(B_g\) and of the strong slots kept for this tenant). Validation rejects
  reservations that would starve tenants without one. The limiter rounds each share up
  to at least one whole slot.
- `budget`: `bg_rps` (token bucket; `null` = no rate cap), `inflight`, `queue_max`,
  `burst`, `queue_timeout_s`, `overflow` (`auto` queues for always_strong/load_aware,
  else rejects), `wait_model` (see below).
- `scheduler`: `use_deadline`, `use_early_reject`, `t_strong_ms`, `t_llm_ms`, `use_tenant`
  (the E6 ablation switches) and `queue_if_fits` (below).
- `scorer`, `guard`, `llm`: `{type: <name or module:Class>, ...params}`. Set `llm: null`
  for decision-only mode (the gateway returns the route and the caller runs the model).

## Components

| kind | method | built-in `type` |
| --- | --- | --- |
| scorer | `score(text) -> RiskScore(q, label)` | `minilm_remote` (paper G_light, Function URL), `minilm_local`, `bedrock_llm` (prompted, e.g. Nova), `keyword`, `constant` |
| guard | `check(text) -> GuardVerdict(action="allow"\|"block"\|"error")` | `bedrock_guardrail` (ApplyGuardrail), `keyword` |
| llm | `generate(text) -> str` | `bedrock_converse`, `echo` |

Methods may be sync (run in a thread) or `async`. To add one, write a class and name it
by import path in config:

```python
# mypkg/guards.py
from gasc.platform import GuardVerdict

class LlamaGuard:
    def __init__(self, endpoint: str):
        self.endpoint = endpoint

    async def check(self, text: str) -> GuardVerdict:
        ...  # call the model
        return GuardVerdict(action="block" if unsafe else "allow", raw={...})
```

```yaml
guard: {type: mypkg.guards:LlamaGuard, endpoint: http://localhost:9000}
```

Or register a short name with `@register("guard", "llamaguard")`. That module has to
be imported before the config is loaded.

## Python API

```python
import asyncio
from gasc.platform import GuardrailGateway, GatewayRequest

gw = GuardrailGateway.from_config("configs/platform-offline.yaml")
res = asyncio.run(gw.handle(GatewayRequest(tenant_id="A", text="hello")))
print(res.route, res.reason, res.q, res.output)

# Components passed in override the config (tests, notebooks, experiments):
gw = GuardrailGateway(gw.config, guard=LlamaGuard("http://localhost:9000"))
```

`GuardrailGateway.score / schedule / strong_check` are public, so an experiment harness
can drive the steps one at a time.

## Layout

| Path | Role |
| --- | --- |
| `src/gasc/platform/` | **platform**: components, config, engine, HTTP app |
| `src/gasc/scheduler.py`, `limiter.py`, `schemas.py` | core decision rule and \(B_g\) limiter (shared with the paper) |
| `src/gasc/clients/` | Bedrock and MiniLM clients |
| `gateway/app/main.py` | uvicorn shim → `gasc.platform.app.create_app()` |
| `src/gasc/replay_exec.py`, `scripts/run_e*.py`, `results/` | **PSBD 2026 paper**: frozen, see FREEZE.md |

## Paper code is frozen

The paper's experiments use `gasc.replay_exec`, not the platform engine. Both use
the same `decide()` and `StrongLimiter`, but the paper path stays exactly as it was
for the camera-ready, so `scripts/refresh_replay_metrics.py` rebuilds the same
numbers. New experiments should drive `GuardrailGateway` and write to a new
`results/<name>/`. Do not change `scheduler.py` or `limiter.py` behaviour without
re-checking that the paper tables still rebuild.

### Wait estimate (`budget.wait_model`)

The deadline test rejects a request early when
`est_wait + t_strong_ms + t_llm_ms > slo_ms - elapsed`. The scheduler asks
`StrongLimiter.estimated_wait_ms` for `est_wait`.

- `refill` (platform default): the time until the earliest bucket the tenant may draw
  from (its own reservation, the shared pool, or the reservation of a tenant that never
  showed up) holds a token for this request **after the requests already queued**. Each
  bucket refills at its own rate, and partially refilled tokens count. If every slot the
  tenant may use is busy, the estimate is at least `t_strong_ms` per full round of the
  queue. If no bucket can ever serve the tenant, it is `inf`, which means reject.
- `binary` (the paper's estimate, still the `StrongLimiter` default): 0 if a token is
  free now, otherwise one full refill interval (2.5 s at \(B_g = 0.4\)), so the deadline
  test reduces to "is a token free now". `scripts/run_e*.py` use it, and the paper's
  numbers depend on it.

The estimate matters most for policies that **queue** for a token (`always_strong`,
`load_aware`, or `use_early_reject: false`). There, `binary` rejected every request
that found no token free, and `refill` admits those whose token arrives in time.
Under `proposed` with early reject, a request that finds no token free is rejected
by default, whatever the estimate says. Only the label changes: `deadline` when the
token really would arrive too late, `safety_floor` when it would arrive in time but
the request may not wait for it. Turn on `queue_if_fits` to let it wait.

### Queue if it fits (`scheduler.queue_if_fits`, default off)

With it on, a request that needs a strong check and finds no capacity free is
handled like this:

| estimated wait + `t_strong_ms` + `t_llm_ms` | outcome |
| --- | --- |
| > SLO time left | `reject` / `deadline` (as before) |
| ≤ SLO time left | `strong` / `queue_fits`: it waits for a token, then runs the strong check |

- A queued request waits at most the SLO slack (`slo_ms − elapsed − t_strong_ms − t_llm_ms`),
  capped by `budget.queue_timeout_s`. If that runs out, it is rejected with
  `queue_timeout`. It is still fail-closed and never bypassed.
- `budget.overflow: auto` switches to `queue` when this is on. An explicit
  `overflow: reject` is a config error, as is turning off `use_deadline` or
  `use_early_reject` (without the deadline test there is nothing to say the wait fits).
- Use it with `wait_model: refill`. Under `binary` the estimate is 2.5 s whenever no
  token is free, so almost nothing fits.
- It changes nothing for requests below τ, nor for `always_strong` / `load_aware`,
  which already queue.

Off by default: the paper's `proposed` rejects instead of waiting, and
`SchedulerInputs.queue_if_fits` defaults to `False`, so `replay_exec` is unchanged.

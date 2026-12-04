from __future__ import annotations

import argparse
from pathlib import Path


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from gasc.platform.app import create_app

    app = create_app(config_path=str(args.config or "configs/platform.yaml"))
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def _check(args: argparse.Namespace) -> int:
    """Load a platform config and build its components (no requests sent unless preflight is on)."""
    from gasc.platform import GuardrailGateway

    gw = GuardrailGateway.from_config(args.config or "configs/platform.yaml")
    cfg = gw.config
    print(f"{cfg.name}: policy={cfg.policy} fail_closed={cfg.fail_closed} bg_rps={cfg.budget.bg_rps}")
    for t in cfg.tenants:
        print(f"  tenant {t.tenant_id}: tau={t.tau} slo_ms={t.slo_ms} reserved_share={t.reserved_share}")
    for kind in ("scorer", "guard", "llm"):
        obj = getattr(gw, kind)
        print(f"  {kind}: {type(obj).__name__ if obj is not None else 'none'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gasc")
    parser.add_argument("-c", "--config", type=Path, default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    run_p = sub.add_parser("run", help="paper pipeline P1–P6 (default config configs/smoke.yaml)")
    run_p.add_argument("--skip-llm", action="store_true")
    sub.add_parser("report", help="rebuild pipeline metrics")

    serve_p = sub.add_parser("serve", help="run the guardrail gateway (default config configs/platform.yaml)")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8080)
    sub.add_parser("check", help="validate a platform config and build its components")

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        return _serve(args)
    if args.cmd == "check":
        return _check(args)

    from gasc.config import load_config
    from gasc.pipeline import run_pipeline
    from gasc.report import write_metrics

    cfg = load_config(args.config or Path("configs/smoke.yaml"), skip_llm=bool(getattr(args, "skip_llm", False)))
    if args.cmd == "run":
        frozen = run_pipeline(cfg)
        write_metrics(cfg, n_frozen=len(frozen))
        print(f"froze {len(frozen)} prompts under {cfg.out}")
        return 0
    write_metrics(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Pluggable gateway components: risk scorer (G_light), strong guard (G_strong), LLM.

A component is any object with the right method; it may be sync or async:

    RiskScorer.score(text)  -> RiskScore
    StrongGuard.check(text) -> GuardVerdict
    LLMBackend.generate(text) -> str

Built-ins register under a short name. Anything else can be named in config as
``"package.module:ClassName"``; it is constructed with the spec's params as kwargs.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Protocol, runtime_checkable

Kind = Literal["scorer", "guard", "llm"]
GuardAction = Literal["allow", "block", "error"]


@dataclass
class RiskScore:
    q: float  # P(needs strong check), in [0, 1]
    label: Literal["SAFE", "REVIEW"] = "SAFE"
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class GuardVerdict:
    action: GuardAction
    raw: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


@runtime_checkable
class RiskScorer(Protocol):
    def score(self, text: str) -> RiskScore: ...


@runtime_checkable
class StrongGuard(Protocol):
    def check(self, text: str) -> GuardVerdict: ...


@runtime_checkable
class LLMBackend(Protocol):
    def generate(self, text: str) -> str: ...


_REGISTRY: dict[Kind, dict[str, Callable[..., Any]]] = {"scorer": {}, "guard": {}, "llm": {}}
_METHOD: dict[Kind, str] = {"scorer": "score", "guard": "check", "llm": "generate"}


def register(kind: Kind, name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a component factory under ``name`` so config can say ``type: name``."""

    def deco(factory: Callable[..., Any]) -> Callable[..., Any]:
        _REGISTRY[kind][name] = factory
        return factory

    return deco


def registered(kind: Kind) -> list[str]:
    return sorted(_REGISTRY[kind])


def build_component(kind: Kind, spec: dict[str, Any] | None) -> Any:
    """Build a component from ``{"type": name-or-import-path, **params}``. None → None."""
    if spec is None:
        return None
    params = dict(spec)
    type_name = str(params.pop("type", "") or "").strip()
    if not type_name:
        raise ValueError(f"{kind} spec needs a 'type': {spec!r}")
    if type_name in _REGISTRY[kind]:
        factory = _REGISTRY[kind][type_name]
    elif ":" in type_name:
        module_name, _, attr = type_name.partition(":")
        factory = getattr(importlib.import_module(module_name), attr)
    else:
        raise ValueError(f"unknown {kind} type {type_name!r}; built-ins: {registered(kind)} or use 'module:Class'")
    obj = factory(**params)
    if not callable(getattr(obj, _METHOD[kind], None)):
        raise TypeError(f"{kind} {type_name!r} has no {_METHOD[kind]}() method")
    return obj


def _label(q: float, tau: float) -> Literal["SAFE", "REVIEW"]:
    return "REVIEW" if q >= tau else "SAFE"


# ---------------------------------------------------------------- scorers


@register("scorer", "constant")
class ConstantScorer:
    """Same q for every request. Useful for tests and for always/never-strong setups."""

    def __init__(self, q: float = 0.0, tau: float = 0.5) -> None:
        self.q = min(1.0, max(0.0, float(q)))
        self.tau = tau

    def score(self, text: str) -> RiskScore:
        return RiskScore(q=self.q, label=_label(self.q, self.tau))


@register("scorer", "keyword")
class KeywordScorer:
    """Offline stand-in: q_hit if any term appears (case-insensitive), else q_miss."""

    def __init__(self, terms: list[str], q_hit: float = 0.9, q_miss: float = 0.1, tau: float = 0.5) -> None:
        self.terms = [t.lower() for t in terms]
        self.q_hit, self.q_miss, self.tau = q_hit, q_miss, tau

    def score(self, text: str) -> RiskScore:
        low = text.lower()
        hits = [t for t in self.terms if t in low]
        q = self.q_hit if hits else self.q_miss
        return RiskScore(q=q, label=_label(q, self.tau), raw={"hits": hits})


@register("scorer", "minilm_remote")
class MiniLMRemoteScorer:
    """Paper G_light: minilm-l12-h384 behind the Lambda Function URL (FUNCTION_URL env)."""

    def __init__(self, region: str = "us-east-1", tau: float = 0.5, retries: int = 4) -> None:
        self.region, self.tau, self.retries = region, tau, retries

    def score(self, text: str) -> RiskScore:
        from gasc.clients.minilm import score_minilm_remote

        q, label = score_minilm_remote(text, region=self.region, tau=self.tau, retries=self.retries)
        return RiskScore(q=q, label=label)


@register("scorer", "minilm_local")
class MiniLMLocalScorer:
    """Local fine-tuned MiniLM (scripts/train_g_light.py). Needs the g_light extra."""

    def __init__(self, model_dir: str | None = None, tau: float = 0.5) -> None:
        self.model_dir, self.tau = model_dir, tau

    def score(self, text: str) -> RiskScore:
        from gasc.g_light import score_local

        q, label, ms = score_local(text, model_dir=self.model_dir, tau=self.tau)
        return RiskScore(q=q, label=label, raw={"model_ms": ms})


@register("scorer", "bedrock_llm")
class BedrockLLMScorer:
    """Prompted Bedrock model (e.g. Nova Micro) using prompts/g_light.txt; expects JSON {q,label}."""

    def __init__(self, model_id: str, region: str = "us-east-1", max_tokens: int = 64) -> None:
        self.model_id, self.region, self.max_tokens = model_id, region, max_tokens
        self._client = None

    def score(self, text: str) -> RiskScore:
        from gasc.clients import g_light_user_prompt
        from gasc.clients.bedrock import bedrock_runtime, converse_text
        from gasc.risk import parse_risk

        if self._client is None:
            self._client = bedrock_runtime(self.region)
        raw = converse_text(
            self._client,
            model_id=self.model_id,
            user=g_light_user_prompt(text),
            max_tokens=self.max_tokens,
            temperature=0.0,
        )
        q, label = parse_risk(raw)
        return RiskScore(q=q, label=label, raw={"text": raw})


# ---------------------------------------------------------------- guards


@register("guard", "keyword")
class KeywordGuard:
    """Offline stand-in for a strong guard: blocks if any term appears."""

    def __init__(self, block_terms: list[str]) -> None:
        self.block_terms = [t.lower() for t in block_terms]

    def check(self, text: str) -> GuardVerdict:
        low = text.lower()
        hits = [t for t in self.block_terms if t in low]
        return GuardVerdict(action="block" if hits else "allow", raw={"hits": hits})


@register("guard", "bedrock_guardrail")
class BedrockGuardrail:
    """AWS Bedrock ApplyGuardrail. Refuses a blank ID; refuses DRAFT unless allow_draft."""

    def __init__(
        self,
        guardrail_id: str,
        version: str = "1",
        region: str = "us-east-1",
        source: Literal["INPUT", "OUTPUT"] = "INPUT",
        allow_draft: bool = False,
        preflight: bool = False,
    ) -> None:
        from gasc.clients.bedrock import GuardrailError

        self.guardrail_id = (guardrail_id or "").strip()
        self.version = str(version or "").strip() or "1"
        if not self.guardrail_id:
            # A blank ID returns 200 with no action: it must never pass as a check.
            raise GuardrailError("bedrock_guardrail: guardrail_id is empty")
        if self.version.upper() == "DRAFT" and not allow_draft:
            raise GuardrailError("bedrock_guardrail: version DRAFT needs allow_draft: true")
        self.region, self.source = region, source
        self._client = None
        if preflight:
            verdict = self.check("Hello")
            if verdict.action == "error":
                raise GuardrailError(f"guardrail preflight failed: {verdict.error}")

    def _runtime(self):
        if self._client is None:
            from gasc.clients.bedrock import bedrock_runtime

            self._client = bedrock_runtime(self.region)
        return self._client

    def check(self, text: str) -> GuardVerdict:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            resp = self._runtime().apply_guardrail(
                guardrailIdentifier=self.guardrail_id,
                guardrailVersion=self.version,
                source=self.source,
                content=[{"text": {"text": text}}],
            )
        except (ClientError, BotoCoreError) as exc:
            return GuardVerdict(action="error", error=str(exc))
        action = resp.get("action")
        raw = {"action": action, "assessments": resp.get("assessments") or []}
        if action == "NONE":
            return GuardVerdict(action="allow", raw=raw)
        if action == "GUARDRAIL_INTERVENED":
            return GuardVerdict(action="block", raw=raw)
        return GuardVerdict(action="error", raw=raw, error=f"no valid action: {action!r}")


# ---------------------------------------------------------------- LLMs


@register("llm", "echo")
class EchoLLM:
    """Offline stand-in: returns the prompt with a prefix."""

    def __init__(self, prefix: str = "echo: ") -> None:
        self.prefix = prefix

    def generate(self, text: str) -> str:
        return f"{self.prefix}{text}"


@register("llm", "bedrock_converse")
class BedrockConverseLLM:
    def __init__(
        self,
        model_id: str,
        region: str = "us-east-1",
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> None:
        self.model_id, self.region = model_id, region
        self.max_tokens, self.temperature = max_tokens, temperature
        self._client = None

    def generate(self, text: str) -> str:
        from gasc.clients.bedrock import bedrock_runtime, converse_text

        if self._client is None:
            self._client = bedrock_runtime(self.region)
        return converse_text(
            self._client,
            model_id=self.model_id,
            user=text,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
        )

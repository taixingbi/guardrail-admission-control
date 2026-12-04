"""GASC as a reusable guardrail platform. See PLATFORM.md."""

from gasc.platform.components import (
    GuardVerdict,
    LLMBackend,
    RiskScore,
    RiskScorer,
    StrongGuard,
    build_component,
    register,
    registered,
)
from gasc.platform.config import BudgetConfig, PlatformConfig, SchedulerConfig, load_platform_config
from gasc.platform.engine import GatewayRequest, GatewayResult, GuardrailGateway, UnknownTenantError

__all__ = [
    "BudgetConfig",
    "GatewayRequest",
    "GatewayResult",
    "GuardVerdict",
    "GuardrailGateway",
    "LLMBackend",
    "PlatformConfig",
    "RiskScore",
    "RiskScorer",
    "SchedulerConfig",
    "StrongGuard",
    "UnknownTenantError",
    "build_component",
    "load_platform_config",
    "register",
    "registered",
]

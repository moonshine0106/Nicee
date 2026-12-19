"""Provider metadata; a catalog default is never evidence of availability."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

from nice.adapters.base import AgentAdapter
from nice.config import DEFAULT_RPC_TIMEOUT_S, Provider

DSH_OPENKODO_1214 = "openkodo/deepseek-v4.1-flash-1214"


@dataclass(frozen=True)
class ProviderCapabilities:
    protocol: Literal["acp", "codex_rpc", "claude_stream_json"]
    supports_quota_probe: bool = False
    supports_strict_sandbox_gate: bool = False
    supports_session_resume: bool = False
    supports_reasoning_config: bool = True
    supports_model_discovery: bool = True


@dataclass(frozen=True)
class ProviderSpec:
    provider: Provider
    display_name: str
    short_label: str
    env_exe_override: str
    default_model: str
    default_reasoning: str
    default_reasoning_levels: tuple[str, ...]
    fallback_models: tuple[tuple[str, str], ...]
    capabilities: ProviderCapabilities


_specs = (
    ProviderSpec(Provider.ANTIGRAVITY, "Antigravity", "AGY", "NICE_AGY_EXE", "gemini-4-hydrogen", "medium",
                 ("low", "medium", "high", "xhigh"), (("gemini-4-neon", "Gemini 4 Neon"), ("gemini-4-hydrogen", "Gemini 4 Hydrogen")),
                 ProviderCapabilities("acp", supports_session_resume=True)),
    ProviderSpec(Provider.CODEX, "Codex", "Codex", "NICE_CODEX_EXE", "gpt-6.2-sol", "medium",
                 ("low", "medium", "high", "xhigh"), (("gpt-6.2-sol", "GPT 6.2 Sol"),),
                 ProviderCapabilities("codex_rpc", supports_quota_probe=True, supports_strict_sandbox_gate=True, supports_session_resume=True)),
    ProviderSpec(Provider.DEEPSEEK_HARNESS, "DeepSeek Harness", "DSH", "NICE_DSH_EXE",
                 "deepseek-official/deepseek-v4-pro", "high", ("off", "low", "high", "max"),
                 (("deepseek-official/deepseek-v4-pro", "DeepSeek-V4-Pro"), ("deepseek-official/deepseek-flash", "DeepSeek-V4.1-Flash"),
                  ("deepseek-official/deepseek-v4-flash", "DeepSeek-V4-Flash")), ProviderCapabilities("acp")),
    ProviderSpec(Provider.OPENCODE, "OpenCode", "OpenCode", "NICE_OPENCODE_EXE", "opencode/default", "medium",
                 ("low", "medium", "high"), (), ProviderCapabilities("acp")),
    ProviderSpec(Provider.CLAUDE_CODE, "Claude Code", "Claude", "NICE_CLAUDE_EXE", "sonnet", "medium",
                 ("low", "medium", "high"), (), ProviderCapabilities("claude_stream_json")),
)
_SPECS = {spec.provider: spec for spec in _specs}
ACTIVE_PROVIDERS = tuple(_SPECS)


def get_provider_spec(provider: Provider | str) -> ProviderSpec:
    key = Provider(provider)
    if key not in _SPECS:
        raise ValueError(f"Provider {key} is not active")
    return _SPECS[key]


def create_adapter(
    provider: Provider | str, *, cwd: Path | str, custom_argv: Sequence[str] | None = None,
    on_rate_limits_updated: Callable[..., Any] | None = None,
    rpc_timeout_s: float = DEFAULT_RPC_TIMEOUT_S, **options: Any,
) -> AgentAdapter:
    """Build only the explicitly requested protocol; never fall back to another CLI."""
    key = get_provider_spec(provider).provider
    kwargs = dict(cwd=cwd, argv=custom_argv, rpc_timeout_s=rpc_timeout_s, **options)
    if key == Provider.CODEX:
        from nice.adapters.codex import CodexAdapter
        return CodexAdapter(on_rate_limits_updated=on_rate_limits_updated, **kwargs)
    if key == Provider.ANTIGRAVITY:
        from nice.adapters.antigravity import AntigravityAdapter
        return AntigravityAdapter(**kwargs)
    if key == Provider.DEEPSEEK_HARNESS:
        from nice.adapters.deepseek_harness import DeepSeekHarnessAdapter
        return DeepSeekHarnessAdapter(**kwargs)
    if key == Provider.OPENCODE:
        from nice.adapters.opencode import OpenCodeAdapter
        return OpenCodeAdapter(**kwargs)
    if key == Provider.CLAUDE_CODE:
        from nice.adapters.claude_code import ClaudeCodeAdapter
        return ClaudeCodeAdapter(**kwargs)
    raise ValueError(f"No adapter registered for {key}")

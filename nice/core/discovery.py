"""Stateless live model and capability discovery helper (zero NiceStore instantiation)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

from nice.adapters.antigravity import AntigravityAdapter
from nice.adapters.codex import CodexAdapter
from nice.config import APPROVED_PROFILES, ModelProfileName, Provider
from nice.runtime.process import resolve_agy_executable, resolve_codex_executable


@dataclass(frozen=True)
class DiscoveredModelOption:
    id: str
    display_name: str
    default_reasoning: str | None = None
    supported_reasoning_efforts: tuple[str, ...] = ()
    provider: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProviderDiscoveryResult:
    provider: str
    ok: bool
    cli_version: str
    executable: str
    models: tuple[DiscoveredModelOption, ...] = ()
    reasoning_options: tuple[str, ...] = ()
    modes: tuple[str, ...] = ()
    capabilities: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["models"] = [m.to_dict() for m in self.models]
        return data


def _extract_acp_option_values(config_options: Any, option_id: str) -> list[dict[str, str]]:
    if not isinstance(config_options, list):
        return []
    entry = next(
        (o for o in config_options if isinstance(o, dict) and str(o.get("id") or "") == option_id),
        None,
    )
    if not isinstance(entry, dict):
        return []
    opts = entry.get("options")
    if not isinstance(opts, list):
        return []
    out: list[dict[str, str]] = []
    for item in opts:
        if isinstance(item, dict) and item.get("value"):
            out.append(
                {
                    "value": str(item["value"]),
                    "name": str(item.get("name") or item["value"]),
                }
            )
    return out


async def discover_antigravity_models(
    cwd: Path | str,
    *,
    custom_argv: Sequence[str] | None = None,
    timeout_s: float = 15.0,
) -> ProviderDiscoveryResult:
    """Statelessly discover live Antigravity ACP models, thought levels, and modes."""
    work_cwd = Path(cwd).resolve()
    cli_ver = "unknown"
    exe_str = " ".join(custom_argv) if custom_argv else ""
    adapter = AntigravityAdapter(
        cwd=work_cwd,
        argv=custom_argv,
        rpc_timeout_s=timeout_s,
    )
    try:
        if custom_argv is None:
            exe_str = resolve_agy_executable()
            ver_proc = await asyncio.create_subprocess_exec(
                exe_str,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await asyncio.wait_for(ver_proc.communicate(), timeout=min(timeout_s, 10.0))
            cli_ver = out.decode("utf-8", errors="replace").strip() or "unknown"

        await adapter.start()
        assert adapter._transport is not None
        sess = await adapter._transport.request(
            "session/new",
            {"cwd": str(work_cwd), "mcpServers": []},
            timeout_s=timeout_s,
        )
        config_opts = (sess or {}).get("configOptions") or []
        sid = (sess or {}).get("sessionId")
        if sid:
            try:
                await adapter._transport.request("session/close", {"sessionId": sid}, timeout_s=5.0)
            except Exception:
                pass

        raw_models = _extract_acp_option_values(config_opts, "model")
        thought_vals = tuple(x["value"] for x in _extract_acp_option_values(config_opts, "thought_level"))
        mode_vals = tuple(x["value"] for x in _extract_acp_option_values(config_opts, "mode"))
        models = tuple(
            DiscoveredModelOption(
                id=m["value"],
                display_name=m["name"],
                default_reasoning=(
                    APPROVED_PROFILES[ModelProfileName.NEON].default_reasoning
                    if m["value"] == APPROVED_PROFILES[ModelProfileName.NEON].native_model
                    else (
                        APPROVED_PROFILES[ModelProfileName.HYDROGEN].default_reasoning
                        if m["value"] == APPROVED_PROFILES[ModelProfileName.HYDROGEN].native_model
                        else None
                    )
                ),
                supported_reasoning_efforts=thought_vals,
                provider=Provider.ANTIGRAVITY.value,
            )
            for m in raw_models
        )
        return ProviderDiscoveryResult(
            provider=Provider.ANTIGRAVITY.value,
            ok=len(models) > 0,
            cli_version=cli_ver,
            executable=exe_str,
            models=models,
            reasoning_options=thought_vals,
            modes=mode_vals,
            capabilities=dict(adapter._capabilities or {}),
            error=None if models else "Antigravity session/new returned no model configOptions.",
        )
    except Exception as exc:
        return ProviderDiscoveryResult(
            provider=Provider.ANTIGRAVITY.value,
            ok=False,
            cli_version=cli_ver,
            executable=exe_str,
            error=str(exc),
        )
    finally:
        await adapter.close(grace_s=0.3)


async def discover_codex_models(
    cwd: Path | str,
    *,
    custom_argv: Sequence[str] | None = None,
    timeout_s: float = 15.0,
) -> ProviderDiscoveryResult:
    """Statelessly discover live Codex app-server models and supported reasoning efforts."""
    work_cwd = Path(cwd).resolve()
    cli_ver = "unknown"
    exe_str = " ".join(custom_argv) if custom_argv else ""
    adapter = CodexAdapter(
        cwd=work_cwd,
        argv=custom_argv,
        rpc_timeout_s=timeout_s,
    )
    try:
        if custom_argv is None:
            codex_argv = resolve_codex_executable()
            exe_str = " ".join(codex_argv)
            ver_proc = await asyncio.create_subprocess_exec(
                *codex_argv,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await asyncio.wait_for(ver_proc.communicate(), timeout=min(timeout_s, 10.0))
            cli_ver = out.decode("utf-8", errors="replace").strip() or "unknown"

        await adapter.start()
        assert adapter._transport is not None
        res = await adapter._transport.request("model/list", {}, timeout_s=timeout_s)
        entries = (res or {}).get("data") or []
        models: list[DiscoveredModelOption] = []
        all_efforts: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            raw_efforts = entry.get("supportedReasoningEfforts") or []
            efforts: list[str] = []
            for item in raw_efforts:
                if isinstance(item, dict) and item.get("reasoningEffort"):
                    eff = str(item["reasoningEffort"])
                    efforts.append(eff)
                    if eff not in all_efforts:
                        all_efforts.append(eff)
                elif isinstance(item, str) and item.strip():
                    efforts.append(item.strip())
                    if item.strip() not in all_efforts:
                        all_efforts.append(item.strip())
            models.append(
                DiscoveredModelOption(
                    id=str(entry["id"]),
                    display_name=str(entry.get("displayName") or entry["id"]),
                    default_reasoning=(
                        str(entry["defaultReasoningEffort"])
                        if entry.get("defaultReasoningEffort")
                        else None
                    ),
                    supported_reasoning_efforts=tuple(efforts),
                    provider=Provider.CODEX.value,
                )
            )
        return ProviderDiscoveryResult(
            provider=Provider.CODEX.value,
            ok=len(models) > 0,
            cli_version=cli_ver,
            executable=exe_str,
            models=tuple(models),
            reasoning_options=tuple(all_efforts),
            capabilities={},
            error=None if models else "Codex model/list returned no models.",
        )
    except Exception as exc:
        return ProviderDiscoveryResult(
            provider=Provider.CODEX.value,
            ok=False,
            cli_version=cli_ver,
            executable=exe_str,
            error=str(exc),
        )
    finally:
        await adapter.close(grace_s=0.3)


async def discover_provider_capabilities(
    cwd: Path | str,
    *,
    agy_argv: Sequence[str] | None = None,
    codex_argv: Sequence[str] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Discover both Antigravity and Codex capabilities without touching SQLite stores."""
    agy_res, codex_res = await asyncio.gather(
        discover_antigravity_models(cwd, custom_argv=agy_argv, timeout_s=timeout_s),
        discover_codex_models(cwd, custom_argv=codex_argv, timeout_s=timeout_s),
    )
    return {
        "antigravity": agy_res.to_dict(),
        "codex": codex_res.to_dict(),
    }

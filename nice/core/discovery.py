"""Stateless live model and capability discovery helper (zero NiceStore instantiation)."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

from nice.adapters.antigravity import AntigravityAdapter
from nice.adapters.codex import CodexAdapter
from nice.adapters.simple_acp import iter_acp_options
from nice.adapters.deepseek_harness import decode_dsh_model
from nice.adapters.registry import DSH_OPENKODO_1214, get_provider_spec, create_adapter
from nice.config import APPROVED_PROFILES, ModelProfileName, Provider
from nice.runtime.process import (resolve_agy_executable, resolve_codex_executable,
                                  resolve_claude_executable, resolve_dsh_executable, resolve_opencode_executable,
                                  spawn_managed_process)


@dataclass(frozen=True)
class DiscoveredModelOption:
    id: str
    display_name: str
    default_reasoning: str | None = None
    supported_reasoning_efforts: tuple[str, ...] = ()
    provider: str = ""
    available: bool = True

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
    installed: bool = True
    authenticated: bool | None = None
    status: str = "error"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["models"] = [m.to_dict() for m in self.models]
        data["display_name"] = get_provider_spec(self.provider).display_name
        data["models_available"] = self.ok and any(m.available for m in self.models)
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
    return [{"value": value, "name": label} for value, label in iter_acp_options(entry.get("options")) if value]


def _command_for(provider: Provider) -> list[str]:
    if provider == Provider.ANTIGRAVITY:
        return [resolve_agy_executable()]
    if provider == Provider.CODEX:
        return resolve_codex_executable()
    if provider == Provider.DEEPSEEK_HARNESS:
        return resolve_dsh_executable()
    if provider == Provider.OPENCODE:
        return resolve_opencode_executable()
    if provider == Provider.CLAUDE_CODE:
        return resolve_claude_executable()
    raise ValueError(f"Unsupported provider: {provider}")


def is_provider_cli_installed(provider: Provider | str) -> bool:
    try:
        return bool(_command_for(Provider(provider)))
    except (ValueError, OSError):
        return False


def _missing(provider: Provider) -> ProviderDiscoveryResult:
    return ProviderDiscoveryResult(provider.value, False, "unknown", "", installed=False,
                                   authenticated=False, status="not_installed", error="CLI is not installed.")


def _failed_probe(provider, version, executable, exc):
    # Show failure class, not raw stderr/account details from an external CLI.
    needs_auth = any(k in str(exc).lower() for k in (
        "authentication required", "not authenticated", "not logged in", "missing_credential",
        "missing credential", "invalid_credential"))
    return ProviderDiscoveryResult(provider.value, False, version, executable,
                                   status="auth_required" if needs_auth else "probe_failed",
                                   authenticated=False if needs_auth else None,
                                   error="Sign in or configure the CLI credential." if needs_auth else
                                         "CLI capability probe failed (" + type(exc).__name__ + ").")


async def _cli_text(argv, cwd, timeout_s, limit=256 * 1024, *, json_document=False):
    # Job-bound even for version/auth/metadata queries: no input, no model turn.
    child = await spawn_managed_process(argv, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
                                        stderr=asyncio.subprocess.DEVNULL)
    try:
        assert child.stdout is not None
        output = bytearray()
        async with asyncio.timeout(timeout_s):
            while chunk := await child.stdout.read(min(65536, limit + 1 - len(output))):
                output.extend(chunk)
                if len(output) > limit:
                    return None
                if json_document:
                    # OpenCode on Windows may keep its standalone server alive after emitting the
                    # entire JSON reply. Reap our own job as soon as that document is complete.
                    try:
                        json.loads(output)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    return output.decode("utf-8")
            if await child.wait() == 0:
                return output.decode("utf-8", errors="replace").strip()
        return None
    finally:
        await child.shutdown(grace_s=0)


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
    if custom_argv is None and not is_provider_cli_installed(Provider.ANTIGRAVITY):
        return _missing(Provider.ANTIGRAVITY)
    adapter = AntigravityAdapter(
        cwd=work_cwd,
        argv=custom_argv,
        rpc_timeout_s=timeout_s,
    )
    try:
        if custom_argv is None:
            exe_str = resolve_agy_executable()
            cli_ver = await _cli_text([exe_str, "--version"], work_cwd, min(timeout_s, 10.0), 4096) or "unknown"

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
            status="ready" if models else "no_models",
            cli_version=cli_ver,
            executable=exe_str,
            models=models,
            reasoning_options=thought_vals,
            modes=mode_vals,
            capabilities=dict(adapter._capabilities or {}),
            error=None if models else "Antigravity session/new returned no model configOptions.",
        )
    except Exception as exc:
        return _failed_probe(Provider.ANTIGRAVITY, cli_ver, exe_str, exc)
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
    if custom_argv is None and not is_provider_cli_installed(Provider.CODEX):
        return _missing(Provider.CODEX)
    adapter = CodexAdapter(
        cwd=work_cwd,
        argv=custom_argv,
        rpc_timeout_s=timeout_s,
    )
    try:
        if custom_argv is None:
            codex_argv = resolve_codex_executable()
            exe_str = " ".join(codex_argv)
            cli_ver = await _cli_text([*codex_argv, "--version"], work_cwd, min(timeout_s, 10.0), 4096) or "unknown"

        await adapter.start()
        assert adapter._transport is not None
        entries = await adapter.list_models()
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
            status="ready" if models else "no_models",
            cli_version=cli_ver,
            executable=exe_str,
            models=tuple(models),
            reasoning_options=tuple(all_efforts),
            capabilities={},
            error=None if models else "Codex model/list returned no models.",
        )
    except Exception as exc:
        return _failed_probe(Provider.CODEX, cli_ver, exe_str, exc)
    finally:
        await adapter.close(grace_s=0.3)



def _opencode_connections(raw: str | None) -> set[str] | None:
    """Read only integration ids with credential metadata, never auth export or credential files."""
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        return None
    rows = body.get("integrations") if isinstance(body, dict) else body
    if not isinstance(rows, list):
        return None
    connected: set[str] = set()
    for item in rows:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return None
        connections = item.get("connections")
        if not isinstance(connections, list):
            return None
        if any(isinstance(c, dict) and c.get("type") == "credential" and c.get("id") for c in connections):
            connected.add(item["id"])
    return connected


async def _discover_simple(provider, cwd, *, custom_argv=None, timeout_s=22.0):
    work_cwd = Path(cwd).resolve()
    try:
        cmd = list(custom_argv) if custom_argv is not None else _command_for(provider)
    except FileNotFoundError:
        return _missing(provider)
    adapter = create_adapter(provider, cwd=work_cwd, custom_argv=custom_argv, rpc_timeout_s=timeout_s)
    async def cli_version_probe():
        if custom_argv is not None:
            return None
        try:
            return await _cli_text([*cmd, "--version"], work_cwd, min(timeout_s, 8.0), 4096)
        except (OSError, TimeoutError):
            return None
    # An ACP agentInfo.version can describe the plugin version rather than the CLI distribution.
    version_probe = asyncio.create_task(cli_version_probe())
    cli_version = "unknown"
    # A custom argv is a complete ACP command, not necessarily this CLI's command prefix.
    auth_probe = None
    if provider == Provider.OPENCODE and custom_argv is None:
        auth_probe = asyncio.create_task(_cli_text([*cmd, "auth", "list", "--format", "json", "--standalone"],
                                                  work_cwd, min(timeout_s, 8.0), json_document=True))
    try:
        data = await adapter.discover_catalog(work_cwd)
        provider_id = provider.value
        cli_version = await version_probe or data.get("version") or "unknown"
        levels = tuple(v for v in data.get("reasoning_levels") or () if v)
        raw_models = data.get("models") or []
        current = data.get("current_model") or ""
        ready_routes: set[str] = set()
        ready_models: set[str] = set()
        auth: bool | None = None
        if provider == Provider.DEEPSEEK_HARNESS:
            # DSH's fresh session/new must resolve the selected route. Its official/account
            # adapters require a credential for resolveModel(), unlike a static model list.
            route = current.partition("/")[0]
            if (route in {"deepseek-official", "deepseek-account"}
                    and any(m.get("id") == current for m in raw_models)):
                auth = True
                ready_routes.add(route)
            elif current == DSH_OPENKODO_1214:
                # DSH can echo a configured model even if it was absent from
                # listModels. Require its advertised options, not just the ID.
                if levels and any(m.get("id") == current and m.get("label")
                                  and m["label"] not in (current, current.partition("/")[2])
                                  and decode_dsh_model(m["label"]) != current
                                  for m in raw_models):
                    ready_models.add(current)
                ready_models.update(m["id"] for m in raw_models if
                                    m["id"].startswith("deepseek-official/") and m.get("confirmed_efforts"))
                if ready_models:
                    auth = True
        else:
            try:
                connected = _opencode_connections(await auth_probe) if auth_probe is not None else None
            except (TimeoutError, OSError):
                connected = None
            if connected is not None:
                ready_routes.update(connected)
                auth = bool(connected)
            if not raw_models and custom_argv is None:
                # This command lists a static catalog too. Its output never authenticates a route.
                try:
                    listing = await _cli_text([*cmd, "models", "--standalone"], work_cwd, min(4.0, timeout_s))
                except (TimeoutError, OSError):
                    listing = None
                raw_models = [{"id": line, "label": line} for line in dict.fromkeys((listing or "").splitlines())
                              if re.fullmatch(r"[\w.-]+/[\w./:@+-]{1,150}", line, flags=re.ASCII)]
        models = tuple(
            DiscoveredModelOption(id=m["id"], display_name=m.get("label") or m["id"],
                                  supported_reasoning_efforts=levels if m["id"] == current else tuple(m.get("confirmed_efforts") or ()),
                                  provider=provider_id, available=m["id"] in ready_models or m["id"].partition("/")[0] in ready_routes)
            for m in raw_models
        )
        ok = any(m.available for m in models)
        status = ("ready" if ok else "auth_required" if auth is False else "no_models" if not models
                  else "auth_unknown" if auth is None else "no_models")
        message = {"ready": None, "auth_required": "No connected account; use /connect in OpenCode.",
                   "no_models": "No models were found for a verified configured route.",
                   "auth_unknown": "Model catalog found; credentials for these routes have not been confirmed."}[status]
        return ProviderDiscoveryResult(provider_id, ok, cli_version, " ".join(cmd), models=models,
                                      reasoning_options=levels, modes=tuple(data.get("modes") or ()),
                                      status=status, authenticated=auth, error=message)
    except Exception as exc:
        cli_version = await version_probe or cli_version
        return _failed_probe(provider, cli_version, " ".join(cmd), exc)
    finally:
        pending = [version_probe] + ([auth_probe] if auth_probe is not None else [])
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await adapter.close(grace_s=0.1)


async def discover_dsh_models(cwd, *, custom_argv=None, timeout_s=22.0):
    return await _discover_simple(Provider.DEEPSEEK_HARNESS, cwd, custom_argv=custom_argv, timeout_s=timeout_s)


async def discover_opencode_models(cwd, *, custom_argv=None, timeout_s=22.0):
    return await _discover_simple(Provider.OPENCODE, cwd, custom_argv=custom_argv, timeout_s=timeout_s)


async def discover_claude_models(cwd, *, custom_argv=None, timeout_s=22.0):
    """Read CLI auth status and initialize metadata only. Never send a model prompt."""
    provider = Provider.CLAUDE_CODE
    root = Path(cwd).resolve()
    if custom_argv is None and not is_provider_cli_installed(provider):
        return _missing(provider)
    adapter = create_adapter(provider, cwd=root, custom_argv=custom_argv, rpc_timeout_s=timeout_s)
    version, exe = "unknown", ""
    try:
        cmd = adapter.command()
        exe = " ".join(cmd)
        async with asyncio.timeout(timeout_s):
            version = await _cli_text([*cmd, "--version"], root, min(timeout_s, 5), 4096) or "unknown"
            auth = await _cli_text([*cmd, "auth", "status", "--json"], root, timeout_s, json_document=True)
            status = json.loads(auth) if auth else {}
            if status.get("loggedIn") is not True:
                absent = status.get("loggedIn") is False
                return ProviderDiscoveryResult(provider.value, False, version, exe,
                    authenticated=False if absent else None, status="auth_required" if absent else "auth_unknown",
                    error="请先配置 Claude Code 登录或 API。" if absent else "无法确认 Claude Code 登录状态。")
            catalog = await adapter.discover_catalog()
            models = tuple(DiscoveredModelOption(model, model, supported_reasoning_efforts=levels,
                                                  provider=provider.value) for model, levels in catalog.items())
            return ProviderDiscoveryResult(provider.value, bool(models), version, exe, models=models,
                authenticated=True, status="ready" if models else "no_models",
                error=None if models else "Claude Code 没有返回可用的模型目录。")
    except Exception as exc:
        return _failed_probe(provider, version, exe, exc)


async def discover_provider_capabilities(
    cwd: Path | str, *, agy_argv: Sequence[str] | None = None, codex_argv: Sequence[str] | None = None,
    dsh_argv: Sequence[str] | None = None, opencode_argv: Sequence[str] | None = None,
    claude_argv: Sequence[str] | None = None,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    """Independently bounded probes. One slow CLI must not discard successful peers."""
    budget = min(timeout_s, 25.0) * 0.90
    async def probe(provider, discover, argv):
        try:
            result = await asyncio.wait_for(discover(cwd, custom_argv=argv, timeout_s=budget), budget)
        except Exception as exc:
            result = ProviderDiscoveryResult(provider.value, False, "unknown", "",
                                             status="probe_failed", error="CLI probe failed (" + type(exc).__name__ + ").")
        return provider.value, result.to_dict()
    return dict(await asyncio.gather(*(
        probe(*args) for args in (
            (Provider.ANTIGRAVITY, discover_antigravity_models, agy_argv),
            (Provider.CODEX, discover_codex_models, codex_argv),
            (Provider.DEEPSEEK_HARNESS, discover_dsh_models, dsh_argv),
            (Provider.OPENCODE, discover_opencode_models, opencode_argv),
            (Provider.CLAUDE_CODE, discover_claude_models, claude_argv),
        )
    )))

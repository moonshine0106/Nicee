"""DeepSeek Harness ACP dialect and process-owned read-only profile."""
import asyncio
import json
import os
from pathlib import Path
import tempfile

from nice.adapters.base import ModelPolicyViolationError
from nice.adapters.registry import DSH_OPENKODO_1214
from nice.adapters.simple_acp import AcpDialect, SimpleAcpAdapter, _choices
from nice.config import PermissionMode, Provider
from nice.runtime.process import resolve_dsh_executable


def decode_dsh_model(value: str) -> str:
    try:
        parts = json.loads(value)
    except (ValueError, TypeError):
        return ""
    if isinstance(parts, list) and len(parts) == 2 and all(isinstance(p, str) and p and "/" not in p for p in parts):
        return "/".join(parts)
    return ""


# Cordis plugin entry IDs in dsh's stock ACP profile, not shell commands or tool-call titles.
_DISABLED = (
    "tool-pwsh", "tool-bash", "tool-jobs", "tool-plugin-manager", "tool-working-directory",
    "tool-agent-team", "tool-subagent-control", "tool-subagent", "tool-subagent-fork",
    "tool-workflow", "tool-web", "tool-skill", "mcp-resources", "tool-todo", "tool-goal", "plan-mode", "tool-executor-ptc",
)
_READ_ONLY_PATCH = "".join(f"- id: {entry}\n  disabled: true\n" for entry in _DISABLED) + (
    "- id: tool-fs\n  config:\n    read: true\n    readImage: false\n    write: false\n    edit: false\n    applyPatch: false\n"
)
_CHILD_ENV = frozenset("""
    SYSTEMROOT COMSPEC WINDIR USERPROFILE HOMEDRIVE HOMEPATH APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES
    TEMP TMP TMPDIR PATH PATHEXT HOME LANG LC_ALL HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY
    XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME DSH_HOME DEEPSEEK_API_KEY DEEPSEEK_BASE_URL
    PYTHONUTF8 PYTHONIOENCODING
""".split())


class DeepSeekHarnessAdapter(SimpleAcpAdapter):
    dialect = AcpDialect(Provider.DEEPSEEK_HARNESS, lambda: [*resolve_dsh_executable(), "--profile", "acp"],
                         decode_dsh_model, full_config_snapshots=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._ownership = asyncio.Lock()
        self._read_only = True  # Catalog discovery and bare start() never require mutation tools.
        self._session_cwd = self._cwd
        self._profile_dir = None

    def _launch_settings(self, argv):
        if not self._read_only:
            return super()._launch_settings(argv)
        temp_root = Path(tempfile.gettempdir()).resolve()
        if any(temp_root.is_relative_to(root) for root in (self._cwd, self._session_cwd)):
            raise ModelPolicyViolationError("DSH read-only profile must live outside the workspace")
        self._profile_dir = tempfile.TemporaryDirectory(dir=temp_root, prefix="nice-dsh-readonly-")
        patch = Path(self._profile_dir.name) / "readonly.yml"
        patch.write_text(_READ_ONLY_PATCH, encoding="utf-8")
        source = self._env if self._env is not None else os.environ
        env = {key: value for key, value in source.items() if key.upper() in _CHILD_ENV}
        env["DSH_PERMISSION_MODE"] = "read-only"
        return [*argv, "--patch", str(patch)], env

    def _potential_tool_effect(self, session, tool, category):
        if session.permission_mode != PermissionMode.READ_ONLY:
            return super()._potential_tool_effect(session, tool, category)
        # Native DSH projects every tool as kind=other, title=registered name. An
        # unexpected successful tool is a provider/profile violation, not model drift.
        return not (tool.get("kind") == "other" and tool.get("toolCallId")
                    and tool.get("title") in {"read", "glob", "grep"}
                    and tool.get("name", tool["title"]) == tool["title"]
                    and category == "permissions")

    async def _new(self, cwd, *, permission_mode=PermissionMode.READ_ONLY):
        permission_mode = PermissionMode(permission_mode)
        read_only = permission_mode == PermissionMode.READ_ONLY
        self._session_cwd = Path(cwd).resolve()
        if read_only != self._read_only:
            # Handles from a process with a different permission surface are never reused.
            await self.close()
            self._read_only = read_only
        if self._profile_dir and Path(self._profile_dir.name).is_relative_to(self._session_cwd):
            raise ModelPolicyViolationError("DSH read-only profile is inside the requested workspace")
        return await super()._new(cwd, permission_mode=permission_mode)

    async def start(self):
        async with self._ownership:
            await super().start()

    async def open_session(self, **kwargs):
        async with self._ownership:
            return await super().open_session(**kwargs)

    async def discover_catalog(self, cwd):
        async with self._ownership:
            deadline = asyncio.get_running_loop().time() + self._rpc_timeout
            sid, found = await self._new(cwd)
            data = self._describe_catalog(found)
            if data["current_model"] != DSH_OPENKODO_1214 or "model" not in found:
                return data
            # Only the disposable discovery session changes selection. A listed
            # official model can lack credentials or support different efforts.
            option = found["model"]
            mapping = self._model_map(option)
            data["models"].sort(key=lambda item: item["id"] != data["current_model"])
            deadline = min(deadline - 0.5, asyncio.get_running_loop().time() + 3.0)
            for item in data["models"]:
                model = item["id"]
                if not model.startswith("deepseek-official/"):
                    continue
                try:
                    async with asyncio.timeout_at(deadline):
                        reply = await self._request("session/set_config_option", {
                            "sessionId": sid, "configId": option.key, "value": mapping[model][0],
                        })
                    actual = _choices(reply)
                except TimeoutError:
                    break
                except Exception:
                    # Failure to resolve a backup must not discard the primary.
                    continue
                if ("model" in actual and decode_dsh_model(actual["model"].current) == model
                        and model in self._model_map(actual["model"])
                        and "reasoning" in actual):
                    item["confirmed_efforts"] = [v for v in actual["reasoning"].values if v]
            return data

    async def run_turn(self, session, prompt, **kwargs):
        # A concurrent session setup may not replace the process under an in-flight prompt.
        # cancel_turn and close do not acquire this lock.
        async with self._ownership:
            return await super().run_turn(session, prompt, **kwargs)

    async def close(self, grace_s=1.0):
        directory, self._profile_dir = self._profile_dir, None
        try:
            await super().close(grace_s=grace_s)
        finally:
            if directory is not None:
                directory.cleanup()

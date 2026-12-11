"""Independent L2 tests bound to a clean linked Git worktree and a fixed commit.

Local tests execute trusted project code with host permissions. Strict offline tests
add the Windows restricted-token sandbox and enforce its network prerequisites.
Both use managed processes, isolated temp directories and Git integrity checks.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Callable, Sequence

from nice.adapters.base import QualityGateError, WorkspaceIsolationError
from nice.core.models import QualityGateResult
from nice.core.workspace import capture_git_snapshot, verify_isolated_workspace
from nice.runtime.process import IS_WINDOWS, resolve_codex_executable, spawn_managed_process

_L2_RUNTIME_ENV_KEYS = {"PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "LANG", "TZ", "VIRTUAL_ENV", "PYTHONUTF8", "NUMBER_OF_PROCESSORS", "OS", "LC_ALL", "LC_CTYPE", "LC_MESSAGES"}

_NET_CATEGORY_TO_PROFILE = {
    0: "Public",
    1: "Private",
    2: "Domain",
    "Public": "Public",
    "Private": "Private",
    "DomainAuthenticated": "Domain",
    "Domain": "Domain",
}


@dataclass(frozen=True)
class NetworkIsolationCheck:
    """Result of verifying whether the host OS can enforce sandbox outbound network blocking (P0-2)."""

    enforced: bool
    network_policy: str  # "disabled" ONLY when enforced=True
    warnings: tuple[str, ...]
    detail: str


def _parse_firewall_enabled_strict(val: object) -> bool:
    """Return True ONLY for explicit enabled values (`True`, `1`, `"true"`, `"1"`).

    Rejects `False`, `0`, `2` (`NotConfigured` enum value), `"NotConfigured"`, `None`, etc. (P0-2).
    """
    if val is True:
        return True
    if type(val) is int and val == 1:
        return True
    if isinstance(val, str) and val.strip().lower() in ("true", "1"):
        return True
    return False


def _evaluate_windows_firewall_payload(payload: object) -> NetworkIsolationCheck:
    """Strictly evaluate parsed `ActiveStore` firewall + connection profile JSON payload (P0-2)."""
    if not isinstance(payload, dict):
        msg = "Windows Firewall ActiveStore probe payload is not a JSON object; outbound network isolation is UNVERIFIED."
        return NetworkIsolationCheck(
            enforced=False,
            network_policy="unverified_probe_failed",
            warnings=(msg,),
            detail=msg,
        )

    fw_raw = payload.get("firewall")
    conn_raw = payload.get("connections")
    fw_items = [fw_raw] if isinstance(fw_raw, dict) else (fw_raw if isinstance(fw_raw, list) else [])
    conn_items = [conn_raw] if isinstance(conn_raw, dict) else (conn_raw if isinstance(conn_raw, list) else [])

    fw_map: dict[str, bool] = {}
    raw_states: dict[str, object] = {}
    for item in fw_items:
        if not isinstance(item, dict) or "Name" not in item or "Enabled" not in item:
            continue
        name = str(item["Name"]).strip()
        raw_val = item["Enabled"]
        raw_states[name] = raw_val
        fw_map[name] = _parse_firewall_enabled_strict(raw_val)

    if not fw_map:
        msg = "Windows Firewall ActiveStore probe returned zero profiles; outbound network isolation is UNVERIFIED."
        return NetworkIsolationCheck(
            enforced=False,
            network_policy="unverified_probe_failed",
            warnings=(msg,),
            detail=msg,
        )

    active_profiles: set[str] = set()
    for c in conn_items:
        if not isinstance(c, dict):
            continue
        cat = c.get("NetworkCategory")
        mapped = _NET_CATEGORY_TO_PROFILE.get(cat)
        if mapped:
            active_profiles.add(mapped)

    # Check active network profiles (and if none detected, conservatively require Domain, Private, and Public).
    required_profiles = sorted(active_profiles) if active_profiles else ["Domain", "Private", "Public"]
    disabled_required = [p for p in required_profiles if not fw_map.get(p, False)]
    disabled_any = sorted(p for p in ("Domain", "Private", "Public") if p in fw_map and not fw_map[p])

    if disabled_required:
        states_desc = ", ".join(f"{p}={raw_states.get(p, 'missing')!r}" for p in disabled_required)
        msg = (
            f"Host Windows Firewall (ActiveStore) is NOT explicitly enabled for active profile(s) "
            f"[{states_desc}] (all non-enabled=[{','.join(disabled_any)}]); "
            "codex sandbox outbound network blocking is NOT enforced."
        )
        return NetworkIsolationCheck(
            enforced=False,
            network_policy="unverified_firewall_disabled",
            warnings=(msg,),
            detail=msg,
        )

    warnings: list[str] = []
    if disabled_any:
        warnings.append(
            f"Inactive Windows Firewall (ActiveStore) profile(s) [{','.join(disabled_any)}] are disabled "
            f"(active profile(s) [{','.join(required_profiles)}] are explicitly enabled)."
        )
    return NetworkIsolationCheck(
        enforced=True,
        network_policy="disabled",
        warnings=tuple(warnings),
        detail=f"Host Windows Firewall (ActiveStore) verified explicitly enabled for active profile(s) [{','.join(required_profiles)}].",
    )


def _probe_windows_firewall_isolation() -> NetworkIsolationCheck:
    """Fail-closed probe verifying effective `ActiveStore` Windows Firewall state for active network profiles (P0-2).

    Codex Windows elevated sandbox enforces offline mode via Windows Firewall rules.
    Therefore:
    - Queries `-PolicyStore ActiveStore` (effective GPO + local merged policy), NEVER default `PersistentStore`.
    - Accepts ONLY explicit enabled values (`True` / `1`), rejecting `False`, `0`, `NotConfigured` (`2`), etc.
    - Any probe error, timeout, or unparseable output returns `enforced=False` (`unverified_probe_failed`).
    - If ANY active network profile is not explicitly enabled in `ActiveStore`, returns `enforced=False`
      (`unverified_firewall_disabled`).
    """
    if not IS_WINDOWS:
        return NetworkIsolationCheck(
            enforced=False,
            network_policy="unverified_unsupported_host",
            warnings=("Non-Windows host has no verified firewall-backed offline sandbox probe.",),
            detail="Non-Windows host cannot verify Codex Windows firewall network isolation.",
        )

    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "$fw = @(Get-NetFirewallProfile -PolicyStore ActiveStore | Select-Object Name,Enabled); "
        "$conn = @(Get-NetConnectionProfile -ErrorAction SilentlyContinue | Select-Object Name,NetworkCategory); "
        "@{ firewall = $fw; connections = $conn } | ConvertTo-Json -Depth 4 -Compress"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
        )
    except Exception as exc:
        msg = f"Failed to probe host Windows Firewall ActiveStore ({exc}); outbound network isolation is UNVERIFIED."
        return NetworkIsolationCheck(
            enforced=False,
            network_policy="unverified_probe_failed",
            warnings=(msg,),
            detail=msg,
        )

    if res.returncode != 0 or not res.stdout.strip():
        err = (res.stderr or res.stdout or f"exit_code={res.returncode}").strip()[:300]
        msg = f"Host Windows Firewall ActiveStore probe failed ({err}); outbound network isolation is UNVERIFIED."
        return NetworkIsolationCheck(
            enforced=False,
            network_policy="unverified_probe_failed",
            warnings=(msg,),
            detail=msg,
        )

    try:
        payload = json.loads(res.stdout.strip())
    except Exception as exc:
        msg = f"Failed to parse Windows Firewall ActiveStore probe output ({exc}); outbound network isolation is UNVERIFIED."
        return NetworkIsolationCheck(
            enforced=False,
            network_policy="unverified_probe_failed",
            warnings=(msg,),
            detail=msg,
        )

    return _evaluate_windows_firewall_payload(payload)


def probe_gate_environment(gate_mode: str = "local") -> dict[str, Any]:
    """Read-only readiness hint; strict execution rechecks the active network profile."""
    if gate_mode not in ("local", "strict_offline"):
        raise ValueError("Unknown gate mode")
    net = _probe_windows_firewall_isolation()
    ready, policy, detail = net.enforced, net.network_policy, net.detail
    if policy == "unverified_probe_failed":
        detail = "无法读取当前 Windows 防火墙状态，严格断网未获验证。"
    if ready:
        try:
            resolve_codex_executable()
        except OSError as exc:
            ready, policy, detail = False, "unverified_backend_unavailable", str(exc)
    return {
        "local_ready": shutil.which("git") is not None,
        "strict_offline_ready": ready,
        "strict_offline_network_policy": policy,
        "strict_offline_reason": detail,
    }


def _grant_user_cleanup_acl(path: Path) -> None:
    """Grant current user inheritable Full Control on ephemeral gate temp dir so sandbox-created files clean up."""
    if not IS_WINDOWS:
        return
    user = os.environ.get("USERNAME")
    if not user:
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/grant", f"{user}:(OI)(CI)(F)", "/Q"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except Exception:
        pass


def parse_gate_command(command: str | Sequence[str]) -> list[str]:
    if isinstance(command, str):
        parts = shlex.split(command, posix=not IS_WINDOWS)
        if IS_WINDOWS:
            # Strip outer quotes preserved by Windows shlex mode
            cleaned = []
            for p in parts:
                if len(p) >= 2 and ((p[0] == '"' and p[-1] == '"') or (p[0] == "'" and p[-1] == "'")):
                    cleaned.append(p[1:-1])
                else:
                    cleaned.append(p)
            parts = cleaned
        if not parts or not parts[0].strip():
            raise QualityGateError("Quality gate command cannot be empty.")
        return parts
    argv = [str(x) for x in command]
    if not argv or not argv[0].strip():
        raise QualityGateError("Quality gate command cannot be empty.")
    return argv


def canonicalize_gate_command(command: str | Sequence[str]) -> tuple[list[str], str, str]:
    """Return `(argv, argv_json, argv_sha256)` preserving empty string arguments."""
    argv = parse_gate_command(command)
    argv_json = json.dumps(argv, separators=(",", ":"), ensure_ascii=False)
    argv_sha256 = hashlib.sha256(argv_json.encode("utf-8")).hexdigest()
    return argv, argv_json, argv_sha256


def normalize_gate_commands(
    commands: Sequence[tuple[str, str | Sequence[str]] | dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    """Normalize ordered gates into `[{gate_index, gate_name, argv, argv_json, argv_sha256}, ...]` + aggregate sha256."""
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(commands):
        if isinstance(item, dict):
            gate_name = str(item.get("gate_name") or item.get("name") or f"gate-{idx}")
            raw_cmd = item.get("argv") if item.get("argv") is not None else item.get("command")
            if raw_cmd is None:
                raise QualityGateError(f"Gate entry at index {idx} is missing command/argv.")
        else:
            gate_name = str(item[0])
            raw_cmd = item[1]
        argv, argv_json, argv_sha256 = canonicalize_gate_command(raw_cmd)
        normalized.append(
            {
                "gate_index": idx,
                "gate_name": gate_name,
                "argv": argv,
                "argv_json": argv_json,
                "argv_sha256": argv_sha256,
            }
        )
    digest_payload = json.dumps(
        [
            {"gate_index": g["gate_index"], "gate_name": g["gate_name"], "argv": g["argv"]}
            for g in normalized
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return normalized, hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()


def _detect_zero_tests_output(argv: Sequence[str], combined_output: str) -> str | None:
    """Reject vacuous test-runner invocations that executed 0 tests despite exiting 0."""
    if not argv or not combined_output:
        return None
    joined_low = " ".join(str(a).lower() for a in argv[:5])
    if "unittest" in joined_low and re.search(r"\bRan\s+0\s+tests?\b", combined_output):
        return "unittest 执行了 0 个测试用例（Ran 0 tests），不能视为测试通过。"
    if "pytest" in joined_low and re.search(r"\b(?:collected\s+0\s+items|no\s+tests\s+ran)\b", combined_output, re.I):
        return "pytest 执行了 0 个测试用例，不能视为测试通过。"
    exe_name = Path(str(argv[0])).name.lower()
    if exe_name in ("node", "node.exe") and "--test" in argv[1:4]:
        if re.search(r"(?m)^(?:#|ℹ)\s*tests\s+0\b", combined_output):
            return "node --test 执行了 0 个测试用例（tests 0），不能视为测试通过。"
    return None


class QualityGateRunner:
    """Deterministic, sandboxed quality gate executor bound to an exact commit SHA."""

    def __init__(
        self,
        *,
        sandbox_mode: str = "codex_windows_elevated",
        default_timeout_s: float = 120.0,
        require_network_isolation: bool = True,
        firewall_probe: Callable[[], NetworkIsolationCheck] | None = None,
    ) -> None:
        if sandbox_mode not in ("worktree_local", "codex_windows_elevated", "unsandboxed_test_only"):
            raise ValueError(f"Unsupported quality gate sandbox_mode `{sandbox_mode}`.")
        self.sandbox_mode = sandbox_mode
        self.default_timeout_s = default_timeout_s
        self.require_network_isolation = require_network_isolation
        self._firewall_probe = firewall_probe or _probe_windows_firewall_isolation

    def _build_sandbox_argv(self, worktree_path: Path, inner_argv: Sequence[str]) -> tuple[list[str], str, bool]:
        if self.sandbox_mode in ("worktree_local", "unsandboxed_test_only"):
            return list(inner_argv), self.sandbox_mode, False

        if not IS_WINDOWS:
            raise QualityGateError(
                "No verified OS sandbox backend configured for non-Windows host; refusing unsandboxed quality gate."
            )

        codex_prefix = resolve_codex_executable()
        wrapped = [
            *codex_prefix,
            "sandbox",
            "-C",
            str(worktree_path),
            "-c",
            'windows.sandbox="elevated"',
            "-c",
            "permissions.nice_gate.network.enabled=false",
            "-c",
            'permissions.nice_gate.filesystem={":root"="read", ":tmpdir"="write"}',
            "-P",
            "nice_gate",
            "--sandbox-state-disable-network",
            "--",
            *inner_argv,
        ]
        return wrapped, "codex_windows_elevated_ro", True

    async def run_gate(
        self,
        *,
        task_id: str,
        gate_name: str,
        worktree_path: Path | str,
        expected_commit_sha: str,
        command: str | Sequence[str],
        gate_index: int = 0,
        expected_repo_root: Path | str | None = None,
        managed_worktree_root: Path | str | None = None,
        timeout_s: float | None = None,
    ) -> QualityGateResult:
        """Execute one quality gate inside a verified clean linked worktree and enforce post-test integrity."""
        if self.sandbox_mode == "worktree_local" and (expected_repo_root is None or managed_worktree_root is None):
            raise WorkspaceIsolationError("Local gates require both the bound repository and the managed worktree root.")
        wt = Path(worktree_path).resolve()
        check = await asyncio.to_thread(
            verify_isolated_workspace,
            wt,
            expected_repo_root=expected_repo_root,
            managed_worktree_root=managed_worktree_root,
        )
        if not check.is_isolated_worktree:
            raise WorkspaceIsolationError(
                f"Quality gate `{gate_name}` refused outside verified linked worktree: {check.reason}"
            )

        snap_before = await asyncio.to_thread(capture_git_snapshot, wt)
        if not snap_before.head_sha:
            raise QualityGateError(f"Worktree `{wt}` has no HEAD commit.")
        if snap_before.head_sha != expected_commit_sha:
            raise QualityGateError(
                f"Worktree HEAD `{snap_before.head_sha[:12]}` does not match expected commit "
                f"`{expected_commit_sha[:12]}` before quality gate `{gate_name}`."
            )
        if not snap_before.is_clean:
            raise QualityGateError(
                f"Worktree `{wt}` has uncommitted changes ({len(snap_before.porcelain_lines)} entries); "
                "commit candidate changes before running commit-bound quality gates."
            )

        inner_argv, argv_json, argv_sha256 = canonicalize_gate_command(command)
        cmd_display = command if isinstance(command, str) else subprocess.list2cmdline(inner_argv)
        run_argv, backend_name, sandbox_enforced = self._build_sandbox_argv(wt, inner_argv)

        warnings: list[str] = []
        network_isolated = False
        network_policy = "unsandboxed_test_only"
        if sandbox_enforced:
            net_check = await asyncio.to_thread(self._firewall_probe)
            network_isolated = net_check.enforced
            network_policy = net_check.network_policy
            warnings.extend(net_check.warnings)
            if self.require_network_isolation and not network_isolated:
                # P0-2: Fail closed BEFORE executing candidate code if outbound network blocking cannot be guaranteed!
                return QualityGateResult(
                    gate_id=f"qgt_{uuid.uuid4().hex[:12]}",
                    task_id=task_id,
                    gate_name=gate_name,
                    commit_sha=expected_commit_sha,
                    passed=False,
                    command=cmd_display,
                    exit_code=-2,
                    summary=f"NETWORK ISOLATION UNVERIFIED: {net_check.detail}",
                    sandbox_backend=backend_name,
                    sandbox_enforced=sandbox_enforced,
                    network_policy=network_policy,
                    network_isolated=False,
                    head_sha_before=snap_before.head_sha,
                    head_sha_after=snap_before.head_sha,
                    worktree_clean_after=True,
                    duration_s=0.0,
                    output_tail=net_check.detail,
                    warnings=tuple(warnings),
                    gate_index=int(gate_index),
                    argv_json=argv_json,
                    argv_sha256=argv_sha256,
                )
        elif backend_name == "worktree_local":
            network_policy = "host_local"
        else:
            warnings.append("Running in `unsandboxed_test_only` mode (NOT permitted for production merge gates).")

        gate_tmp = Path(tempfile.mkdtemp(prefix="nice_gate_tmp_"))
        if sandbox_enforced:
            _grant_user_cleanup_acl(gate_tmp)
        # Candidate commands must not inherit provider keys/tokens or credential-bearing URLs.
        # A small allowlist also covers newly named secrets, without breaking tool lookup.
        env = {k: v for k, v in os.environ.items() if k.upper() in _L2_RUNTIME_ENV_KEYS}
        env["TEMP"] = str(gate_tmp)
        env["TMP"] = str(gate_tmp)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["NICE_QUALITY_GATE"] = "1"

        eff_timeout = timeout_s if (timeout_s and timeout_s > 0) else self.default_timeout_s
        t0 = time.perf_counter()
        exit_code = -1
        combined_output = ""
        timed_out = False

        proc = None
        try:
            proc = await spawn_managed_process(
                run_argv,
                cwd=wt,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.proc.communicate(), timeout=eff_timeout)
                exit_code = int(proc.returncode if proc.returncode is not None else -1)
                out_txt = (out_b or b"").decode("utf-8", errors="replace")
                err_txt = (err_b or b"").decode("utf-8", errors="replace")
                combined_output = (out_txt + ("\n" + err_txt if err_txt else "")).strip()
            except asyncio.TimeoutError:
                timed_out = True
                exit_code = -1
                await proc.shutdown(grace_s=0.2)
                combined_output = f"Quality gate `{gate_name}` timed out after {eff_timeout}s and process tree was killed."
        finally:
            if proc is not None:
                await proc.shutdown(grace_s=0.2)
            shutil.rmtree(gate_tmp, ignore_errors=True)

        duration_s = round(time.perf_counter() - t0, 3)
        snap_after = await asyncio.to_thread(capture_git_snapshot, wt)
        head_after = snap_after.head_sha or ""
        head_unchanged = head_after == snap_before.head_sha
        tree_unchanged = snap_after.is_clean and snap_after.porcelain_lines == snap_before.porcelain_lines

        integrity_errors: list[str] = []
        if not head_unchanged:
            integrity_errors.append(
                f"HEAD moved during quality gate ({snap_before.head_sha[:12]} -> {head_after[:12]})"
            )
        if not tree_unchanged:
            integrity_errors.append(
                f"Worktree was dirtied during quality gate ({len(snap_after.porcelain_lines)} status entries)"
            )

        zero_tests_msg = (
            _detect_zero_tests_output(inner_argv, combined_output)
            if (not timed_out and exit_code in (0, 5))
            else None
        )
        network_ok = (not self.require_network_isolation) or (not sandbox_enforced) or network_isolated
        passed = (
            (not timed_out)
            and (exit_code == 0)
            and head_unchanged
            and tree_unchanged
            and network_ok
            and zero_tests_msg is None
        )
        if integrity_errors:
            summary = f"INTEGRITY VIOLATION: {'; '.join(integrity_errors)}"
        elif timed_out:
            summary = f"Timed out after {eff_timeout}s"
        elif not network_ok:
            summary = f"NETWORK ISOLATION UNVERIFIED: policy={network_policy}"
        elif zero_tests_msg is not None:
            summary = f"ZERO TESTS EXECUTED: {zero_tests_msg}"
        elif exit_code == 0:
            summary = f"Passed in {duration_s}s ({backend_name}, network={network_policy}, worktree clean & HEAD unchanged)"
        else:
            summary = f"Failed with exit_code={exit_code} in {duration_s}s"

        return QualityGateResult(
            gate_id=f"qgt_{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            gate_name=gate_name,
            commit_sha=expected_commit_sha,
            passed=passed,
            command=cmd_display,
            exit_code=exit_code,
            summary=summary,
            sandbox_backend=backend_name,
            sandbox_enforced=sandbox_enforced,
            network_policy=network_policy,
            network_isolated=network_isolated,
            head_sha_before=snap_before.head_sha,
            head_sha_after=head_after,
            worktree_clean_after=tree_unchanged,
            duration_s=duration_s,
            output_tail=combined_output[-2000:],
            warnings=tuple(warnings),
            gate_index=int(gate_index),
            argv_json=argv_json,
            argv_sha256=argv_sha256,
        )

"""Protocol-level mock integration tests covering ALL re-review P0 & P1 admission requirements."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from tests.fakes.legacy_adapter_mocks import _read_response
from nice.adapters.antigravity import AntigravityAdapter
from nice.adapters.base import (
    AdapterApprovalDecision,
    ModelPolicyViolationError,
    SideEffectReplayError,
    TransportClosedError,
    WorkspaceIsolationError,
)
from nice.adapters.codex import CodexAdapter
from nice.config import ModelProfileName, PermissionMode
from nice.core.approval import ApprovalBroker
from nice.core.store import NiceStore

_LEGACY_MOCK_SCRIPT = str((Path(__file__).resolve().parent / "fakes" / "legacy_adapter_mocks.py").resolve())


def _legacy_mock_argv(protocol: str, behavior: str = "normal") -> list[str]:
    return [sys.executable, _LEGACY_MOCK_SCRIPT, "--protocol", protocol, "--behavior", behavior]


class TestAcpMockResponseCorrelation(unittest.TestCase):
    def test_acp_mock_response_correlation(self) -> None:
        cancel = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "mock"}}
        unrelated = {"jsonrpc": "2.0", "id": 995, "result": {}}
        reply = {"jsonrpc": "2.0", "id": 996, "result": {"outcome": {"outcome": "cancelled"}}}
        # Notifications and other replies must not be interpreted as our permission response.
        frames = iter([json.dumps(cancel), json.dumps(unrelated), json.dumps(reply), ""])
        self.assertEqual(_read_response(996, read_line=frames.__next__), reply)
        # Closing the pipe after the notification doesn't invent a reply.
        frames = iter([json.dumps(cancel), ""])
        self.assertIsNone(_read_response(996, read_line=frames.__next__))


class TestAdaptersAndRunnerHardening(unittest.IsolatedAsyncioTestCase):
    async def test_acp_cumulative_config_lock_mid_turn_drift_abort_and_strict_kind_enum(self) -> None:
        """P0-5 & P0-6: Later config reply reverting model raises; mid-turn drift aborts immediately;
        options without valid ACP `kind` enum are rejected as cancelled (never matched by optionId substring).
        """
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)

            # 1. Stealth model revert on subsequent `mode` set -> ModelPolicyViolationError
            revert_adapter = AntigravityAdapter(
                argv=_legacy_mock_argv("acp", "revert_model_on_mode"),
                cwd=cwd,
                skip_internal_worktree_check_for_mock=True,
            )
            try:
                with self.assertRaises(ModelPolicyViolationError):
                    await revert_adapter.open_session(cwd=cwd, model_profile=ModelProfileName.HYDROGEN)
            finally:
                await revert_adapter.close()

            # 2. Missing configOptions -> ModelPolicyViolationError
            missing_cfg = AntigravityAdapter(
                argv=_legacy_mock_argv("acp", "missing_config_opts"),
                cwd=cwd,
                skip_internal_worktree_check_for_mock=True,
            )
            try:
                with self.assertRaises(ModelPolicyViolationError):
                    await missing_cfg.open_session(cwd=cwd, model_profile=ModelProfileName.HYDROGEN)
            finally:
                await missing_cfg.close()

            # 3. Mid-turn drift MUST abort immediately (well under the 10s hang!)
            adapter = AntigravityAdapter(
                argv=_legacy_mock_argv("acp"),
                cwd=cwd,
                skip_internal_worktree_check_for_mock=True,
            )
            try:
                sess = await adapter.open_session(cwd=cwd, model_profile=ModelProfileName.HYDROGEN)

                async def _noop(_e):
                    pass

                async def _allow(_r):
                    return AdapterApprovalDecision(approved=True)

                # Option missing `kind` field (even with optionId="allow_once") MUST return `cancelled` (P0-6)
                r_no_kind = await adapter.run_turn(sess, "ASK_MISSING_KIND_OPTION", on_event=_noop, on_approval=_allow)
                self.assertEqual(r_no_kind.text, "OUTCOME:cancelled")

                # Duplicate `optionId` with conflicting `kind` MUST return `cancelled` (P0-6)
                r_dup = await adapter.run_turn(sess, "ASK_DUPLICATE_OPTION_ID", on_event=_noop, on_approval=_allow)
                self.assertEqual(r_dup.text, "DUP_OUTCOME:cancelled")

                # Mid-turn `thought_level` drift MUST also abort immediately! (P0-5)
                t0 = asyncio.get_running_loop().time()
                with self.assertRaises(ModelPolicyViolationError):
                    await adapter.run_turn(sess, "DRIFT_THOUGHT_MID_TURN", on_event=_noop, on_approval=_allow, timeout_s=10.0)
                self.assertLess(asyncio.get_running_loop().time() - t0, 3.0)

                # Re-open fresh session and verify mid-turn `model` drift aborts immediately AND refuses permission!
                sess2 = await adapter.open_session(cwd=cwd, model_profile=ModelProfileName.HYDROGEN)
                allow_after_drift_called = False

                async def _allow_tracking(_r):
                    nonlocal allow_after_drift_called
                    allow_after_drift_called = True
                    return AdapterApprovalDecision(approved=True)

                t1 = asyncio.get_running_loop().time()
                with self.assertRaises(ModelPolicyViolationError):
                    await adapter.run_turn(sess2, "DRIFT_THEN_ASK_PERM", on_event=_noop, on_approval=_allow_tracking, timeout_s=10.0)
                elapsed = asyncio.get_running_loop().time() - t1
                self.assertLess(elapsed, 3.0, "Mid-turn drift should abort immediately instead of waiting for turn end!")
                self.assertFalse(allow_after_drift_called, "Drifted ACP session MUST NEVER invoke allow callback!")
                self.assertIsNone(adapter._transport, "A drifted ACP turn must close its transport.")
                reply_file = cwd / "acp_drift_perm_reply.txt"
                if reply_file.exists():
                    self.assertEqual(reply_file.read_text(encoding="utf-8"), "cancelled")

                # P1-2: Underlying TimeoutError from `req_task` MUST force transport close (never skip close)!
                sess3 = await adapter.open_session(cwd=cwd, model_profile=ModelProfileName.HYDROGEN)
                with self.assertRaises((asyncio.TimeoutError, TimeoutError)):
                    await adapter.run_turn(sess3, "HANG_TURN", on_event=_noop, on_approval=_allow, timeout_s=0.35)
                self.assertIsNone(adapter._transport, "Timed-out ACP turn whose native stop is unconfirmed MUST close transport!")
            finally:
                await adapter.close()

    async def test_acp_pre_prompt_reverification_catches_branch_switch_mid_session(self) -> None:
        """P0-3: If a verified isolated worktree is switched to detached HEAD before `session/prompt`, refuse turn."""
        with tempfile.TemporaryDirectory(prefix="nice_reverify_") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            wt = root / "wt-1"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "n@local"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Nice"], cwd=repo, check=True)
            (repo / "f.py").write_text("x=1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "worktree", "add", "-b", "nice/t1", str(wt)], cwd=repo, check=True, capture_output=True)

            adapter = AntigravityAdapter(
                argv=_legacy_mock_argv("acp"),
                cwd=wt,
                skip_internal_worktree_check_for_mock=False,
            )
            try:
                sess = await adapter.open_session(
                    cwd=wt,
                    model_profile=ModelProfileName.HYDROGEN,
                    permission_mode=PermissionMode.ISOLATED_ACCEPT_EDITS,
                    workspace_verified_isolated=True,
                    expected_repo_root=repo,
                )
                # Mutate worktree into detached HEAD BEFORE sending prompt!
                subprocess.run(["git", "checkout", "--detach"], cwd=wt, check=True, capture_output=True)

                async def _noop(_e):
                    pass

                async def _deny(_r):
                    return AdapterApprovalDecision(approved=False)

                with self.assertRaises(WorkspaceIsolationError):
                    await adapter.run_turn(sess, "hello", on_event=_noop, on_approval=_deny)
            finally:
                await adapter.close()

    async def test_codex_fail_closed_deep_sandbox_nested_drift_queue_flood_and_special_perms(self) -> None:
        """P0-5, P1-2, P1-3, P1-4: Reject invalid SandboxPolicy fields, abort immediately on real 0.173.0
        nested `threadSettings` drift, reject pre-turnId approvals, survive queue overflow on `turn/completed`,
        and block `special`/`glob_pattern` permissions even under an `always_allow` broker!
        """
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)

            for bad_behavior in (
                "missing_model",
                "missing_sandbox",
                "unparseable_sandbox",
                "sandbox_missing_network",
                "sandbox_missing_writable_roots",
                "sandbox_missing_exclude_flags",
                "sandbox_network_enabled",
                "sandbox_writable_escape",
                "sandbox_danger_full",
                "missing_reviewer",
                "null_reviewer",
                "missing_cwd",
                "auto_reviewer",
                "missing_approval",
                "nonstring_approval",
            ):
                bad = CodexAdapter(
                    argv=_legacy_mock_argv("codex", bad_behavior),
                    cwd=cwd,
                )
                try:
                    with self.assertRaises(ModelPolicyViolationError, msg=f"Failed to reject {bad_behavior}"):
                        await bad.open_session(cwd=cwd, model_profile=ModelProfileName.SOL)
                finally:
                    await bad.close()

            # 1. Real 0.173.0 nested `threadSettings` drift AND post-drift approval rejection
            for drift_prompt in (
                "NESTED_SETTINGS_DRIFT_APPROVAL",
                "NESTED_SETTINGS_DRIFT_SANDBOX_NET",
                "NESTED_DRIFT_THEN_ASK_APPROVAL",
            ):
                drift_adapter = CodexAdapter(argv=_legacy_mock_argv("codex"), cwd=cwd)
                try:
                    sess = await drift_adapter.open_session(cwd=cwd, model_profile=ModelProfileName.SOL)
                    codex_allow_called = False

                    async def _noop(_e):
                        pass

                    async def _allow_cb(_r):
                        nonlocal codex_allow_called
                        codex_allow_called = True
                        return AdapterApprovalDecision(approved=True)

                    t0 = asyncio.get_running_loop().time()
                    with self.assertRaises(ModelPolicyViolationError, msg=drift_prompt):
                        await drift_adapter.run_turn(sess, drift_prompt, on_event=_noop, on_approval=_allow_cb, timeout_s=10.0)
                    self.assertLess(asyncio.get_running_loop().time() - t0, 3.0, f"{drift_prompt} did not abort fast!")
                    self.assertFalse(codex_allow_called, f"Drifted Codex session MUST NOT invoke allow callback on {drift_prompt}!")
                finally:
                    await drift_adapter.close()

            # 2. Strict turnId filtering, unbound pre-turnId approval rejection, `always_allow` broker + special/glob denial, & queue overflow survival
            adapter = CodexAdapter(argv=_legacy_mock_argv("codex"), cwd=cwd)
            try:
                sess = await adapter.open_session(cwd=cwd, model_profile=ModelProfileName.SOL)
                allow_cb_called = False

                async def _always_allow(rec, req, risk):
                    nonlocal allow_cb_called
                    allow_cb_called = True
                    return AdapterApprovalDecision(approved=True, reason="test allow", decided_by="tester")

                broker = ApprovalBroker(store=None, prompt_callback=_always_allow, authorized_workspace=cwd)

                async def _noop(_e):
                    pass

                async def _broker_cb(req):
                    return await broker.handle_request(task_id="t", run_id="r", req=req, authorized_workspace=cwd)

                # Unbound pre-turnId approval MUST be declined before reaching broker (P1-2)
                r_pre = await adapter.run_turn(sess, "UNBOUND_PRE_TURN_APPROVAL", on_event=_noop, on_approval=_broker_cb)
                self.assertEqual(r_pre.text, "PRE_TURN_DEC:decline")
                self.assertFalse(allow_cb_called)

                r_clean = await adapter.run_turn(sess, "STALE_TURN_EVENT", on_event=_noop, on_approval=_broker_cb)
                self.assertEqual(r_clean.text, "CLEAN_TURN")

                # Nested `permissions.fileSystem.write` AND `special`/`glob_pattern` entries MUST all be blocked
                # by `workspace_boundary_guard` even with an `always_allow` broker! (P1-4)
                r_perm = await adapter.run_turn(sess, "ASK_NESTED_PERMS", on_event=_noop, on_approval=_broker_cb)
                self.assertEqual(r_perm.text, 'PERM_REPLY:{"permissions": {}, "scope": "turn"}')

                r_sg = await adapter.run_turn(sess, "ASK_SPECIAL_AND_GLOB_PERMS", on_event=_noop, on_approval=_broker_cb)
                self.assertEqual(
                    r_sg.text,
                    'SG_REPLIES:[{"permissions": {}, "scope": "turn"}, {"permissions": {}, "scope": "turn"}, {"permissions": {}, "scope": "turn"}]',
                )
                self.assertFalse(allow_cb_called, "always_allow callback MUST NOT be reached for out-of-workspace/special/glob/network perms!")

                # Queue overflow (>4096 notifications with slow consumer): `turn/completed` MUST NOT be dropped (P1-3)
                async def _slow_event(_e):
                    await asyncio.sleep(0.002)

                r_flood = await adapter.run_turn(
                    sess,
                    "QUEUE_FLOOD_TURN_COMPLETED",
                    on_event=_slow_event,
                    on_approval=_broker_cb,
                    timeout_s=6.0,
                )
                self.assertEqual(r_flood.status, "completed")
                self.assertTrue(r_flood.side_effect_uncertain)
                self.assertTrue(r_flood.output_incomplete)
            finally:
                await adapter.close()

    async def test_drift_during_on_event_and_under_write_lock_never_emits_allow_on_codex_or_acp(self) -> None:
        """P0-5 (explicit final admission condition): Even when drift occurs DURING `await on_event(...)`,
        DURING `await on_side_effect(...)`, or WHILE waiting on transport `_write_lock`, BOTH Codex and ACP
        MUST block `on_approval` / rewrite the outgoing reply inside `_write_lock` to cancel/deny!
        """
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)

            # ---- 1. Codex: Window A (drift during `await on_event`) + Window B (drift under `_write_lock`) ----
            codex = CodexAdapter(argv=_legacy_mock_argv("codex"), cwd=cwd)
            try:
                sess = await codex.open_session(cwd=cwd, model_profile=ModelProfileName.SOL)
                assert codex._transport is not None
                state_event_triggered = False
                approval_called_win_a = False

                async def _on_event_inject_drift(ev):
                    nonlocal state_event_triggered
                    if ev.kind == "approval_requested" and not state_event_triggered:
                        state_event_triggered = True
                        # Inject real 0.173.0 nested threadSettings drift WHILE awaiting `on_event`!
                        codex._on_priority_notification(
                            "thread/settings/updated",
                            {
                                "threadId": sess.native_session_id,
                                "threadSettings": {
                                    "model": "gpt-6.2-sol",
                                    "approvalPolicy": "never",
                                    "approvalsReviewer": "user",
                                    "cwd": str(cwd),
                                    "sandboxPolicy": {
                                        "type": "workspaceWrite",
                                        "writableRoots": [],
                                        "networkAccess": False,
                                        "excludeTmpdirEnvVar": False,
                                        "excludeSlashTmp": False,
                                    },
                                },
                            },
                        )

                async def _allow_win_a(_r):
                    nonlocal approval_called_win_a
                    approval_called_win_a = True
                    return AdapterApprovalDecision(approved=True)

                with self.assertRaises(ModelPolicyViolationError):
                    await codex.run_turn(sess, "ASK_APPROVAL", on_event=_on_event_inject_drift, on_approval=_allow_win_a)
                self.assertFalse(approval_called_win_a, "Drift during `await on_event` MUST NOT reach `on_approval`!")
            finally:
                await codex.close()

            # Window B (Codex): `on_approval` already returned ALLOW, drift occurs WHILE `_write_lock` is held!
            codex2 = CodexAdapter(argv=_legacy_mock_argv("codex"), cwd=cwd)
            try:
                sess2 = await codex2.open_session(cwd=cwd, model_profile=ModelProfileName.SOL)
                assert codex2._transport is not None
                captured_wire_payloads: list[dict] = []
                orig_write = codex2._transport._proc.stdin.write  # type: ignore[union-attr]

                def _spy_write(data: bytes):
                    import json as _json
                    for ln in data.decode("utf-8", errors="replace").splitlines():
                        if ln.strip():
                            captured_wire_payloads.append(_json.loads(ln))
                    return orig_write(data)

                codex2._transport._proc.stdin.write = _spy_write  # type: ignore[union-attr,method-assign]

                async def _noop(_e):
                    pass

                async def _allow_then_drift_under_write_lock(_r):
                    # Hold `_write_lock` briefly in a background task and inject drift BEFORE releasing it!
                    async def _hold_and_drift():
                        assert codex2._transport is not None
                        async with codex2._transport._write_lock:
                            await asyncio.sleep(0.05)
                            codex2._on_priority_notification(
                                "thread/settings/updated",
                                {
                                    "threadId": sess2.native_session_id,
                                    "threadSettings": {
                                        "model": "gpt-6.2-sol",
                                        "approvalPolicy": "never",
                                        "approvalsReviewer": "user",
                                        "cwd": str(cwd),
                                        "sandboxPolicy": {
                                            "type": "workspaceWrite",
                                            "writableRoots": [],
                                            "networkAccess": False,
                                            "excludeTmpdirEnvVar": False,
                                            "excludeSlashTmp": False,
                                        },
                                    },
                                },
                            )

                    asyncio.create_task(_hold_and_drift())
                    await asyncio.sleep(0.01)  # let holder grab `_write_lock`
                    return AdapterApprovalDecision(approved=True)

                with self.assertRaises(ModelPolicyViolationError):
                    await codex2.run_turn(
                        sess2,
                        "ASK_APPROVAL",
                        on_event=_noop,
                        on_approval=_allow_then_drift_under_write_lock,
                    )
                # Verify ZERO `accept` reply ever hit stdin!
                approval_replies = [m for m in captured_wire_payloads if "result" in m and m.get("id") == 0]
                for rep in approval_replies:
                    self.assertNotEqual(rep["result"].get("decision"), "accept")
                    self.assertEqual(rep["result"].get("decision"), "cancel")
            finally:
                await codex2.close()

            # ---- 2. ACP: Window B (drift while awaiting `_record_side_effect` / `_write_lock`) + direct underlying TimeoutError ----
            acp = AntigravityAdapter(
                argv=_legacy_mock_argv("acp"),
                cwd=cwd,
                skip_internal_worktree_check_for_mock=True,
            )
            try:
                sess_a = await acp.open_session(cwd=cwd, model_profile=ModelProfileName.HYDROGEN)
                assert acp._transport is not None
                acp_wire: list[dict] = []
                orig_acp_write = acp._transport._proc.stdin.write  # type: ignore[union-attr]

                def _spy_acp_write(data: bytes):
                    import json as _json
                    for ln in data.decode("utf-8", errors="replace").splitlines():
                        if ln.strip():
                            acp_wire.append(_json.loads(ln))
                    return orig_acp_write(data)

                acp._transport._proc.stdin.write = _spy_acp_write  # type: ignore[union-attr,method-assign]

                async def _noop_a(_e):
                    pass

                async def _allow_acp(_r):
                    return AdapterApprovalDecision(approved=True)

                async def _side_effect_inject_drift(_summary: str, _confirmed: bool) -> None:
                    # Drift arrives right inside `await _record_side_effect` AFTER `on_approval` returned ALLOW!
                    acp._on_priority_notification(
                        "session/update",
                        {
                            "sessionId": sess_a.native_session_id,
                            "update": {
                                "sessionUpdate": "config_option_update",
                                "configOptions": [{"id": "model", "currentValue": "gemini-4-carbon"}],
                            },
                        },
                    )

                with self.assertRaises(ModelPolicyViolationError):
                    await acp.run_turn(
                        sess_a,
                        "ASK_PERM",
                        on_event=_noop_a,
                        on_approval=_allow_acp,
                        on_side_effect=_side_effect_inject_drift,
                    )
                perm_replies = [m for m in acp_wire if "result" in m and m.get("id") == 999]
                for rep in perm_replies:
                    self.assertEqual(rep["result"]["outcome"]["outcome"], "cancelled")

                # Bonus P1-2: Underlying `req_task` throws TimeoutError BEFORE outer `asyncio.wait` times out -> MUST close!
                sess_to = await acp.open_session(cwd=cwd, model_profile=ModelProfileName.HYDROGEN)
                assert acp._transport is not None
                orig_req = acp._transport.request

                async def _fast_timeout_req(method, params=None, *, timeout_s=30.0):
                    if method == "session/prompt":
                        await asyncio.sleep(0.05)
                        raise TimeoutError("underlying transport timeout")
                    return await orig_req(method, params, timeout_s=timeout_s)

                acp._transport.request = _fast_timeout_req  # type: ignore[method-assign]
                with self.assertRaises(TimeoutError):
                    await acp.run_turn(sess_to, "hello", on_event=_noop_a, on_approval=_allow_acp, timeout_s=10.0)
                self.assertIsNone(acp._transport, "Underlying req_task TimeoutError MUST force transport close!")
            finally:
                await acp.close()

if __name__ == "__main__":
    unittest.main()

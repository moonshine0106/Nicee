import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from nice.adapters.base import AdapterApprovalDecision, ModelPolicyViolationError
from nice.adapters.deepseek_harness import DeepSeekHarnessAdapter
from nice.adapters.opencode import OpenCodeAdapter
from nice.adapters.simple_acp import _choices, _permission_option
from nice.config import ModelProfileName, PermissionMode, Provider
from nice.core.models import StagePolicySpec
from nice.runtime.process import resolve_dsh_executable

FIXTURE = Path(__file__).parent / "fakes" / "fake_simple_acp.py"


class SimpleAcpIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cwd = Path(self.temp.name)
        isolation = patch.dict("os.environ", {"NICE_ALLOW_LIVE_MODELS": "0"})
        isolation.start()
        self.addCleanup(isolation.stop)
        self.approvals = []
        self.events = []

    async def adapter(self, dialect):
        cls = DeepSeekHarnessAdapter if dialect == "dsh" else OpenCodeAdapter
        a = cls(argv=[sys.executable, str(FIXTURE.resolve()), dialect], cwd=self.cwd)
        self.addAsyncCleanup(a.close)
        return a

    async def open(self, a, model, **kwargs):
        return await a.open_session(cwd=self.cwd, model_profile=ModelProfileName.HYDROGEN, native_model=model, **kwargs)

    async def event(self, e):
        self.events.append(e.kind)

    async def approve(self, r):
        self.approvals.append(r)
        return AdapterApprovalDecision(approved=True)

    async def turn(self, a, s, p, **opts):
        return await a.run_turn(s, p, on_event=self.event, on_approval=self.approve, **opts)

    async def test_catalog_exact_dsh_roundtrip_order_and_usage(self):
        a = await self.adapter("dsh")
        catalog = await a.discover_catalog(self.cwd)
        self.assertEqual(catalog["current_model"], "deepseek-official/flash")
        self.assertEqual([m["id"] for m in catalog["models"]], ["deepseek-official/flash","deepseek-official/pro"])
        self.assertEqual(catalog["reasoning_levels"], ["off","high"])
        s = await self.open(a, "deepseek-official/pro", reasoning_level="off")
        sent = []
        result = await self.turn(a, s, "usage", on_before_rpc_send=lambda:sent.append("send"))
        self.assertEqual(sent, ["send"])
        self.assertEqual(result.status, "completed")
        executed = json.loads(result.text)
        self.assertEqual(executed["settings"]["model"], '["deepseek-official","pro"]')
        self.assertEqual(executed["settings"]["dialect-effort"], "off")
        self.assertEqual(executed["sent"], ["model","dialect-effort"])
        self.assertEqual(result.normalized_usage["input_tokens"], 9)
        self.assertEqual(result.normalized_usage["output_tokens"], 4)
        self.assertEqual(result.normalized_usage["total_tokens"], 13)
        self.assertEqual(self.events, ["text_delta","turn_completed"])

    async def test_opencode_select_read_only_and_unknown_usage(self):
        a = await self.adapter("opencode")
        s = await self.open(a, "local/smart", permission_mode=PermissionMode.READ_ONLY)
        self.assertEqual(s.applied_mode, "plan")
        r = await self.turn(a, s, "permission")
        self.assertEqual(r.text, "reject")
        self.assertEqual(r.normalized_usage["observation"], "unknown")
        self.assertIsNone(r.normalized_usage["total_tokens"])
        self.assertFalse(self.approvals)

    async def test_approve_once_never_always_and_dispatch_revoked(self):
        a = await self.adapter("dsh")
        s = await self.open(a, "deepseek-official/pro")
        self.assertEqual((await self.turn(a,s,"permission")).text, "the-once")
        self.assertEqual(self.approvals[0].target_paths, ["smoke.txt"])
        self.assertEqual((await self.turn(a,s,"permission only-always")).text, "reject")
        self.assertEqual(len(self.approvals), 1)
        async def revoked(_):
            return AdapterApprovalDecision(approved=True,on_dispatch_commit=lambda:False)
        r = await a.run_turn(s, "permission", on_event=self.event, on_approval=revoked)
        self.assertEqual(r.text, "reject")

    async def test_timeout_cancels_and_closes_and_hook_rejection_is_not_sent(self):
        a = await self.adapter("opencode")
        s = await self.open(a, "local/fast")
        def fail():
            raise ValueError("budget gate")
        with self.assertRaisesRegex(ValueError, "budget gate"):
            await self.turn(a, s, "permission", on_before_rpc_send=fail)
        self.assertFalse(self.approvals)
        self.assertEqual((await self.turn(a,s,"truncated")).status, "failed")
        with self.assertRaises(TimeoutError):
            await self.turn(a, s, "hang", timeout_s=.1)
        self.assertIsNone(a.get_transport_identity())

    async def test_cancel_before_transport_write_does_not_consume_dispatch(self):
        a = await self.adapter("opencode")
        s = await self.open(a, "local/fast")
        sent = []
        lock = a._transport._write_lock
        await lock.acquire()
        task = asyncio.create_task(self.turn(a,s,"usage",on_before_rpc_send=lambda:sent.append(1)))
        try:
            for _ in range(50):
                if a._turns:
                    break
                await asyncio.sleep(.01)
            self.assertTrue(a._turns)
            task.cancel()
        finally:
            lock.release()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(sent, [])

    async def test_native_cancel_waits_for_actual_final_result(self):
        a = await self.adapter("opencode")
        s = await self.open(a, "local/fast")
        sent = asyncio.Event()
        task = asyncio.create_task(self.turn(a,s,"hang",on_before_rpc_send=sent.set))
        await asyncio.wait_for(sent.wait(), 3)
        await a.cancel_turn(s)
        self.assertEqual((await asyncio.wait_for(task,3)).status, "cancelled")

    async def test_semantically_identical_model_and_conflicting_late_snapshots(self):
        a = await self.adapter("dsh")
        s = await self.open(a,"deepseek-official/pro",reasoning_level="off")
        self.assertEqual((await self.turn(a,s,"snapshot equivalent")).status, "completed")
        for prompt in ("snapshot old", "snapshot effort", "snapshot missing"):
            a = await self.adapter("dsh")
            s = await self.open(a,"deepseek-official/pro",reasoning_level="off")
            with self.assertRaisesRegex(ModelPolicyViolationError, "ACP selection"):
                await self.turn(a,s,prompt)

    async def test_owned_readonly_surface_precedes_prompt_and_follows_stage_policy(self):
        a = await self.adapter("dsh")
        await a.start()
        pid = a.get_transport_identity()
        policy = StagePolicySpec(3, Provider.DEEPSEEK_HARNESS, "deepseek-official/pro", "off",
                                 PermissionMode.READ_ONLY, "main", "a"*40)
        with patch.dict("os.environ", {"NICE_UNRELATED_TOKEN": "fixture"}):
            s = await self.open(a, "deepseek-official/pro", permission_mode=PermissionMode.STRICT_ASK, stage_policy=policy)
            self.assertEqual(a.get_transport_identity(), pid)
            view = json.loads((await self.turn(a, s, "profile")).text)
            overlay = Path(view["patch"])
            self.assertFalse(overlay.is_relative_to(self.cwd))
            self.assertTrue(overlay.is_file())
            self.assertEqual(view["mode"], "read-only")
            self.assertFalse(view["other_secret_inherited"])
            for plugin in ("tool-pwsh", "tool-bash", "tool-subagent", "tool-jobs", "tool-plugin-manager", "mcp-resources"):
                self.assertIn(f"- id: {plugin}\n  disabled: true",view["overlay"])
            for flag in ("read: true", "readImage: false", "write: false", "edit: false", "applyPatch: false"):
                self.assertIn(flag,view["overlay"])
            self.assertNotIn("id: tool-fs-search",view["overlay"])
            self.assertEqual((await self.turn(a, s, "permission ref")).text, "reject")
            self.assertFalse(self.approvals)
            # A provider that nevertheless executed a shell command is not trusted, even if its
            # text looks like the original benign inspection.
            with self.assertRaisesRegex(ModelPolicyViolationError, "ACP read-only violation"):
                await self.turn(a, s, "tool pwsh:git -C . log --oneline -3; git -C . status --short; Get-ChildItem")
            with self.assertRaisesRegex(ModelPolicyViolationError, "ACP read-only violation"):
                await self.turn(a, s, "tool spawn_subagent:unexpected")
            for reader in ("read", "glob", "grep"):
                observed = await self.turn(a, s, "tool "+reader+":sample")
                self.assertEqual(observed.status, "completed")
                self.assertFalse(observed.side_effect_observed)
            w = await self.open(a, "deepseek-official/pro")
            self.assertNotEqual(pid, a.get_transport_identity())
            self.assertFalse(overlay.exists())
            self.assertIsNone(json.loads((await self.turn(a, w, "profile")).text)["patch"])
            self.assertEqual((await self.turn(a, w,"permission ref")).text,"the-once")
            with self.assertRaisesRegex(ModelPolicyViolationError, "stale"):
                await self.turn(a,s,"profile")
            again = await self.open(a,"deepseek-official/pro",permission_mode=PermissionMode.READ_ONLY)
            new_overlay = Path(json.loads((await self.turn(a, again, "profile")).text)["patch"])
            self.assertNotEqual(new_overlay,overlay)
            await a.close()
            self.assertFalse(new_overlay.parent.exists())

    async def test_readonly_spawn_failure_cleans_overlay(self):
        a = await self.adapter("dsh")
        observed = []
        async def fail(transport):
            observed.append(Path(transport._argv[-1]))
            raise OSError("fixture: failed to launch")
        with patch("nice.adapters.jsonrpc.JsonRpcStdioTransport.start", fail):
            with self.assertRaisesRegex(OSError, "failed to launch"):
                await a.start()
        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0].parent.exists())
        self.assertIsNone(a.get_transport_identity())

    async def test_mode_switch_does_not_replace_inflight_readonly_process(self):
        a = await self.adapter("dsh")
        r = await self.open(a, "deepseek-official/pro", permission_mode=PermissionMode.READ_ONLY)
        emitted = asyncio.Event()
        turn = asyncio.create_task(self.turn(a, r, "hang", on_before_rpc_send=emitted.set))
        await asyncio.wait_for(emitted.wait(), 3)
        changing = asyncio.create_task(self.open(a, "deepseek-official/pro"))
        await asyncio.sleep(0)
        self.assertFalse(changing.done())
        await a.cancel_turn(r)
        self.assertEqual((await asyncio.wait_for(turn, 3)).status, "cancelled")
        self.assertEqual((await asyncio.wait_for(changing,3)).permission_mode,PermissionMode.STRICT_ASK)

    async def test_id_only_permission_uses_exact_inflight_tool(self):
        a = await self.adapter("dsh")
        s = await self.open(a,"deepseek-official/pro")
        self.assertEqual((await self.turn(a,s,"permission ref")).text, "the-once")
        self.assertEqual(self.approvals[-1].target_paths, ["correlated.txt"])
        self.assertEqual(self.approvals[-1].category, "file_change")
        for p in ("permission ref unknown","permission ref conflict","permission ref finished"):
            self.assertEqual((await self.turn(a,s,p)).text, "reject")
        self.assertEqual(len(self.approvals),1)

    async def test_unsupported_model_and_level_never_dispatch(self):
        a = await self.adapter("dsh")
        with self.assertRaises(ModelPolicyViolationError):
            await self.open(a, "other/model")
        with self.assertRaises(ModelPolicyViolationError):
            await self.open(a, "deepseek-official/pro", reasoning_level="bogus")


class AcpLegacyAndResolver(unittest.TestCase):
    def test_legacy_models_and_modes_and_exact_approval_only(self):
        r = _choices({"models":{"currentModelId":"a","availableModels":[{"modelId":"a","name":"A"}]},
                      "modes":{"currentModeId":"plan","availableModes":[{"modeId":"plan"}]}})
        self.assertEqual(r["model"].values, {"a":"A"})
        self.assertEqual(r["mode"].current, "plan")
        self.assertIsNone(_permission_option([{"kind":"allow_always","optionId":"once"}], True))
        self.assertEqual(_permission_option([{"optionId":"once","name":"Allow once"}], True), "once")
        self.assertIsNone(_permission_option([{"optionId":"once","name":"Always allow"}], True))
        self.assertIsNone(_permission_option([{"optionId":"same","kind":"allow_once"},
                                              {"optionId":"same","kind":"allow_always"}], True))

    def test_explicit_bad_override_never_falls_back(self):
        with patch.dict("os.environ",{"NICE_DSH_EXE":str(Path("missing-file-for-nice-test.exe").absolute())}):
            with self.assertRaises(FileNotFoundError):
                resolve_dsh_executable()

    @unittest.skipUnless(sys.platform == "win32", "Windows npm shims")
    def test_literal_shims_resolve_data_not_commands(self):
        from nice.runtime.process import _npm_shim_target, resolve_opencode_executable
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "my tool" / "opencode.exe"
            target.parent.mkdir()
            target.touch()
            cmd = root / "opencode.cmd"
            cmd.write_text('@echo off\n"%dp0%\\my tool\\opencode.exe" %*\n', encoding="utf8")
            with patch.dict("os.environ", {"NICE_OPENCODE_EXE": str(cmd)}):
                self.assertEqual(resolve_opencode_executable(), [str(target.resolve())])
            ps = root / "opencode.ps1"
            ps.write_text('& "$basedir/my tool/opencode.exe" $args\n', encoding="utf8")
            self.assertEqual(_npm_shim_target(ps, "opencode", set()), target.resolve())
            cmd.write_text('"%dp0%\\my tool\\opencode.exe" %* & echo injected\n', encoding="utf8")
            self.assertIsNone(_npm_shim_target(cmd, "opencode", set()))
            script = root / "my tool" / "bin.js"
            script.touch()
            cmd.write_text(f'node "{script}" %*\n', encoding="utf8")
            self.assertEqual(_npm_shim_target(cmd, "dsh", {"bin.js"}), script.resolve())

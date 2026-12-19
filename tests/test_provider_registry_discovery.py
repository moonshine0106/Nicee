"""Offline acceptance for CLI discovery through the same aggregator used by workspace binding."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from nice.adapters.registry import ACTIVE_PROVIDERS, DSH_OPENKODO_1214, create_adapter, get_provider_spec
from nice.adapters.simple_acp import _choices
from nice.config import Provider
from nice.core import discovery as d


class ProviderRegistryAndDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_dsh_1214_preferred_with_independent_official_receipts(self):
        primary = DSH_OPENKODO_1214
        pro = "deepseek-official/deepseek-v4-pro"
        flash = "deepseek-official/deepseek-flash"
        other = "openkodo/unconfirmed"
        account = "deepseek-account/deepseek-flash"

        def snapshot(selected, label="DeepSeek V4.1 Flash 1214"):
            names = {pro: "Pro", flash: "Flash", account: "Account", primary: label, other: "Other"}
            options = [{"group": route, "options": [
                {"value": json.dumps(m.split("/")), "name": n} for m, n in names.items() if m.startswith(route + "/")
            ]} for route in ("deepseek-official", "deepseek-account", "openkodo")]
            efforts = ("", "low", "medium", "high") if selected == primary else ("off", "high", "max")
            return {"configOptions": [
                {"id": "model", "options": options, "currentValue": json.dumps(selected.split("/"))},
                {"id": "reasoning_effort", "options": [{"value": e} for e in efforts], "currentValue": efforts[0]},
            ]}

        adapter = create_adapter(Provider.DEEPSEEK_HARNESS, cwd=".", custom_argv=["unused"])
        async def discover(initial, replies):
            with patch.object(adapter, "_new", return_value=("temp", _choices(initial))), \
                    patch.object(adapter, "_request", side_effect=replies) as request, \
                    patch.object(d, "create_adapter", return_value=adapter):
                result = await d.discover_dsh_models(".", custom_argv=["unused"])
                for call in request.await_args_list:
                    self.assertEqual(call.args[0], "session/set_config_option")
                    self.assertEqual(json.loads(call.args[1]["value"])[0], "deepseek-official")
                return result

        result = await discover(snapshot(primary), [snapshot(pro), snapshot(primary)])
        self.assertEqual([m.id for m in result.models if m.available], [primary, pro])
        self.assertEqual(result.models[0].supported_reasoning_efforts, ("low", "medium", "high"))
        self.assertEqual(result.models[1].supported_reasoning_efforts, ("off", "high", "max"))
        result = await discover(snapshot(primary), [TimeoutError()])
        self.assertEqual([m.id for m in result.models if m.available], [primary])
        result = await discover(snapshot(primary, primary.split("/")[1]), [RuntimeError(), snapshot(flash)])
        self.assertEqual([m.id for m in result.models if m.available], [flash])
        result = await discover(snapshot(pro), [])
        self.assertEqual([m.id for m in result.models if m.available], [pro, flash])

    def test_active_factories_do_not_fall_back(self):
        self.assertEqual([create_adapter(p, cwd=".").provider for p in ACTIVE_PROVIDERS], list(ACTIVE_PROVIDERS))
        self.assertEqual([p for p in ACTIVE_PROVIDERS if get_provider_spec(p).capabilities.supports_quota_probe], [Provider.CODEX])
        for inactive in ("claude", "bogus"):
            with self.assertRaises(ValueError):
                create_adapter(inactive, cwd=".")
        self.assertEqual(get_provider_spec("opencode").fallback_models, ())

    async def test_codex_pagination_discovery_and_preflight_use_the_same_catalog(self):
        adapter = d.CodexAdapter(cwd=Path.cwd())
        adapter._transport = AsyncMock()
        first = {"data": [{"id": "first"}], "nextCursor": "second"}
        second = {"data": [{"id": "first"}, {"id": "later", "supportedReasoningEfforts": ["high"]}]}
        adapter._transport.request.side_effect = [first, second, first, first]
        with patch.object(d, "CodexAdapter", return_value=adapter), patch.object(adapter, "start"), patch.object(adapter, "close"):
            result = await d.discover_codex_models(".", custom_argv=["unused"])
        self.assertEqual([m.id for m in result.models], ["first", "later"])
        self.assertEqual(adapter._transport.request.await_args_list[1].args, ("model/list", {"cursor": "second"}))
        self.assertEqual(result.models[1].supported_reasoning_efforts, ("high",))
        with self.assertRaisesRegex(Exception, "分页"):
            await adapter.list_models()

    async def test_antigravity_nested_model_groups_are_selectable(self):
        options = [{"id": "model", "options": [{"group": "lab", "options": [
            {"value": "grouped", "name": "Grouped model"}]}, {"value": "second"}]}]
        self.assertEqual([m["value"] for m in d._extract_acp_option_values(options, "model")], ["grouped", "second"])
        proof = d.AntigravityAdapter._verify_session_catalog({"configOptions": options},
            native_model="grouped", thought_level="high", acp_mode="default")
        self.assertIn("grouped", proof["catalog"]["model"])

    async def test_real_protocol_fixture_grouped_dsh_and_catalog_only_opencode(self):
        script = Path(__file__).parent / "fakes" / "fake_simple_acp.py"
        with tempfile.TemporaryDirectory() as root, patch.object(d, "is_provider_cli_installed", return_value=False):
            out = await d.discover_provider_capabilities(root, dsh_argv=[sys.executable, str(script.resolve()), "dsh"],
                                                        opencode_argv=[sys.executable, str(script.resolve()), "opencode"])
        ds = out["deepseek_harness"]
        self.assertEqual((ds["installed"], ds["authenticated"], ds["models_available"], ds["status"]), (True, True, True, "ready"))
        self.assertEqual([m["id"] for m in ds["models"]], ["deepseek-official/flash", "deepseek-official/pro"])
        self.assertIn("off", ds["reasoning_options"])
        self.assertEqual(ds["cli_version"], "0.0-test")
        oc = out["opencode"]
        self.assertEqual((oc["installed"], oc["authenticated"], oc["ok"], oc["status"]), (True, None, False, "auth_unknown"))
        self.assertTrue(oc["models"])
        self.assertFalse(any(m["available"] for m in oc["models"]))
        self.assertEqual(out["codex"]["status"], "not_installed")
        self.assertEqual(out["claude_code"]["status"], "not_installed")

    async def test_connection_is_scoped_to_model_route_and_cli_version_is_not_plugin_version(self):
        adapter = AsyncMock()
        adapter.discover_catalog.return_value = {"models":[{"id":"openai/m","label":"M"},{"id":"other/m","label":"M"}],
                                                  "current_model":"other/m", "reasoning_levels":["high"], "version":"0.0.1"}
        async def auth_cmd(cmd,*args,**kwargs):
            return ("2.5.1" if "--version" in cmd else json.dumps([
                {"id":"openai", "connections":[{"id":"local-metadata-id", "type":"credential", "label":"SENSITIVE-LABEL"}]},
                {"id":"other","connections":[]}]))
        with patch.object(d, "_command_for",return_value=["opencode"]), patch.object(d,"create_adapter",return_value=adapter), \
             patch.object(d,"_cli_text",side_effect=auth_cmd):
            result = (await d.discover_opencode_models(".")).to_dict()
        self.assertEqual(result["cli_version"], "2.5.1")
        self.assertTrue(result["ok"])
        self.assertEqual([m["available"] for m in result["models"]],[True,False])
        self.assertNotIn("SENSITIVE-LABEL", repr(result))
        adapter.close.assert_awaited_once()

    async def test_missing_cli_does_not_start_children_and_empty_auth_list_is_not_available(self):
        with patch.object(d,"_command_for",side_effect=FileNotFoundError), patch.object(d,"create_adapter") as make, \
             patch.object(d,"_cli_text") as command:
            statuses=await d.discover_provider_capabilities(".")
        self.assertTrue(all(not x["installed"] and not x["ok"] for x in statuses.values()))
        make.assert_not_called()
        command.assert_not_called()
        adapter=AsyncMock()
        adapter.discover_catalog.return_value={"current_model":"openai/test","models":[{"id":"openai/test"}]}
        with patch.object(d,"_command_for",return_value=["opencode"]),patch.object(d,"create_adapter",return_value=adapter), \
             patch.object(d,"_cli_text",return_value="[]"):
            result=(await d.discover_opencode_models(".")).to_dict()
        self.assertEqual((result["authenticated"],result["models_available"],result["status"]), (False,False,"auth_required"))
        self.assertIsNone(d._opencode_connections('{"unknown":[] }'))
        self.assertIsNone(d._opencode_connections('not json'))
        self.assertEqual(d._opencode_connections('[{"id":"p","connections":[{"type":"method","id":"not-a-credential"}]}]'),set())

    async def test_stalled_provider_does_not_erase_success_and_auth_errors_do_not_leak(self):
        async def hang(*args,**kwargs):
            await asyncio.sleep(30)
        ok=d.ProviderDiscoveryResult("codex",True,"fixture","fake",(d.DiscoveredModelOption("m","M"),),status="ready")
        with patch.object(d,"discover_antigravity_models",side_effect=hang),patch.object(d,"discover_codex_models",return_value=ok), \
             patch.object(d,"_command_for",side_effect=FileNotFoundError):
            results=await d.discover_provider_capabilities(".",timeout_s=.12)
        self.assertEqual(results["antigravity"]["status"],"probe_failed")
        self.assertTrue(results["codex"]["models_available"])
        adapter=AsyncMock()
        adapter.discover_catalog.side_effect=Exception("authentication required secret-fixture")
        with patch.object(d,"create_adapter",return_value=adapter):
            result=(await d.discover_opencode_models(".",custom_argv=["fake"])).to_dict()
        self.assertEqual(result["status"],"auth_required")
        self.assertNotIn("secret-fixture",repr(result))


if __name__ == "__main__":
    unittest.main()

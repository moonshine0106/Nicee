"""Test-only strict receipt fixture. Never import from the production Nice package."""

from dataclasses import replace

from nice.core.quality_gate import QualityGateRunner


class FixtureStrictGate(QualityGateRunner):
    """Run known synthetic tests locally and simulate strict receipts in their disposable DBs."""

    async def run_gate(self, **kwargs):
        result = await QualityGateRunner(sandbox_mode="unsandboxed_test_only").run_gate(**kwargs)
        return replace(
            result,
            gate_id=result.gate_id.replace("qgt_", "qgt_fixture_"),
            sandbox_backend="codex_windows_elevated_ro", sandbox_enforced=True,
            network_policy="disabled", network_isolated=True,
            warnings=("TEST FIXTURE ONLY: strict receipt simulated; no OS/network isolation measured.",),
        )

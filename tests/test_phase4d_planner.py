"""Phase 4D Tests (T0 + T1, 0 live models): deterministic template routing, bounded on-demand DAG generation,
5-rule pre-freeze policy gate, runtime risk escalation re-evaluation, and worker RPC preview/fallback.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from nice.adapters.base import MissionError
from nice.core.budget import BudgetManager, BudgetPolicy
from nice.core.models import ProviderQuotaSnapshotRecord
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_graph import parse_and_validate_workflow_graph
from nice.core.workflow_planner import (
    AUTO_ROUTE_ENV,
    MAX_PLANNER_GENERATION_CALLS,
    generate_workflow_dag_on_demand,
    route_workflow_template,
    validate_generated_workflow_policy,
)
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.desktop_workflow_worker import WorkflowWorkerServer


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return res.stdout.strip()


def _init_temp_git_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@nice.local")
    _git(repo, "config", "user.name", "Nice Tester")
    (repo / "utils.py").write_text("def greet() -> str:\n    return 'helo'\n", encoding="utf-8")
    (repo / "auth").mkdir(exist_ok=True)
    (repo / "auth" / "token.py").write_text("SECRET = 'old'\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo


def _node(
    node_id: str,
    kind: str,
    title: str,
    *,
    provider: str = "antigravity",
    native_model: str | None = None,
    reasoning: str = "medium",
    execution_mode: str | None = None,
    review_target: str | None = None,
    gate_policy: str | None = None,
    candidate_source_policy: str | None = None,
    rework_target_node_id: str | None = None,
    instructions: str = "",
) -> dict:
    if native_model is None:
        if provider == "codex":
            native_model = "gpt-6.2-sol"
        elif kind == "plan":
            native_model = "gemini-4-neon"
        else:
            native_model = "gemini-4-hydrogen"
    out = {
        "node_id": node_id,
        "kind": kind,
        "title": title,
        "model": {
            "provider": provider,
            "native_model": native_model,
            "reasoning_level": reasoning,
        },
        "instructions": instructions,
        "position": {"x": 100, "y": 100},
    }
    if execution_mode is not None:
        out["execution_mode"] = execution_mode
    if review_target is not None:
        out["review_target"] = review_target
    if gate_policy is not None:
        out["gate_policy"] = gate_policy
    if candidate_source_policy is not None:
        out["candidate_source_policy"] = candidate_source_policy
    if rework_target_node_id is not None:
        out["rework_target_node_id"] = rework_target_node_id
    return out


class Phase4DPlannerDeterministicRoutingTests(unittest.TestCase):
    def test_d1_lean_standard_deep_and_readonly_templates(self) -> None:
        # 1. Lean: local low-risk clear goal skips plan + plan_review, keeps L2 + L3
        lean = route_workflow_template(
            "修复 utils.py 中的 typo",
            {"gate_commands": [["pytest"]]},
            allow_write=True,
        )
        self.assertEqual(lean.template_id, "lean")
        self.assertEqual(lean.risk_level, "low")
        self.assertEqual(lean.estimated_node_count, 2)
        self.assertEqual([n.node_id for n in lean.graph.nodes], ["node_implement", "node_code_review"])
        self.assertEqual(lean.graph.nodes[0].model.provider, "antigravity")
        self.assertEqual(lean.graph.nodes[0].model.native_model, "gemini-4-hydrogen")
        self.assertEqual(lean.graph.nodes[0].gate_policy, "run")
        self.assertEqual(lean.graph.nodes[1].model.provider, "codex")
        self.assertEqual(lean.graph.nodes[1].model.reasoning_level, "medium")
        self.assertTrue(lean.deliverable)
        self.assertTrue(lean.policy_validation.valid)

        # 2. Standard: regular feature / local refactor
        std = route_workflow_template(
            "新增一个用于格式化日志时间戳的辅助函数并接入日志模块",
            {"gate_commands": [["pytest"]]},
            allow_write=True,
        )
        self.assertEqual(std.template_id, "standard")
        self.assertEqual(std.risk_level, "medium")
        self.assertEqual(std.estimated_node_count, 3)
        self.assertEqual([n.node_id for n in std.graph.nodes], ["node_plan", "node_implement", "node_code_review"])
        self.assertEqual(std.graph.nodes[0].model.native_model, "gemini-4-neon")
        self.assertEqual(std.graph.nodes[0].model.reasoning_level, "medium")
        self.assertEqual(std.graph.nodes[2].model.native_model, "gpt-6.2-sol")
        self.assertEqual(std.graph.nodes[2].model.reasoning_level, "high")
        self.assertTrue(std.policy_validation.valid)

        # 3. Deep: high-risk keyword / protected path / cross-module
        deep_prot = route_workflow_template(
            "修改 auth/token.py 鉴权签名校验",
            {"gate_commands": [["pytest"]]},
            allow_write=True,
        )
        self.assertEqual(deep_prot.template_id, "deep")
        self.assertEqual(deep_prot.risk_level, "high")
        self.assertTrue(deep_prot.is_high_risk)
        self.assertIn("auth/token.py", deep_prot.matched_protected_paths)
        self.assertEqual(deep_prot.estimated_node_count, 4)
        self.assertEqual(
            [n.node_id for n in deep_prot.graph.nodes],
            ["node_plan", "node_plan_review", "node_implement", "node_code_review"],
        )
        self.assertEqual(deep_prot.graph.nodes[1].rework_target_node_id, "node_plan")
        self.assertNotEqual(deep_prot.graph.nodes[0].model.provider, deep_prot.graph.nodes[1].model.provider)
        self.assertTrue(deep_prot.policy_validation.valid)

        # 4. Write disabled -> readonly degradation (zero modify_code)
        ro = route_workflow_template("修复 utils.py 中的 typo", allow_write=False)
        self.assertEqual(ro.template_id, "readonly")
        self.assertFalse(any(n.execution_mode == "modify_code" for n in ro.graph.nodes))
        self.assertTrue(ro.policy_validation.valid)

        # 5. No gate commands configured -> deliverable=False + warning
        no_gate = route_workflow_template(
            "修复 utils.py 中的 typo",
            {"gate_commands": []},
            allow_write=True,
        )
        self.assertFalse(no_gate.deliverable)
        self.assertTrue(any(w["code"] == "NO_GATE_COMMANDS_CONFIGURED" for w in no_gate.warnings))

    def test_d1_codex_soft_headroom_and_hard_block_awareness(self) -> None:
        # Soft headroom hit (85% used >= 80%): offload non-final nodes to Antigravity, reserve Codex for final review
        soft_quota = ProviderQuotaSnapshotRecord(
            id="q_soft",
            provider="codex",
            limit_id="codex",
            primary_used_percent=85,
            secondary_used_percent=20,
            ordinary_usage_allowed=True,
        )
        dec_soft = route_workflow_template(
            "新增日志统计功能",
            {"gate_commands": [["pytest"]], "preferred_non_final_provider": "codex"},
            budget_policy=BudgetPolicy(codex_soft_headroom_pct=20),
            provider_quotas=[soft_quota],
            allow_write=True,
        )
        self.assertEqual(dec_soft.codex_quota_pressure, "soft_headroom_low")
        self.assertIn("codex_soft_headroom_offload_non_final_to_antigravity", dec_soft.reasons)
        self.assertTrue(any(w["code"] == "CODEX_SOFT_HEADROOM_LOW" for w in dec_soft.warnings))
        for n in dec_soft.graph.nodes:
            if n.review_target != "candidate_diff":
                self.assertEqual(n.model.provider, "antigravity")
            else:
                self.assertEqual(n.model.provider, "codex")
        self.assertTrue(dec_soft.independent_reviewer_available)

        # Hard blocked Codex -> no independent final reviewer for Antigravity high-risk write
        hard_quota = ProviderQuotaSnapshotRecord(
            id="q_hard",
            provider="codex",
            limit_id="codex",
            primary_used_percent=100,
            ordinary_usage_allowed=False,
        )
        dec_hard = route_workflow_template(
            "修改 auth/token.py 鉴权逻辑",
            {"gate_commands": [["pytest"]]},
            provider_quotas=[hard_quota],
            allow_write=True,
        )
        self.assertEqual(dec_hard.codex_quota_pressure, "hard_blocked")
        self.assertFalse(dec_hard.independent_reviewer_available)
        self.assertTrue(dec_hard.requires_human_confirmation)
        self.assertTrue(any(w["code"] == "INDEPENDENT_REVIEWER_UNAVAILABLE" for w in dec_hard.warnings))


class Phase4DPolicyGateTests(unittest.TestCase):
    def test_d2_policy_gate_negative_rejections_all_5_rules(self) -> None:
        # Rule 1a: unauthorized modify_code when allow_write=False
        g_write = {
            "format_version": 2,
            "nodes": [
                _node("impl", "execute", "写代码", execution_mode="modify_code"),
                _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "impl", "target_node_id": "rev"}],
        }
        r1a = validate_generated_workflow_policy(g_write, goal="只读分析", allow_write=False)
        self.assertFalse(r1a.valid)
        self.assertTrue(any(v.code == "POLICY_UNAUTHORIZED_WRITE_NODE" and v.rule == 1 for v in r1a.violations))

        # Rule 1b: model not in whitelist
        g_bad_model = {
            "format_version": 2,
            "nodes": [
                _node("impl", "execute", "写代码", provider="antigravity", native_model="rogue-model-x", execution_mode="modify_code"),
                _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "impl", "target_node_id": "rev"}],
        }
        r1b = validate_generated_workflow_policy(g_bad_model, goal="修复 typo", allow_write=True)
        self.assertFalse(r1b.valid)
        self.assertTrue(any(v.code == "POLICY_MODEL_NOT_IN_WHITELIST" and v.rule == 1 for v in r1b.violations))

        # Rule 2a: high-risk goal missing independent cross-provider review(plan)
        r2_missing = validate_generated_workflow_policy(g_write, goal="修改 auth/token.py 权限逻辑", allow_write=True)
        self.assertFalse(r2_missing.valid)
        self.assertTrue(
            any(v.code == "POLICY_HIGH_RISK_MISSING_INDEPENDENT_PLAN_REVIEW" and v.rule == 2 for v in r2_missing.violations)
        )

        # Rule 2b: same-provider review(plan) is rejected on high-risk goal
        g_same_prov_plan = {
            "format_version": 2,
            "nodes": [
                _node("plan", "plan", "规划", provider="antigravity", native_model="gemini-4-neon"),
                _node("prev", "review", "同商审方案", provider="antigravity", native_model="gemini-4-neon", review_target="plan"),
                _node("impl", "execute", "写代码", provider="antigravity", execution_mode="modify_code"),
                _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "plan", "target_node_id": "prev"},
                {"edge_id": "e2", "source_node_id": "prev", "target_node_id": "impl"},
                {"edge_id": "e3", "source_node_id": "impl", "target_node_id": "rev"},
            ],
        }
        r2_same = validate_generated_workflow_policy(
            g_same_prov_plan, goal="更新 payment/charge.py 支付扣款", allow_write=True
        )
        self.assertFalse(r2_same.valid)
        self.assertTrue(
            any(v.code == "POLICY_HIGH_RISK_MISSING_INDEPENDENT_PLAN_REVIEW" and v.rule == 2 for v in r2_same.violations)
        )

        # Rule 2c: bypass edge around independent review(plan) is also rejected!
        g_bypass = {
            "format_version": 2,
            "nodes": [
                _node("plan", "plan", "规划", provider="antigravity", native_model="gemini-4-neon"),
                _node("prev", "review", "独立审方案", provider="codex", native_model="gpt-6.2-sol", review_target="plan"),
                _node("impl", "execute", "写代码", provider="antigravity", execution_mode="modify_code"),
                _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "plan", "target_node_id": "prev"},
                {"edge_id": "e2", "source_node_id": "prev", "target_node_id": "impl"},
                {"edge_id": "e_bypass", "source_node_id": "plan", "target_node_id": "impl"},
                {"edge_id": "e3", "source_node_id": "impl", "target_node_id": "rev"},
            ],
        }
        r2_bypass = validate_generated_workflow_policy(
            g_bypass, goal="修改 security/policy.py", allow_write=True
        )
        self.assertFalse(r2_bypass.valid)
        self.assertTrue(
            any(v.code == "POLICY_HIGH_RISK_MISSING_INDEPENDENT_PLAN_REVIEW" and v.rule == 2 for v in r2_bypass.violations)
        )

        # Rule 3a: defer gate island without downstream run integrator
        g_defer_island = {
            "format_version": 2,
            "nodes": [
                _node("impl", "execute", "暂缓写", execution_mode="modify_code", gate_policy="defer"),
                _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "impl", "target_node_id": "rev"}],
        }
        r3a = validate_generated_workflow_policy(g_defer_island, goal="修复 utils.py", allow_write=True)
        self.assertFalse(r3a.valid)
        self.assertTrue(any(v.code == "POLICY_DEFERRED_GATE_ISLAND" and v.rule == 3 for v in r3a.violations))

        # Rule 3b: mixed providers on high-risk write leave zero eligible final reviewers; truncated diff requires Codex
        g_mixed = {
            "format_version": 2,
            "nodes": [
                _node("plan", "plan", "规划", provider="antigravity", native_model="gemini-4-neon"),
                _node("prev", "review", "独立审方案", provider="codex", review_target="plan"),
                _node("w1", "execute", "写1", provider="antigravity", execution_mode="modify_code", gate_policy="defer"),
                _node("w2", "execute", "整合2", provider="codex", execution_mode="modify_code", gate_policy="run"),
                _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "plan", "target_node_id": "prev"},
                {"edge_id": "e2", "source_node_id": "prev", "target_node_id": "w1"},
                {"edge_id": "e3", "source_node_id": "w1", "target_node_id": "w2"},
                {"edge_id": "e4", "source_node_id": "w2", "target_node_id": "rev"},
            ],
        }
        r3b = validate_generated_workflow_policy(g_mixed, goal="修改 auth/token.py", allow_write=True)
        self.assertFalse(r3b.valid)
        self.assertTrue(any(v.code == "POLICY_NO_ELIGIBLE_FINAL_REVIEWER" and v.rule == 3 for v in r3b.violations))

        g_ag_rev = {
            "format_version": 2,
            "nodes": [
                _node("impl", "execute", "写代码", provider="antigravity", execution_mode="modify_code"),
                _node("rev", "review", "AG终审", provider="antigravity", native_model="gemini-4-neon", review_target="candidate_diff"),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "impl", "target_node_id": "rev"}],
        }
        r3c = validate_generated_workflow_policy(
            g_ag_rev, goal="修复 utils.py", allow_write=True, diff_truncated_requires_codex=True
        )
        self.assertFalse(r3c.valid)
        self.assertTrue(any(v.code == "POLICY_INELIGIBLE_FINAL_REVIEW_NODE" and v.rule == 3 for v in r3c.violations))

        # Rule 4: unconverged parallel writes directly feeding review(candidate_diff)
        g_split = {
            "format_version": 2,
            "nodes": [
                _node("wa", "execute", "分支A", execution_mode="modify_code"),
                _node("wb", "execute", "分支B", execution_mode="modify_code"),
                _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "wa", "target_node_id": "rev"},
                {"edge_id": "e2", "source_node_id": "wb", "target_node_id": "rev"},
            ],
        }
        r4 = validate_generated_workflow_policy(g_split, goal="修改多个文件", allow_write=True)
        self.assertFalse(r4.valid)
        self.assertTrue(any(v.rule == 4 for v in r4.violations))

        # Rule 5: missing L3 review(candidate_diff) -> deliverable=False; require_deliverable=True -> rejected
        g_no_l3 = {
            "format_version": 2,
            "nodes": [_node("impl", "execute", "仅写", execution_mode="modify_code")],
            "edges": [],
        }
        r5_soft = validate_generated_workflow_policy(
            g_no_l3, goal="修复 utils.py", allow_write=True, gate_commands=[["pytest"]], require_deliverable=False
        )
        self.assertTrue(r5_soft.valid)
        self.assertFalse(r5_soft.deliverable)
        r5_strict = validate_generated_workflow_policy(
            g_no_l3, goal="修复 utils.py", allow_write=True, gate_commands=[["pytest"]], require_deliverable=True
        )
        self.assertFalse(r5_strict.valid)
        self.assertTrue(any(v.code == "POLICY_MISSING_L2_OR_L3_DELIVERY_GATE" and v.rule == 5 for v in r5_strict.violations))

        # P1-4: explicit integrator dropping a defer branch must trigger Rule 3 (defer island) + Rule 4 (unconverged)
        g_explicit_drop = {
            "format_version": 2,
            "nodes": [
                _node("wa", "execute", "分支A", execution_mode="modify_code", gate_policy="defer"),
                _node("wb", "execute", "分支B", execution_mode="modify_code", gate_policy="defer"),
                {
                    **_node("integ", "execute", "显式整合", execution_mode="modify_code", gate_policy="run", candidate_source_policy="explicit"),
                    "selected_source_node_ids": ["wa"],
                },
                _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "wa", "target_node_id": "integ"},
                {"edge_id": "e2", "source_node_id": "wb", "target_node_id": "integ"},
                {"edge_id": "e3", "source_node_id": "integ", "target_node_id": "rev"},
            ],
        }
        r_exp = validate_generated_workflow_policy(
            g_explicit_drop, goal="局部修改", allow_write=True, gate_commands=[["pytest"]]
        )
        self.assertFalse(r_exp.valid)
        self.assertTrue(any(v.code == "POLICY_DEFERRED_GATE_ISLAND" and "wb" in v.node_ids for v in r_exp.violations))
        self.assertTrue(any(v.code == "POLICY_MULTI_WRITE_MISSING_INTEGRATOR" for v in r_exp.violations))

        # P1-5: gate_commands=None must NOT be treated as configured L2 gates
        r5_none_gates = validate_generated_workflow_policy(
            g_write, goal="修复 utils.py", allow_write=True, gate_commands=None, require_deliverable=True
        )
        self.assertFalse(r5_none_gates.valid)
        self.assertFalse(r5_none_gates.deliverable)


class Phase4DOnDemandGenerationTests(unittest.TestCase):
    def test_d2_on_demand_success_self_repair_and_2_call_circuit_breaker(self) -> None:
        valid_dag = {
            "workflow": {
                "format_version": 2,
                "nodes": [
                    _node("plan", "plan", "拆解规划", provider="antigravity", native_model="gemini-4-neon"),
                    _node("wa", "execute", "子任务A", provider="antigravity", execution_mode="modify_code", gate_policy="defer"),
                    _node("wb", "execute", "子任务B", provider="antigravity", execution_mode="modify_code", gate_policy="defer"),
                    _node("integ", "execute", "整合与门禁", provider="antigravity", execution_mode="modify_code", gate_policy="run"),
                    _node("rev", "review", "独立终审", provider="codex", review_target="candidate_diff"),
                ],
                "edges": [
                    {"edge_id": "e1", "source_node_id": "plan", "target_node_id": "wa"},
                    {"edge_id": "e2", "source_node_id": "plan", "target_node_id": "wb"},
                    {"edge_id": "e3", "source_node_id": "wa", "target_node_id": "integ"},
                    {"edge_id": "e4", "source_node_id": "wb", "target_node_id": "integ"},
                    {"edge_id": "e5", "source_node_id": "integ", "target_node_id": "rev"},
                ],
            },
            "reasons": ["parallel_split_and_converge"],
        }

        # Case 1: Succeeds on Call 1
        seen_calls_1: list[int] = []

        async def _call_ok(prompt: str, attempt: int, prev_errs: list) -> str:
            seen_calls_1.append(attempt)
            return json.dumps(valid_dag, ensure_ascii=False)

        res1 = asyncio.run(
            generate_workflow_dag_on_demand(
                "并行拆分前端与后端模块",
                {"gate_commands": [["pytest"]]},
                planner_call=_call_ok,
                gate_commands=[["pytest"]],
                require_deliverable=True,
            )
        )
        self.assertTrue(res1.ok)
        self.assertEqual(res1.calls_used, 1)
        self.assertEqual(seen_calls_1, [1])
        self.assertIsNotNone(res1.decision)
        assert res1.decision is not None
        self.assertEqual(res1.decision.template_id, "generated")
        self.assertTrue(res1.decision.deliverable)

        # Case 2: Fails Call 1 (defer island) -> structured errors passed to Call 2 -> self-repairs!
        bad_defer_dag = {
            "workflow": {
                "format_version": 2,
                "nodes": [
                    _node("wa", "execute", "暂缓孤岛", provider="antigravity", execution_mode="modify_code", gate_policy="defer"),
                    _node("rev", "review", "独立终审", provider="codex", review_target="candidate_diff"),
                ],
                "edges": [{"edge_id": "e1", "source_node_id": "wa", "target_node_id": "rev"}],
            }
        }
        recorded_prev_errs: list[list] = []

        async def _call_repair(prompt: str, attempt: int, prev_errs: list) -> str:
            recorded_prev_errs.append(list(prev_errs))
            if attempt == 1:
                return json.dumps(bad_defer_dag, ensure_ascii=False)
            return json.dumps(valid_dag, ensure_ascii=False)

        res2 = asyncio.run(
            generate_workflow_dag_on_demand(
                "并行拆分模块A与模块B",
                planner_call=_call_repair,
                gate_commands=[["pytest"]],
                require_deliverable=True,
            )
        )
        self.assertTrue(res2.ok)
        self.assertEqual(res2.calls_used, 2)
        self.assertEqual(recorded_prev_errs[0], [])
        self.assertTrue(any(e["code"] == "POLICY_DEFERRED_GATE_ISLAND" for e in recorded_prev_errs[1]))

        # Case 3: Fails both Call 1 and Call 2 -> hard cap stops at 2 even if caller passes max_calls=99!
        call_counter = 0

        async def _call_always_bad(prompt: str, attempt: int, prev_errs: list) -> str:
            nonlocal call_counter
            call_counter += 1
            return json.dumps(bad_defer_dag, ensure_ascii=False)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            store = NiceStore(root / "nice.db")
            try:
                bm = BudgetManager(store, policy=BudgetPolicy(max_calls_per_mission=10))
                sched = WorkflowDagScheduler(store=store, budget_manager=bm)
                # Create a backing mission so BudgetManager + node_telemetry accounting run against real SQLite
                base_graph = route_workflow_template("常规功能开发", {"gate_commands": [["pytest"]]}).graph
                m, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="Planner Accounting Test",
                    prompt="常规功能开发",
                    workflow=base_graph,
                    gate_commands=[("pytest", ["pytest"])],
                )
                res3 = asyncio.run(
                    generate_workflow_dag_on_demand(
                        "并行拆分模块",
                        planner_call=_call_always_bad,
                        gate_commands=[("pytest", ["pytest"])],
                        require_deliverable=True,
                        max_calls=99,  # Must be clamped strictly to MAX_PLANNER_GENERATION_CALLS (2)
                        budget_manager=bm,
                        store=store,
                        mission_id=m.mission_id,
                        owner_generation=m.owner_generation,
                    )
                )
                self.assertFalse(res3.ok)
                self.assertEqual(call_counter, MAX_PLANNER_GENERATION_CALLS)
                self.assertEqual(res3.calls_used, 2)
                self.assertEqual(res3.error_code, "PLANNER_GENERATION_LIMIT_EXCEEDED")
                self.assertTrue(res3.requires_human)
                self.assertIsNotNone(res3.fallback_decision)
                assert res3.fallback_decision is not None
                self.assertEqual(res3.fallback_decision.template_id, "deep")

                # Verify BudgetManager reservations + node_telemetry recorded both calls
                res_rows = store.list_budget_reservations(m.mission_id)
                planner_res = [r for r in res_rows if r.node_id == "__planner__"]
                self.assertEqual(len(planner_res), 2)
                self.assertTrue(all(r.status == "settled" for r in planner_res))

                tel_rows = store.list_node_telemetry(m.mission_id)
                planner_tel = [t for t in tel_rows if t.node_id == "__planner__"]
                self.assertEqual(len(planner_tel), 2)

                # P1-3: Repeated invocation on the same mission MUST NOT exceed cumulative 2-call cap
                res4 = asyncio.run(
                    generate_workflow_dag_on_demand(
                        "并行拆分模块",
                        planner_call=_call_always_bad,
                        gate_commands=[["pytest"]],
                        require_deliverable=True,
                        budget_manager=bm,
                        store=store,
                        mission_id=m.mission_id,
                        owner_generation=m.owner_generation,
                    )
                )
                self.assertFalse(res4.ok)
                self.assertEqual(res4.calls_used, 0)
                self.assertEqual(call_counter, MAX_PLANNER_GENERATION_CALLS)
                self.assertEqual(res4.error_code, "PLANNER_GENERATION_LIMIT_EXCEEDED")

                # P1-3: Partial budget context fails closed
                res_bad_ctx = asyncio.run(
                    generate_workflow_dag_on_demand(
                        "并行拆分模块",
                        planner_call=_call_always_bad,
                        budget_manager=bm,
                    )
                )
                self.assertFalse(res_bad_ctx.ok)
                self.assertEqual(res_bad_ctx.error_code, "PLANNER_BUDGET_CONTEXT_REQUIRED")
            finally:
                store.close()


class Phase4DSchedulerAndWorkerIntegrationTests(unittest.TestCase):
    def test_d2_create_workflow_mission_enforces_pre_freeze_policy_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            store = NiceStore(root / "nice.db")
            try:
                sched = WorkflowDagScheduler(store=store)
                # High-risk generated workflow missing independent review(plan) must be rejected BEFORE freezing!
                unsafe_graph = {
                    "format_version": 2,
                    "nodes": [
                        _node("impl", "execute", "直接改鉴权", provider="antigravity", execution_mode="modify_code"),
                        _node("rev", "review", "终审", provider="codex", review_target="candidate_diff"),
                    ],
                    "edges": [{"edge_id": "e1", "source_node_id": "impl", "target_node_id": "rev"}],
                }
                with self.assertRaises(MissionError) as ctx:
                    sched.create_workflow_mission(
                        repo_root=repo,
                        title="Unsafe Generated",
                        prompt="修改 auth/token.py 鉴权密钥",
                        workflow=unsafe_graph,
                        workflow_source="generated",
                        gate_commands=[("pytest", ["pytest"])],
                    )
                self.assertEqual(ctx.exception.code, "WORKFLOW_POLICY_VIOLATION")
                self.assertEqual(store.list_missions(), [])

                # Unauthorized write when allow_write=False is rejected even for manual graphs
                with self.assertRaises(MissionError) as ctx2:
                    sched.create_workflow_mission(
                        repo_root=repo,
                        title="No Write",
                        prompt="只读排查",
                        workflow=unsafe_graph,
                        allow_write=False,
                    )
                self.assertEqual(ctx2.exception.code, "WORKFLOW_POLICY_VIOLATION")
            finally:
                store.close()

    def test_d2_runtime_risk_escalation_rechecks_independent_reviewer(self) -> None:
        """Planning said low-risk (AG write + AG review), but runtime diff touched protected `auth/token.py`!
        Scheduler MUST re-evaluate eligibility at runtime, block AG self-review, and keep candidate `active`."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            store = NiceStore(root / "nice.db")
            try:
                gate_runner = QualityGateRunner(
                    sandbox_mode="unsandboxed_test_only",
                    require_network_isolation=False,
                )
                sched = WorkflowDagScheduler(
                    store=store,
                    gate_runner=gate_runner,
                    require_sandboxed_gates=False,
                )
                # Planning goal looks completely low-risk ("fix typo in utils.py"), so AG write + AG review passes pre-freeze
                low_risk_graph = {
                    "format_version": 2,
                    "nodes": [
                        _node("impl", "execute", "局部修改", provider="antigravity", execution_mode="modify_code", gate_policy="run"),
                        _node("rev", "review", "同商审阅", provider="antigravity", native_model="gemini-4-neon", review_target="candidate_diff"),
                    ],
                    "edges": [{"edge_id": "e1", "source_node_id": "impl", "target_node_id": "rev"}],
                }
                mission, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="Runtime Risk Escalation",
                    prompt="修复 utils.py 中的 typo",
                    workflow=low_risk_graph,
                    workflow_source="generated",
                    gate_commands=[("py_ok", [sys.executable, "-c", "print('ok')"])],
                )

                review_executor_called = False

                async def _exec(m_rec, spec, sources, cwd: Path):
                    nonlocal review_executor_called
                    if spec.node_id == "impl":
                        # Sneakily edit a protected path `auth/token.py`!
                        (cwd / "auth" / "token.py").write_text("SECRET = 'escalated'\n", encoding="utf-8")
                        return WorkflowNodeExecutionResult(output_text="updated file")
                    review_executor_called = True
                    return WorkflowNodeExecutionResult(output_text='{"verdict":"REVIEW_PASS","approved":true}')

                asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))

                # Candidate must be marked high-risk & NOT ready_to_merge
                cands = store.list_workflow_candidates(mission.mission_id)
                self.assertEqual(len(cands), 1)
                cand = cands[0]
                self.assertTrue(cand.is_high_risk)
                self.assertIn("auth/token.py", json.loads(cand.protected_paths_touched_json))
                self.assertEqual(cand.status, "active")

                # Authorize protected path and re-run review node -> scheduler MUST STILL reject AG self-review!
                from nice.core.workflow_candidates import authorize_candidate_protected_paths

                authorize_candidate_protected_paths(
                    store,
                    mission.mission_id,
                    cand.candidate_id,
                    approved=True,
                )
                # Resume workflow -> `impl` finishes and advances to `rev`, which MUST reject AG self-review!
                asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))

                nodes_after = {n.node_id: n for n in store.list_latest_workflow_node_runs(mission.mission_id)}
                self.assertFalse(review_executor_called)
                self.assertEqual(nodes_after["rev"].status, "awaiting_human")
                self.assertEqual(nodes_after["rev"].error_code, "INDEPENDENT_REVIEWER_UNAVAILABLE")
                self.assertTrue(json.loads(nodes_after["rev"].output_json).get("runtime_risk_escalated"))

                cands_after = store.list_workflow_candidates(mission.mission_id)
                self.assertEqual(cands_after[0].status, "active")

                events = store.list_mission_events(mission.mission_id)
                self.assertTrue(any(e.kind == "workflow_runtime_risk_escalated" for e in events))
            finally:
                store.close()

    def test_d1_worker_preview_rpc_and_auto_route_feature_flag_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "worker.db"
            worker = WorkflowWorkerServer(
                unsafe_test_db=db_path,
                default_mock_mode=True,
                enable_live_discovery=False,
                in_stream=io.BytesIO(),
                out_stream=io.BytesIO(),
            )
            worker._loop = asyncio.new_event_loop()
            try:
                worker._handle_request(1, "bind_workspace", {"repo_path": str(repo)})

                # 1. Read-only preview_workflow_route RPC
                prev = worker._handle_request(
                    2,
                    "preview_workflow_route",
                    {
                        "goal": "修复 utils.py 的 typo",
                        "gate_commands": [["pytest"]],
                    },
                )
                self.assertFalse(prev["auto_route_enabled"])
                self.assertEqual(prev["route"]["template_id"], "lean")
                self.assertEqual(prev["route"]["estimated_node_count"], 2)

                # 2. Default NICE_AUTO_ROUTE=0 -> start_mission(auto_route_mode="auto") safely falls back to 4-stage
                with patch.dict(os.environ, {AUTO_ROUTE_ENV: "0"}, clear=False):
                    with patch.object(worker, "_spawn_dag_mission_task", lambda *a, **k: None):
                        res_default = worker._handle_request(
                            3,
                            "start_mission",
                            {
                                "repo_path": str(repo),
                                "goal": "修复 utils.py 的 typo",
                                "auto_route_mode": "auto",
                                "gate_commands": [["pytest"]],
                                "mock_mode": True,
                            },
                        )
                self.assertEqual(len(res_default["workflow_run"]["nodes"]), 4)

                # 3. NICE_AUTO_ROUTE=1 -> start_mission(auto_route_mode="auto") routes to Lean (2 nodes)
                with patch.dict(os.environ, {AUTO_ROUTE_ENV: "1"}, clear=False):
                    with patch.object(worker, "_spawn_dag_mission_task", lambda *a, **k: None):
                        res_auto = worker._handle_request(
                            4,
                            "start_mission",
                            {
                                "repo_path": str(repo),
                                "goal": "修复 utils.py 的 typo",
                                "auto_route_mode": "auto",
                                "gate_commands": [["pytest"]],
                                "mock_mode": True,
                            },
                        )
                self.assertEqual(len(res_auto["workflow_run"]["nodes"]), 2)
                self.assertEqual(
                    [n["node_id"] for n in res_auto["workflow_run"]["nodes"]],
                    ["node_implement", "node_code_review"],
                )

                # 4. P1-2 & P2-7: Production `generate_workflow_dag` RPC + strict bool/workspace validation
                gen_out = worker._handle_request(
                    5,
                    "generate_workflow_dag",
                    {
                        "repo_path": str(repo),
                        "goal": "并行拆分前端和后端模块实现功能",
                        "allow_write": True,
                        "gate_commands": [["pytest"]],
                        "mock_mode": True,
                    },
                )
                self.assertTrue(gen_out["ok"])
                self.assertEqual(gen_out["calls_used"], 1)

                from nice.desktop_workflow_worker import WorkerProtocolError

                with self.assertRaises(WorkerProtocolError) as bool_err:
                    worker._handle_request(
                        6,
                        "preview_workflow_route",
                        {"repo_path": str(repo), "goal": "修复 typo", "allow_write": "false"},
                    )
                self.assertEqual(bool_err.exception.code, "INVALID_PARAMS")

                with self.assertRaises(WorkerProtocolError) as ws_err:
                    worker._handle_request(
                        7,
                        "preview_workflow_route",
                        {"repo_path": str(root / "other_repo"), "goal": "修复 typo"},
                    )
                self.assertEqual(ws_err.exception.code, "WORKSPACE_MISMATCH")

                # 5. P2-9: Failed live provider probe must mark fallback models as available=False
                worker._enable_live_discovery = True
                worker._default_mock_mode = False
                worker._loop.close()
                worker._start_async_loop()
                with patch(
                    "nice.desktop_workflow_worker.discover_provider_capabilities",
                    side_effect=RuntimeError("probe failed"),
                ) as discover:
                    probed_cat, _ = worker._build_models_catalog(repo, mock_mode=False)
                discover.assert_awaited_once_with(repo, timeout_s=25.0)
                self.assertTrue(len(probed_cat) >= 3)
                self.assertTrue(all(entry["available"] is False for entry in probed_cat))
            finally:
                if worker._store is not None:
                    worker._store.close()
                if worker._loop_thread is not None and worker._loop is not None:
                    worker._loop.call_soon_threadsafe(worker._loop.stop)
                    worker._loop_thread.join(timeout=2.0)
                elif worker._loop is not None:
                    worker._loop.close()

    def test_d2_node_instruction_high_risk_and_rule5_blocks_intermediate_ready_to_merge(self) -> None:
        """P1-5 & P1-6:
        - High-risk triggered via node instructions propagates to candidate/review/merge even on benign diff.
        - Rule 5 non-deliverable graph (terminal write missing L3) MUST NOT promote intermediate candidate to ready_to_merge.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            store = NiceStore(root / "nice.db")
            try:
                gate_runner = QualityGateRunner(
                    sandbox_mode="unsandboxed_test_only",
                    require_network_isolation=False,
                )
                sched = WorkflowDagScheduler(
                    store=store,
                    gate_runner=gate_runner,
                    require_sandboxed_gates=False,
                )
                # Case A: Goal looks benign, diff edits utils.py, but node instructions mention `auth/token.py`
                g_instr_high = {
                    "format_version": 2,
                    "nodes": [
                        _node(
                            "impl",
                            "execute",
                            "实现",
                            provider="antigravity",
                            execution_mode="modify_code",
                            instructions="注意关联检查 auth/token.py 权限逻辑",
                        ),
                        _node(
                            "rev",
                            "review",
                            "同商审阅",
                            provider="antigravity",
                            native_model="gemini-4-neon",
                            review_target="candidate_diff",
                        ),
                    ],
                    "edges": [{"edge_id": "e1", "source_node_id": "impl", "target_node_id": "rev"}],
                }
                m_a, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="Instruction High Risk",
                    prompt="调整 utils.py 返回值",
                    workflow=g_instr_high,
                    gate_commands=[("py_ok", [sys.executable, "-c", "print('ok')"])],
                )

                async def _exec_a(m_rec, spec, sources, cwd: Path):
                    if spec.node_id == "impl":
                        (cwd / "utils.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
                        return WorkflowNodeExecutionResult(output_text="done")
                    return WorkflowNodeExecutionResult(output_text='{"verdict":"REVIEW_PASS","approved":true}')

                asyncio.run(sched.run_workflow(m_a.mission_id, node_executor=_exec_a))
                cands_a = store.list_workflow_candidates(m_a.mission_id)
                self.assertEqual(len(cands_a), 1)
                self.assertTrue(cands_a[0].is_high_risk)
                nodes_a = {n.node_id: n for n in store.list_latest_workflow_node_runs(m_a.mission_id)}
                self.assertEqual(nodes_a["rev"].status, "awaiting_human")
                self.assertEqual(nodes_a["rev"].error_code, "INDEPENDENT_REVIEWER_UNAVAILABLE")

                # Case B: Intermediate write has L3 review, but final write lacks L3 -> policy_deliverable=False
                # Even if intermediate L3 approves, candidate MUST stay `active` (never `ready_to_merge`).
                g_partial_l3 = {
                    "format_version": 2,
                    "nodes": [
                        _node("w1", "execute", "中间写", provider="antigravity", execution_mode="modify_code", gate_policy="run"),
                        _node("rev1", "review", "中间审阅", provider="codex", review_target="candidate_diff"),
                        _node("w2", "execute", "最终写无终审", provider="antigravity", execution_mode="modify_code", gate_policy="run"),
                    ],
                    "edges": [
                        {"edge_id": "e1", "source_node_id": "w1", "target_node_id": "rev1"},
                        {"edge_id": "e2", "source_node_id": "w1", "target_node_id": "w2"},
                    ],
                }
                m_b, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="Rule 5 Non-Deliverable",
                    prompt="修复 utils.py 文案",
                    workflow=g_partial_l3,
                    gate_commands=[("py_ok", [sys.executable, "-c", "print('ok')"])],
                )

                async def _exec_b(m_rec, spec, sources, cwd: Path):
                    if spec.node_id == "w1":
                        (cwd / "utils.py").write_text("def greet() -> str:\n    return 'v1'\n", encoding="utf-8")
                        return WorkflowNodeExecutionResult(output_text="w1 done")
                    if spec.node_id == "w2":
                        (cwd / "utils.py").write_text("def greet() -> str:\n    return 'v2'\n", encoding="utf-8")
                        return WorkflowNodeExecutionResult(output_text="w2 done")
                    c_id = next((s.get("candidate_id") for s in sources if s.get("kind") == "candidate_diff"), None)
                    c_obj = store.get_workflow_candidate(c_id) if c_id else store.list_workflow_candidates(m_b.mission_id)[0]
                    assert c_obj is not None
                    return WorkflowNodeExecutionResult(
                        output_text=json.dumps(
                            {
                                "verdict": "REVIEW_PASS",
                                "approved": True,
                                "blocking_issues": [],
                                "reviewed_base_sha": c_obj.target_base_commit_sha,
                                "reviewed_head_sha": c_obj.candidate_head_sha,
                                "full_diff_reviewed": True,
                            }
                        )
                    )

                asyncio.run(sched.run_workflow(m_b.mission_id, node_executor=_exec_b))
                cands_b = store.list_workflow_candidates(m_b.mission_id)
                self.assertTrue(len(cands_b) >= 1)
                self.assertTrue(all(c.status != "ready_to_merge" for c in cands_b))

                # P1-3: Candidate panel formal review AND merge precondition validation MUST ALSO obey Rule 5!
                from nice.core.workflow_candidates import run_candidate_review

                wf_b = store.get_workflow_run(m_b.mission_id)
                assert wf_b is not None
                w1_cand = next(c for c in cands_b if c.node_id == "w1")

                async def _panel_approve(*_args, **_kwargs):
                    return {
                        "verdict": "REVIEW_PASS",
                        "approved": True,
                        "blocking_issues": [],
                        "reviewed_base_sha": w1_cand.target_base_commit_sha,
                        "reviewed_head_sha": w1_cand.candidate_head_sha,
                        "full_diff_reviewed": True,
                    }

                asyncio.run(
                    run_candidate_review(
                        store,
                        m_b,
                        wf_b,
                        w1_cand.candidate_id,
                        reviewer_provider="codex",
                        reviewer_model="gpt-6.2-sol",
                        review_executor=_panel_approve,
                        require_sandboxed_gates=False,
                    )
                )
                w1_after_panel = store.get_workflow_candidate(w1_cand.candidate_id)
                assert w1_after_panel is not None
                self.assertEqual(w1_after_panel.status, "active")

                with self.assertRaises(MissionError) as merge_err:
                    sched.merge_service.validate_candidate_merge_preconditions(m_b.mission_id, w1_cand.candidate_id)
                self.assertEqual(merge_err.exception.code, "WORKFLOW_NOT_DELIVERABLE")
            finally:
                store.close()

    def test_d2_non_mock_planner_adapter_lifecycle_persisted_cap_refund_and_start_workspace_guard(self) -> None:
        """Dot P1-1, P1-2, P1-4, P1-5 & P2 checks:
        - Non-mock production planner path runs real adapter lifecycle: start() -> open_session(READ_ONLY)
          -> run_turn(..., on_before_rpc_send=...) -> close().
        - Init failure BEFORE on_before_rpc_send refunds budget reservation instead of settling/consuming cap.
        - Persisted SQLite planner scope survives worker restart and enforces cumulative <= 2 cap.
        - Planner declared_protected_paths propagate into frozen workflow snapshot.
        - start_mission rejects mismatched repo_path (`WORKSPACE_MISMATCH`) and explicit null booleans.
        """
        from nice.adapters.base import SessionHandle, TurnResult
        from nice.config import ModelProfileName, PermissionMode, Provider
        from nice.desktop_workflow_worker import WorkerProtocolError

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "worker_live_wire.db"

            lifecycle_log: list[str] = []
            mode_state = {"fail_init": True, "reply_idx": 0}

            valid_payload = json.dumps(
                {
                    "workflow": {
                        "format_version": 2,
                        "nodes": [
                            _node("p1", "plan", "方案", provider="antigravity", native_model="gemini-4-neon"),
                            _node("pr1", "review", "独立审方案", provider="codex", review_target="plan"),
                            _node("w1", "execute", "实现", provider="antigravity", execution_mode="modify_code", gate_policy="run"),
                            _node("cr1", "review", "独立终审", provider="codex", review_target="candidate_diff"),
                        ],
                        "edges": [
                            {"edge_id": "e1", "source_node_id": "p1", "target_node_id": "pr1"},
                            {"edge_id": "e2", "source_node_id": "pr1", "target_node_id": "w1"},
                            {"edge_id": "e3", "source_node_id": "w1", "target_node_id": "cr1"},
                        ],
                    },
                    "declared_protected_paths": ["auth/token.py"],
                    "reasons": ["fake_adapter_live_wire"],
                },
                ensure_ascii=False,
            )

            class _FakeProtocolAdapter:
                async def start(self) -> None:
                    lifecycle_log.append("start")
                    if mode_state["fail_init"]:
                        raise RuntimeError("transient_adapter_boot_failure")

                async def open_session(self, **kwargs) -> SessionHandle:
                    lifecycle_log.append(f"open_session:{kwargs['permission_mode'].value}")
                    assert kwargs["permission_mode"] == PermissionMode.READ_ONLY
                    assert kwargs["model_profile"] == ModelProfileName.NEON
                    return SessionHandle(
                        provider=Provider.ANTIGRAVITY,
                        native_session_id="sess_fake_1",
                        cwd=kwargs["cwd"],
                        model_profile=ModelProfileName.NEON,
                        native_model="gemini-4-neon",
                        reasoning_level="medium",
                    )

                async def run_turn(self, session, prompt, *, on_event, on_approval, on_before_rpc_send=None, timeout_s=45.0):
                    lifecycle_log.append("before_rpc_send")
                    if on_before_rpc_send is not None:
                        on_before_rpc_send()
                    lifecycle_log.append("run_turn")
                    mode_state["reply_idx"] += 1
                    return TurnResult(
                        provider=Provider.ANTIGRAVITY,
                        model_profile=ModelProfileName.NEON,
                        native_session_id=session.native_session_id,
                        status="completed",
                        text=valid_payload,
                        duration_s=0.01,
                    )

                async def close(self, grace_s: float = 3.0) -> None:
                    lifecycle_log.append("close")

            # Worker #1: non-mock mode with fake protocol adapter
            w1 = WorkflowWorkerServer(
                unsafe_test_db=db_path,
                default_mock_mode=False,
                enable_live_discovery=False,
                planner_adapter_factory=_FakeProtocolAdapter,
                in_stream=io.BytesIO(),
                out_stream=io.BytesIO(),
            )
            try:
                w1._handle_request(1, "bind_workspace", {"repo_path": str(repo)})

                # Explicit null boolean must be rejected (P2-#7)
                with self.assertRaises(WorkerProtocolError) as null_err:
                    w1._handle_request(
                        2,
                        "preview_workflow_route",
                        {"repo_path": str(repo), "goal": "修复 typo", "allow_write": None},
                    )
                self.assertEqual(null_err.exception.code, "INVALID_PARAMS")

                # start_mission must reject mismatched repo_path (P1-5)
                with self.assertRaises(WorkerProtocolError) as m_ws_err:
                    w1._handle_request(
                        3,
                        "start_mission",
                        {"repo_path": str(root / "other_repo"), "goal": "修复 typo"},
                    )
                self.assertEqual(m_ws_err.exception.code, "WORKSPACE_MISMATCH")

                # First call fails in start() BEFORE on_before_rpc_send -> close() MUST run & reservation refunded!
                res_init_fail = w1._handle_request(
                    4,
                    "generate_workflow_dag",
                    {
                        "repo_path": str(repo),
                        "goal": "调整 utils.py 辅助函数",
                        "allow_write": True,
                        "gate_commands": [["pytest"]],
                    },
                )
                self.assertFalse(res_init_fail["ok"])
                self.assertEqual(res_init_fail["calls_used"], 0)
                self.assertEqual(lifecycle_log.count("start"), lifecycle_log.count("close"))
                assert w1._store is not None
                # Planner scope must NOT pollute normal list_missions()
                self.assertEqual(w1._store.list_missions(), [])

                # Now let adapter succeed -> consumes 1 persisted dispatched/settled reservation!
                mode_state["fail_init"] = False
                res_ok = w1._handle_request(
                    5,
                    "generate_workflow_dag",
                    {
                        "repo_path": str(repo),
                        "goal": "调整 utils.py 辅助函数",
                        "allow_write": True,
                        "gate_commands": [["pytest"]],
                    },
                )
                self.assertTrue(res_ok["ok"], msg=repr(res_ok))
                self.assertEqual(res_ok["calls_used"], 1)
                self.assertIn("open_session:read_only", lifecycle_log)
                self.assertIn("before_rpc_send", lifecycle_log)
                self.assertIn("close", lifecycle_log)
                self.assertIn("auth/token.py", res_ok["decision"]["matched_protected_paths"])
            finally:
                if w1._store is not None:
                    w1._store.close()

            # Worker #2 (simulated restart on same SQLite DB): persisted count is 1!
            # Calling start_mission(auto_route_mode="on_demand") consumes call #2 & freezes declared_protected_paths.
            w2 = WorkflowWorkerServer(
                unsafe_test_db=db_path,
                default_mock_mode=False,
                enable_live_discovery=False,
                planner_adapter_factory=_FakeProtocolAdapter,
                in_stream=io.BytesIO(),
                out_stream=io.BytesIO(),
            )
            try:
                w2._handle_request(10, "bind_workspace", {"repo_path": str(repo)})
                with patch.dict(os.environ, {AUTO_ROUTE_ENV: "1"}, clear=False):
                    with patch.object(w2, "_spawn_dag_mission_task", lambda *a, **k: None):
                        started = w2._handle_request(
                            11,
                            "start_mission",
                            {
                                "repo_path": str(repo),
                                "goal": "调整 utils.py 辅助函数",
                                "auto_route_mode": "on_demand",
                                "gate_commands": [["pytest"]],
                            },
                        )
                assert w2._store is not None
                m_id = started["summary"]["mission_id"]
                wf_rec = w2._store.get_workflow_run(m_id)
                assert wf_rec is not None
                snap_obj = json.loads(wf_rec.snapshot_json)
                self.assertEqual(snap_obj["planning_risk_level"], "high")
                self.assertIn("auth/token.py", snap_obj["declared_protected_paths"])

                # Call #3 across restart MUST be blocked by persisted cumulative <= 2 cap!
                res_cap = w2._handle_request(
                    12,
                    "generate_workflow_dag",
                    {
                        "repo_path": str(repo),
                        "goal": "调整 utils.py 辅助函数",
                        "allow_write": True,
                        "gate_commands": [["pytest"]],
                    },
                )
                self.assertFalse(res_cap["ok"])
                self.assertEqual(res_cap["calls_used"], 0)
                self.assertEqual(res_cap["error_code"], "PLANNER_GENERATION_LIMIT_EXCEEDED")
            finally:
                if w2._store is not None:
                    w2._store.close()

    def test_d2_incomplete_turn_disabled_budget_cap_and_live_loop_timeout_cleanup(self) -> None:
        """Dot Round-2 P1-1 & P1-2 verification:
        - Cancelled / incomplete turns are rejected cleanly and always run adapter.close().
        - Even when BudgetPolicy(enabled=False) skips budget_reservations, persisted node_telemetry
          still enforces the cumulative <= 2 call cap across repeated invocations.
        - Production event-loop timeout actively cancels inner task and waits for adapter.close() + accounting.
        """
        import concurrent.futures
        import threading
        from nice.adapters.base import SessionHandle, TurnResult
        from nice.config import ModelProfileName, PermissionMode, Provider

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "worker_r2.db"

            # 1. Incomplete / cancelled turn rejection + disabled budget enforcement still caps at <= 2
            bad_turn_closes = 0

            class _IncompleteTurnAdapter:
                async def start(self) -> None:
                    return None

                async def open_session(self, **kwargs) -> SessionHandle:
                    return SessionHandle(
                        provider=Provider.ANTIGRAVITY,
                        native_session_id="sess_inc",
                        cwd=kwargs["cwd"],
                        model_profile=ModelProfileName.NEON,
                        native_model="gemini-4-neon",
                        reasoning_level="medium",
                    )

                async def run_turn(self, session, prompt, *, on_event, on_approval, on_before_rpc_send=None, timeout_s=45.0):
                    if on_before_rpc_send is not None:
                        on_before_rpc_send()
                    return TurnResult(
                        provider=Provider.ANTIGRAVITY,
                        model_profile=ModelProfileName.NEON,
                        native_session_id=session.native_session_id,
                        status="cancelled",
                        text='{"format_version": 2, "nodes": [], "edges": []}',
                        duration_s=0.01,
                        output_incomplete=True,
                    )

                async def close(self, grace_s: float = 3.0) -> None:
                    nonlocal bad_turn_closes
                    bad_turn_closes += 1

            w_disabled = WorkflowWorkerServer(
                unsafe_test_db=db_path,
                default_mock_mode=False,
                enable_live_discovery=False,
                planner_adapter_factory=_IncompleteTurnAdapter,
                in_stream=io.BytesIO(),
                out_stream=io.BytesIO(),
            )
            try:
                w_disabled._handle_request(1, "bind_workspace", {"repo_path": str(repo)})
                assert w_disabled._dag_scheduler is not None
                # Disable budget enforcement completely (try_reserve inserts 0 reservation rows)
                w_disabled._dag_scheduler.budget_manager.policy = BudgetPolicy(enabled=False)

                r1 = w_disabled._handle_request(
                    2,
                    "generate_workflow_dag",
                    {
                        "repo_path": str(repo),
                        "goal": "测试无预算开关下的 2 次上限",
                        "allow_write": True,
                        "gate_commands": [["pytest"]],
                    },
                )
                self.assertFalse(r1["ok"])
                self.assertEqual(r1["calls_used"], 2)
                self.assertEqual(bad_turn_closes, 2)

                # Second invocation MUST immediately hit persisted <= 2 cap via node_telemetry (0 extra calls)
                r2 = w_disabled._handle_request(
                    3,
                    "generate_workflow_dag",
                    {
                        "repo_path": str(repo),
                        "goal": "测试无预算开关下的 2 次上限",
                        "allow_write": True,
                        "gate_commands": [["pytest"]],
                    },
                )
                self.assertFalse(r2["ok"])
                self.assertEqual(r2["calls_used"], 0)
                self.assertEqual(bad_turn_closes, 2)
                self.assertEqual(r2["error_code"], "PLANNER_GENERATION_LIMIT_EXCEEDED")
            finally:
                if w_disabled._store is not None:
                    w_disabled._store.close()

            # 2. Production background event-loop timeout cancels inner coroutine AND waits for close() + accounting
            timeout_closed = threading.Event()

            class _SlowHangingAdapter:
                async def start(self) -> None:
                    return None

                async def open_session(self, **kwargs) -> SessionHandle:
                    return SessionHandle(
                        provider=Provider.ANTIGRAVITY,
                        native_session_id="sess_slow",
                        cwd=kwargs["cwd"],
                        model_profile=ModelProfileName.NEON,
                        native_model="gemini-4-neon",
                        reasoning_level="medium",
                    )

                async def run_turn(self, session, prompt, *, on_event, on_approval, on_before_rpc_send=None, timeout_s=45.0):
                    if on_before_rpc_send is not None:
                        on_before_rpc_send()
                    await asyncio.sleep(30.0)
                    return TurnResult(
                        provider=Provider.ANTIGRAVITY,
                        model_profile=ModelProfileName.NEON,
                        native_session_id=session.native_session_id,
                        status="completed",
                        text="{}",
                        duration_s=30.0,
                    )

                async def close(self, grace_s: float = 3.0) -> None:
                    await asyncio.sleep(0.05)
                    timeout_closed.set()

            bg_loop = asyncio.new_event_loop()
            loop_thread = threading.Thread(target=bg_loop.run_forever, daemon=True)
            loop_thread.start()
            w_to = WorkflowWorkerServer(
                unsafe_test_db=root / "worker_timeout.db",
                default_mock_mode=False,
                enable_live_discovery=False,
                planner_adapter_factory=_SlowHangingAdapter,
                in_stream=io.BytesIO(),
                out_stream=io.BytesIO(),
            )
            w_to._loop = bg_loop
            w_to._planner_rpc_timeout_s = 0.25
            try:
                from nice.desktop_workflow_worker import WorkerProtocolError

                w_to._handle_request(1, "bind_workspace", {"repo_path": str(repo)})
                with self.assertRaises(WorkerProtocolError) as to_ok_err:
                    w_to._handle_request(
                        2,
                        "generate_workflow_dag",
                        {
                            "repo_path": str(repo),
                            "goal": "测试生产事件循环超时清理",
                            "allow_write": True,
                            "gate_commands": [["pytest"]],
                        },
                    )
                self.assertEqual(to_ok_err.exception.code, "PLANNER_TIMEOUT")
                # By the time _handle_request raises PLANNER_TIMEOUT, adapter.close() and accounting MUST have finished!
                self.assertTrue(timeout_closed.is_set())
                assert w_to._store is not None
                scope_id = w_to._derive_planner_scope_id(
                    w_to._bound_common_dir, "测试生产事件循环超时清理", True
                )
                self.assertEqual(w_to._store.get_planner_calls_used(scope_id, 1), 1)
                res_rows = w_to._store.list_budget_reservations(scope_id)
                self.assertEqual(len(res_rows), 1)
                self.assertEqual(res_rows[0].status, "settled")
                tel_rows = w_to._store.list_node_telemetry(scope_id)
                self.assertEqual(len(tel_rows), 1)
                self.assertEqual(tel_rows[0].error_category, "planner_cancelled")

                # 3. Pre-dispatch durable count under disabled budget: persisted BEFORE RPC returns / even without telemetry!
                assert w_to._dag_scheduler is not None
                w_to._dag_scheduler.budget_manager.policy = BudgetPolicy(enabled=False)
                seen_durable_before_return: list[int] = []

                class _CheckDurableMidTurnAdapter:
                    async def start(self) -> None:
                        return None

                    async def open_session(self, **kwargs) -> SessionHandle:
                        return SessionHandle(
                            provider=Provider.ANTIGRAVITY,
                            native_session_id="sess_dur",
                            cwd=kwargs["cwd"],
                            model_profile=ModelProfileName.NEON,
                            native_model="gemini-4-neon",
                            reasoning_level="medium",
                        )

                    async def run_turn(self, session, prompt, *, on_event, on_approval, on_before_rpc_send=None, timeout_s=45.0):
                        if on_before_rpc_send is not None:
                            on_before_rpc_send()
                        # Right after send boundary (BEFORE finally / telemetry), SQLite plan_rounds MUST already be persisted!
                        assert w_to._store is not None
                        sc = w_to._derive_planner_scope_id(w_to._bound_common_dir, "测试崩溃前发送边界落库", True)
                        dur_count = w_to._store.get_planner_calls_used(sc, 1)
                        seen_durable_before_return.append(dur_count)
                        # Telemetry for THIS attempt has not been written yet (so tel_count == dur_count - 1)
                        self.assertEqual(len(w_to._store.list_node_telemetry(sc)), dur_count - 1)
                        raise RuntimeError("simulated_mid_rpc_failure")

                    async def close(self, grace_s: float = 3.0) -> None:
                        return None

                w_to._planner_adapter_factory = _CheckDurableMidTurnAdapter
                w_to._planner_rpc_timeout_s = 5.0
                res_dur = w_to._handle_request(
                    3,
                    "generate_workflow_dag",
                    {
                        "repo_path": str(repo),
                        "goal": "测试崩溃前发送边界落库",
                        "allow_write": True,
                        "gate_commands": [["pytest"]],
                    },
                )
                self.assertFalse(res_dur["ok"])
                self.assertEqual(seen_durable_before_return, [1, 2])
                sc_dur = w_to._derive_planner_scope_id(w_to._bound_common_dir, "测试崩溃前发送边界落库", True)
                self.assertEqual(w_to._store.get_planner_calls_used(sc_dur, 1), 2)

                # 4. Cleanup exceeding `cleanup_wait_s` MUST return PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED (not ordinary timeout)
                unblock_close = threading.Event()
                stuck_close_done = threading.Event()

                class _StuckCloseAdapter:
                    async def start(self) -> None:
                        return None

                    async def open_session(self, **kwargs) -> SessionHandle:
                        return SessionHandle(
                            provider=Provider.ANTIGRAVITY,
                            native_session_id="sess_stuck",
                            cwd=kwargs["cwd"],
                            model_profile=ModelProfileName.NEON,
                            native_model="gemini-4-neon",
                            reasoning_level="medium",
                        )

                    async def run_turn(self, session, prompt, *, on_event, on_approval, on_before_rpc_send=None, timeout_s=45.0):
                        if on_before_rpc_send is not None:
                            on_before_rpc_send()
                        await asyncio.sleep(30.0)
                        return TurnResult(
                            provider=Provider.ANTIGRAVITY,
                            model_profile=ModelProfileName.NEON,
                            native_session_id=session.native_session_id,
                            status="completed",
                            text="{}",
                            duration_s=30.0,
                        )

                    async def close(self, grace_s: float = 3.0) -> None:
                        try:
                            while not unblock_close.is_set():
                                await asyncio.sleep(0.02)
                        finally:
                            stuck_close_done.set()

                w_to._planner_adapter_factory = _StuckCloseAdapter
                w_to._planner_rpc_timeout_s = 0.15
                w_to._planner_cleanup_wait_s = 0.15
                try:
                    with self.assertRaises(WorkerProtocolError) as unconf_err:
                        w_to._handle_request(
                            4,
                            "generate_workflow_dag",
                            {
                                "repo_path": str(repo),
                                "goal": "测试清理超时未确认错误码",
                                "allow_write": True,
                                "gate_commands": [["pytest"]],
                            },
                        )
                    self.assertEqual(unconf_err.exception.code, "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED")
                finally:
                    unblock_close.set()
                    stuck_close_done.wait(timeout=2.0)
                    time.sleep(0.05)

                # 5. Cleanup throwing during cancel (e.g. settle() raises DB error) MUST NOT skip telemetry
                # and MUST return PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED (never pretend accounting succeeded).
                w_to._dag_scheduler.budget_manager.policy = BudgetPolicy(enabled=True)
                w_to._planner_adapter_factory = _SlowHangingAdapter
                w_to._planner_rpc_timeout_s = 0.15
                w_to._planner_cleanup_wait_s = 2.0
                with patch.object(
                    w_to._dag_scheduler.budget_manager,
                    "settle",
                    side_effect=RuntimeError("simulated_settle_db_error"),
                ):
                    with self.assertRaises(WorkerProtocolError) as cleanup_err:
                        w_to._handle_request(
                            5,
                            "generate_workflow_dag",
                            {
                                "repo_path": str(repo),
                                "goal": "测试取消后清理抛错",
                                "allow_write": True,
                                "gate_commands": [["pytest"]],
                            },
                        )
                self.assertEqual(cleanup_err.exception.code, "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED")
                self.assertIn("simulated_settle_db_error", str(cleanup_err.exception))
                sc_err = w_to._derive_planner_scope_id(w_to._bound_common_dir, "测试取消后清理抛错", True)
                tel_err_rows = w_to._store.list_node_telemetry(sc_err)
                self.assertEqual(len(tel_err_rows), 1)
                self.assertEqual(tel_err_rows[0].error_category, "planner_cancelled")

                # 6. settle() returning (False, reason) during cancel MUST ALSO be treated as cleanup failure
                # (still writes telemetry, returns PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED, never reports ok).
                with patch.object(
                    w_to._dag_scheduler.budget_manager,
                    "settle",
                    return_value=(False, "stale_generation_or_missing_row"),
                ):
                    with self.assertRaises(WorkerProtocolError) as settle_false_err:
                        w_to._handle_request(
                            6,
                            "generate_workflow_dag",
                            {
                                "repo_path": str(repo),
                                "goal": "测试取消后settle返回False",
                                "allow_write": True,
                                "gate_commands": [["pytest"]],
                            },
                        )
                self.assertEqual(settle_false_err.exception.code, "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED")
                self.assertIn("stale_generation_or_missing_row", str(settle_false_err.exception))
                sc_sf = w_to._derive_planner_scope_id(w_to._bound_common_dir, "测试取消后settle返回False", True)
                self.assertEqual(len(w_to._store.list_node_telemetry(sc_sf)), 1)

                # 7. refund_if_undispatched() returning (False, reason) during undispatched cancel MUST fail cleanup
                class _SlowStartUndispatchedAdapter:
                    async def start(self) -> None:
                        await asyncio.sleep(30.0)

                    async def close(self, grace_s: float = 3.0) -> None:
                        return None

                w_to._planner_adapter_factory = _SlowStartUndispatchedAdapter
                with patch.object(
                    w_to._dag_scheduler.budget_manager,
                    "refund_if_undispatched",
                    return_value=(False, "refund_row_conflict"),
                ):
                    with self.assertRaises(WorkerProtocolError) as refund_false_err:
                        w_to._handle_request(
                            7,
                            "generate_workflow_dag",
                            {
                                "repo_path": str(repo),
                                "goal": "测试未发送取消refund返回False",
                                "allow_write": True,
                                "gate_commands": [["pytest"]],
                            },
                        )
                self.assertEqual(refund_false_err.exception.code, "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED")
                self.assertIn("refund_row_conflict", str(refund_false_err.exception))
                sc_rf = w_to._derive_planner_scope_id(w_to._bound_common_dir, "测试未发送取消refund返回False", True)
                self.assertEqual(len(w_to._store.list_node_telemetry(sc_rf)), 1)

                # 8. adapter.close() throwing during cancel MUST NOT trigger a retry loop; accounting runs once,
                # telemetry is written, and worker returns PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED.
                close_fail_starts: list[int] = []

                class _CloseThrowsOnCancelAdapter:
                    async def start(self) -> None:
                        close_fail_starts.append(1)

                    async def open_session(self, **kwargs) -> SessionHandle:
                        return SessionHandle(
                            provider=Provider.ANTIGRAVITY,
                            native_session_id="sess_close_throw",
                            cwd=kwargs["cwd"],
                            model_profile=ModelProfileName.NEON,
                            native_model="gemini-4-neon",
                            reasoning_level="medium",
                        )

                    async def run_turn(self, session, prompt, *, on_event, on_approval, on_before_rpc_send=None, timeout_s=45.0):
                        if on_before_rpc_send is not None:
                            on_before_rpc_send()
                        await asyncio.sleep(30.0)
                        return TurnResult(
                            provider=Provider.ANTIGRAVITY,
                            model_profile=ModelProfileName.NEON,
                            native_session_id=session.native_session_id,
                            status="completed",
                            text="{}",
                            duration_s=30.0,
                        )

                    async def close(self, grace_s: float = 3.0) -> None:
                        raise RuntimeError("simulated_close_crash_on_cancel")

                w_to._planner_adapter_factory = _CloseThrowsOnCancelAdapter
                with self.assertRaises(WorkerProtocolError) as close_throw_err:
                    w_to._handle_request(
                        8,
                        "generate_workflow_dag",
                        {
                            "repo_path": str(repo),
                            "goal": "测试取消时close抛错不重试",
                            "allow_write": True,
                            "gate_commands": [["pytest"]],
                        },
                    )
                self.assertEqual(close_throw_err.exception.code, "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED")
                self.assertIn("simulated_close_crash_on_cancel", str(close_throw_err.exception))
                self.assertEqual(len(close_fail_starts), 1, "Cancelled planner MUST NOT retry after close() failure")
                sc_ct = w_to._derive_planner_scope_id(w_to._bound_common_dir, "测试取消时close抛错不重试", True)
                self.assertEqual(w_to._store.get_planner_calls_used(sc_ct, 1), 1)
                ct_tels = w_to._store.list_node_telemetry(sc_ct)
                self.assertEqual(len(ct_tels), 1)
                self.assertEqual(ct_tels[0].error_category, "planner_cancelled_cleanup_failed")
            finally:
                bg_loop.call_soon_threadsafe(bg_loop.stop)
                loop_thread.join(timeout=2.0)
                bg_loop.close()
                if w_to._store is not None:
                    w_to._store.close()

    def test_pause_after_plan_upgrades_lean_and_init_fail_retry_keeps_second_slot(self) -> None:
        # 1. pause_after_plan_approved=True MUST upgrade a lean-eligible goal to Standard with a plan pause point
        dec_no_pause = route_workflow_template(
            "修复 app.py 里的 typo",
            {"gate_commands": [["pytest"]], "pause_after_plan_approved": False},
            allow_write=True,
        )
        self.assertEqual(dec_no_pause.template_id, "lean")
        self.assertFalse(any(n.kind == "plan" for n in dec_no_pause.graph.nodes))

        dec_with_pause = route_workflow_template(
            "修复 app.py 里的 typo",
            {"gate_commands": [["pytest"]], "pause_after_plan_approved": True},
            allow_write=True,
        )
        self.assertEqual(dec_with_pause.template_id, "standard")
        self.assertIn("pause_after_plan_approved_upgrades_lean_to_standard", dec_with_pause.reasons)
        plan_nodes = [n for n in dec_with_pause.graph.nodes if n.kind == "plan"]
        self.assertEqual(len(plan_nodes), 1)
        self.assertTrue(plan_nodes[0].pause_after_complete)

        # On-demand generation with pause_after_plan_approved=True MUST reject a lean graph without a plan pause node
        lean_json = json.dumps({"workflow": dec_no_pause.graph.to_dict()})
        std_json = json.dumps({"workflow": dec_with_pause.graph.to_dict()})
        od_calls: list[int] = []

        async def _repair_pause_planner(prompt, attempt, prev_errs, on_before_dispatch):
            on_before_dispatch()
            od_calls.append(attempt)
            if attempt == 1:
                return lean_json
            self.assertTrue(any(e.get("code") == "PAUSE_AFTER_PLAN_NODE_MISSING" for e in prev_errs))
            return std_json

        res_pause_od = asyncio.run(
            generate_workflow_dag_on_demand(
                "修复 app.py 里的 typo",
                {"gate_commands": [["pytest"]], "pause_after_plan_approved": True},
                planner_call=_repair_pause_planner,
                allow_write=True,
                gate_commands=[["pytest"]],
            )
        )
        self.assertTrue(res_pause_od.ok)
        self.assertEqual(od_calls, [1, 2])
        assert res_pause_od.decision is not None
        self.assertTrue(any(n.kind == "plan" and n.pause_after_complete for n in res_pause_od.decision.graph.nodes))

        # 2. Init failure (undispatched refund) + same-request retry success MUST NOT consume attempt_no
        # in a way that blocks the remaining 2nd planner slot on a subsequent request!
        with tempfile.TemporaryDirectory(prefix="nice_p4d_retry_slot_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "state.db"
            store = NiceStore(db_path)
            try:
                bm = BudgetManager(store=store, policy=BudgetPolicy(enabled=True))
                scope = store.ensure_planner_scope_mission(
                    "pln_init_retry_slot",
                    repo_root=str(repo),
                    repo_common_dir=str(repo / ".git"),
                    goal="测试初始化失败后保留第2次机会",
                )
                req1_step = {"n": 0}

                async def _init_fail_then_succeed(prompt, attempt, prev_errs, on_before_dispatch):
                    req1_step["n"] += 1
                    if req1_step["n"] == 1:
                        raise RuntimeError("transient_init_failure_before_dispatch")
                    on_before_dispatch()
                    return std_json

                res1 = asyncio.run(
                    generate_workflow_dag_on_demand(
                        "测试初始化失败后保留第2次机会",
                        {"gate_commands": [["pytest"]], "pause_after_plan_approved": True},
                        planner_call=_init_fail_then_succeed,
                        budget_policy=bm.policy,
                        allow_write=True,
                        gate_commands=[["pytest"]],
                        require_budget_context=True,
                        budget_manager=bm,
                        store=store,
                        mission_id=scope.mission_id,
                        owner_generation=scope.owner_generation,
                    )
                )
                self.assertTrue(res1.ok, res1.error_message)
                self.assertEqual(res1.calls_used, 1)
                self.assertEqual(store.get_planner_calls_used(scope.mission_id, scope.owner_generation), 1)

                # Subsequent request STILL has 1 remaining planner call (2nd slot) and MUST succeed cleanly!
                async def _second_request_succeed(prompt, attempt, prev_errs, on_before_dispatch):
                    on_before_dispatch()
                    return std_json

                res2 = asyncio.run(
                    generate_workflow_dag_on_demand(
                        "测试初始化失败后保留第2次机会",
                        {"gate_commands": [["pytest"]], "pause_after_plan_approved": True},
                        planner_call=_second_request_succeed,
                        budget_policy=bm.policy,
                        allow_write=True,
                        gate_commands=[["pytest"]],
                        require_budget_context=True,
                        budget_manager=bm,
                        store=store,
                        mission_id=scope.mission_id,
                        owner_generation=scope.owner_generation,
                    )
                )
                self.assertTrue(res2.ok, f"2nd slot should succeed, got {res2.error_code}: {res2.error_message}")
                self.assertEqual(res2.calls_used, 1)
                self.assertEqual(store.get_planner_calls_used(scope.mission_id, scope.owner_generation), 2)

                # 3rd request MUST hit the 2-call hard limit
                res3 = asyncio.run(
                    generate_workflow_dag_on_demand(
                        "测试初始化失败后保留第2次机会",
                        {"gate_commands": [["pytest"]], "pause_after_plan_approved": True},
                        planner_call=_second_request_succeed,
                        budget_policy=bm.policy,
                        allow_write=True,
                        gate_commands=[["pytest"]],
                        require_budget_context=True,
                        budget_manager=bm,
                        store=store,
                        mission_id=scope.mission_id,
                        owner_generation=scope.owner_generation,
                    )
                )
                self.assertFalse(res3.ok)
                self.assertEqual(res3.error_code, "PLANNER_GENERATION_LIMIT_EXCEEDED")
            finally:
                store.close()

        # 3. Worker start_mission receiving an existing write graph without a plan node (e.g. Lean)
        # MUST reject when pause_after_plan_approved=True instead of freezing & modifying code directly!
        import threading
        import time

        from nice.desktop_workflow_worker import WorkerProtocolError

        with tempfile.TemporaryDirectory(prefix="nice_p4d_start_pause_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "state.db"
            worker = WorkflowWorkerServer(
                unsafe_test_db=db_path,
                default_mock_mode=True,
                in_stream=io.BytesIO(),
                out_stream=io.BytesIO(),
            )
            try:
                worker._handle_request(1, "bind_workspace", {"repo_path": str(repo)})
                with self.assertRaises(WorkerProtocolError) as pause_err:
                    worker._handle_request(
                        2,
                        "start_mission",
                        {
                            "repo_path": str(repo),
                            "goal": "测试已有 Lean 图勾选计划批准后暂停被拒",
                            "workflow": dec_no_pause.graph.to_dict(),
                            "pause_after_plan_approved": True,
                            "gate_commands": [["pytest"]],
                        },
                    )
                self.assertEqual(pause_err.exception.code, "PAUSE_AFTER_PLAN_NODE_MISSING")
                # Must not have persisted/frozen a mission!
                self.assertEqual(worker._store.list_missions(), [])

                # Sync fallback (worker._loop is None) timeout cleanup paths:
                # 3a. Stuck cleanup exceeding grace window MUST NOT re-cancel and MUST return promptly with UNCONFIRMED
                unblock_sync = threading.Event()
                sync_done = threading.Event()
                cancel_counts = {"n": 0}

                async def _stuck_sync_coro() -> str:
                    try:
                        await asyncio.sleep(30.0)
                        return "unexpected"
                    except asyncio.CancelledError:
                        cancel_counts["n"] += 1
                        try:
                            while not unblock_sync.is_set():
                                try:
                                    await asyncio.sleep(0.02)
                                except asyncio.CancelledError:
                                    cancel_counts["n"] += 1
                        finally:
                            sync_done.set()
                        raise

                self.assertIsNone(worker._loop)
                t_start = time.monotonic()
                try:
                    with self.assertRaises(WorkerProtocolError) as sync_stuck_err:
                        worker._run_coro_with_cancel_on_timeout(
                            _stuck_sync_coro(),
                            timeout_s=0.1,
                            cleanup_wait_s=0.12,
                        )
                    elapsed_s = time.monotonic() - t_start
                    self.assertEqual(sync_stuck_err.exception.code, "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED")
                    self.assertLess(elapsed_s, 1.5, "Sync fallback must not hang past cleanup_wait_s")
                    self.assertEqual(cancel_counts["n"], 1, "Sync fallback must NOT cancel a second time on grace expiry")
                finally:
                    unblock_sync.set()
                    sync_done.wait(timeout=2.0)
                    time.sleep(0.05)

                # 3b. Swallowing CancelledError and returning normally MUST report UNCONFIRMED (never PLANNER_TIMEOUT)
                async def _swallow_cancel_coro() -> str:
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        return "swallowed_and_returned"
                    return "unexpected"

                with self.assertRaises(WorkerProtocolError) as swallow_err:
                    worker._run_coro_with_cancel_on_timeout(
                        _swallow_cancel_coro(),
                        timeout_s=0.1,
                        cleanup_wait_s=1.0,
                    )
                self.assertEqual(swallow_err.exception.code, "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED")

                # 3c. Clean cancellation on sync fallback reports PLANNER_TIMEOUT
                async def _clean_cancel_coro() -> str:
                    await asyncio.sleep(30.0)
                    return "never"

                with self.assertRaises(WorkerProtocolError) as clean_err:
                    worker._run_coro_with_cancel_on_timeout(
                        _clean_cancel_coro(),
                        timeout_s=0.1,
                        cleanup_wait_s=1.0,
                    )
                self.assertEqual(clean_err.exception.code, "PLANNER_TIMEOUT")
            finally:
                if worker._store is not None:
                    worker._store.close()


if __name__ == "__main__":
    unittest.main()

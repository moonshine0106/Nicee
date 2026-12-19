"""Phase 4D Autonomous Workflow Planner: deterministic routing, on-demand DAG generation, and pre-freeze policy gate.

Pure Python 3.13 stdlib module implementing:
- Phase 4D.1: Deterministic 0-LLM-call template routing (`lean` / `standard` / `deep` / `readonly`)
  with Codex soft-headroom awareness (`usedPercent >= 80%`) and independent reviewer validation.
- Phase 4D.2: On-demand read-only DAG generation capped strictly at <= 2 calls (1 generate + at most
  1 structured-error self-repair), integrated with `BudgetManager` reservations and `node_telemetry`.
- Phase 4D.2: Mandatory pre-freeze policy gate `validate_generated_workflow_policy(...)` enforcing
  all 5 security & delivery invariants before freezing `WorkflowRunRecord`.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import inspect
import json
import os
import time
from typing import Any, Awaitable, Callable, Iterable, Sequence
import uuid

from nice.adapters.base import MissionError
from nice.adapters.registry import ACTIVE_PROVIDERS, DSH_OPENKODO_1214, get_provider_spec
from nice.config import (
    APPROVED_PROFILES,
    DEFAULT_PROTECTED_PATH_PATTERNS,
    ModelProfileName,
    Provider,
)
from nice.core.approval import _matches_protected_pattern, _strip_dot_slash
from nice.core.budget import BudgetManager, BudgetPolicy, make_budget_scope_key
from nice.core.models import (
    NodeTelemetryRecord,
    ObservationKind,
    ProviderQuotaSnapshotRecord,
    utc_now_iso,
)
from nice.core.store import NiceStore
from nice.core.workflow_candidates import compute_eligible_reviewer_providers
from nice.core.workflow_graph import (
    DEFAULT_REWORK_ROUNDS,
    VALID_REASONING_LEVELS,
    WorkflowGraphSnapshot,
    WorkflowNodeModel,
    WorkflowNodeSpec,
    apply_pause_after_plan_to_graph,
    parse_and_validate_workflow_graph,
)
from nice.core.workflow_policy import (
    _classify_mission_risk_and_protected,
    _extract_candidate_paths,
    extract_single_json_object,
    matches_protected_paths,
)

AUTO_ROUTE_ENV = "NICE_AUTO_ROUTE"
MAX_PLANNER_GENERATION_CALLS = 2

_DEEP_COMPLEXITY_KEYWORDS: tuple[str, ...] = (
    "架构",
    "跨模块",
    "多模块",
    "全局重构",
    "重写",
    "状态机",
    "并发锁",
    "事务",
    "安全",
    "权限",
    "鉴权",
    "认证",
    "迁移",
    "支付",
    "加密",
    "schema",
    "architecture",
    "cross-module",
    "multi-module",
    "rewrite",
    "migration",
    "security",
    "concurrency",
    "transaction",
)

_LEAN_LOCAL_KEYWORDS: tuple[str, ...] = (
    "typo",
    "拼写",
    "错别字",
    "注释",
    "docstring",
    "文案",
    "单测",
    "单元测试",
    "unit test",
    "add test",
    "边界测试",
    "小修复",
    "修复",
    "fix ",
    "bugfix",
    "hotfix",
    "format",
    "lint",
    "rename",
    "重命名",
)

_STANDARD_SCOPE_KEYWORDS: tuple[str, ...] = (
    "新增功能",
    "新功能",
    "实现",
    "支持",
    "重构",
    "优化",
    "feature",
    "implement",
    "refactor",
    "endpoint",
    "api",
    "组件",
    "页面",
)

_ON_DEMAND_TRIGGERS: tuple[str, ...] = (
    "并行",
    "拆分",
    "多子任务",
    "前后端联动",
    "多端",
    "调研并实现",
    "探索并实现",
    "parallel",
    "split into",
    "multi-part",
    "frontend and backend",
    "explore and implement",
)

_DEFAULT_SUPPORTED_REASONING: dict[tuple[str, str], tuple[str, ...]] = {
    ("antigravity", "gemini-4-neon"): ("low", "medium", "high", "xhigh"),
    ("antigravity", "gemini-4-hydrogen"): ("low", "medium", "high"),
    ("codex", "gpt-6.2-sol"): ("low", "medium", "high", "xhigh"),
}


def is_auto_route_enabled() -> bool:
    """Feature flag `NICE_AUTO_ROUTE` (default OFF so existing flows stay untouched)."""
    raw = os.environ.get(AUTO_ROUTE_ENV, "").strip().lower()
    return raw in ("1", "true", "on", "yes")


@dataclass(frozen=True)
class WorkflowPolicyViolation:
    """Single deterministic policy violation produced by `validate_generated_workflow_policy`."""

    code: str
    rule: int
    message: str
    node_ids: tuple[str, ...] = ()
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "rule": int(self.rule),
            "message": self.message,
            "node_ids": list(self.node_ids),
            "severity": self.severity,
        }


@dataclass(frozen=True)
class WorkflowPolicyValidationResult:
    """Result of the 5-rule pre-freeze workflow policy gate."""

    valid: bool
    deliverable: bool
    is_high_risk: bool
    violations: tuple[WorkflowPolicyViolation, ...]
    warnings: tuple[dict[str, Any], ...]
    matched_protected_paths: tuple[str, ...]
    eligible_final_review_providers: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": bool(self.valid),
            "deliverable": bool(self.deliverable),
            "is_high_risk": bool(self.is_high_risk),
            "violations": [v.to_dict() for v in self.violations],
            "warnings": [dict(w) for w in self.warnings],
            "matched_protected_paths": list(self.matched_protected_paths),
            "eligible_final_review_providers": list(self.eligible_final_review_providers),
        }


@dataclass(frozen=True)
class WorkflowRouteDecision:
    """Structured routing decision returned by deterministic router or on-demand generator."""

    template_id: str  # "lean" | "standard" | "deep" | "readonly" | "generated"
    source: str  # "deterministic_template" | "on_demand_generated"
    risk_level: str  # "low" | "medium" | "high"
    is_high_risk: bool
    matched_protected_paths: tuple[str, ...]
    reasons: tuple[str, ...]
    warnings: tuple[dict[str, Any], ...]
    requires_human_confirmation: bool
    recommend_on_demand_generation: bool
    deliverable: bool
    allow_write: bool
    codex_quota_pressure: str  # "normal" | "soft_headroom_low" | "hard_blocked" | "unknown"
    independent_reviewer_available: bool
    eligible_final_review_providers: tuple[str, ...]
    estimated_node_count: int
    estimated_calls: int
    graph: WorkflowGraphSnapshot
    policy_validation: WorkflowPolicyValidationResult
    planner_calls_used: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "source": self.source,
            "risk_level": self.risk_level,
            "is_high_risk": bool(self.is_high_risk),
            "matched_protected_paths": list(self.matched_protected_paths),
            "reasons": list(self.reasons),
            "warnings": [dict(w) for w in self.warnings],
            "requires_human_confirmation": bool(self.requires_human_confirmation),
            "recommend_on_demand_generation": bool(self.recommend_on_demand_generation),
            "deliverable": bool(self.deliverable),
            "allow_write": bool(self.allow_write),
            "codex_quota_pressure": self.codex_quota_pressure,
            "independent_reviewer_available": bool(self.independent_reviewer_available),
            "eligible_final_review_providers": list(self.eligible_final_review_providers),
            "estimated_node_count": int(self.estimated_node_count),
            "estimated_calls": int(self.estimated_calls),
            "workflow": self.graph.to_dict(),
            "policy_validation": self.policy_validation.to_dict(),
            "planner_calls_used": int(self.planner_calls_used),
        }


@dataclass(frozen=True)
class OnDemandDagGenerationResult:
    """Outcome of bounded on-demand DAG generation (hard limit <= 2 calls)."""

    ok: bool
    decision: WorkflowRouteDecision | None = None
    fallback_decision: WorkflowRouteDecision | None = None
    calls_used: int = 0
    max_calls: int = MAX_PLANNER_GENERATION_CALLS
    error_code: str = ""
    error_message: str = ""
    violations: tuple[WorkflowPolicyViolation, ...] = ()
    requires_human: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "decision": self.decision.to_dict() if self.decision is not None else None,
            "fallback_decision": self.fallback_decision.to_dict() if self.fallback_decision is not None else None,
            "calls_used": int(self.calls_used),
            "max_calls": int(self.max_calls),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "violations": [v.to_dict() for v in self.violations],
            "requires_human": bool(self.requires_human),
        }


def _default_models_catalog() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for prof in (
        APPROVED_PROFILES[ModelProfileName.NEON],
        APPROVED_PROFILES[ModelProfileName.HYDROGEN],
        APPROVED_PROFILES[ModelProfileName.SOL],
    ):
        levels = _DEFAULT_SUPPORTED_REASONING.get(
            (prof.provider.value, prof.native_model),
            ("low", "medium", "high"),
        )
        out.append(
            {
                "provider": prof.provider.value,
                "native_model": prof.native_model,
                "supported_reasoning_levels": list(levels),
                "available": True,
            }
        )
    return out


def _normalize_catalog(
    models_catalog: Sequence[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if models_catalog is None:
        return _default_models_catalog()
    out: list[dict[str, Any]] = []
    for entry in models_catalog:
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider") or "").strip()
        native_model = str(entry.get("native_model") or "").strip()
        if provider not in ACTIVE_PROVIDERS or not native_model:
            continue
        raw_levels = entry.get("supported_reasoning_levels")
        if isinstance(raw_levels, (list, tuple)) and raw_levels:
            levels = [str(lv).strip() for lv in raw_levels if str(lv).strip() in VALID_REASONING_LEVELS]
        else:
            levels = list(
                _DEFAULT_SUPPORTED_REASONING.get((provider, native_model), ("low", "medium", "high"))
            )
        out.append(
            {
                "provider": provider,
                "native_model": native_model,
                "supported_reasoning_levels": levels or ["medium"],
                "available": bool(entry.get("available", True)),
            }
        )
    return out


def _extract_quota_field(snap: ProviderQuotaSnapshotRecord | dict[str, Any], name: str) -> Any:
    if isinstance(snap, dict):
        return snap.get(name)
    return getattr(snap, name, None)


def _is_quota_spend_control_reached(snap: ProviderQuotaSnapshotRecord | dict[str, Any]) -> bool:
    raw_json = _extract_quota_field(snap, "raw_sanitized_json")
    raw_obj: Any = None
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            raw_obj = json.loads(raw_json)
        except Exception:
            raw_obj = None
    elif isinstance(raw_json, dict):
        raw_obj = raw_json
    if isinstance(raw_obj, dict):
        if raw_obj.get("spendControlReached") is True:
            return True
        bucket = raw_obj.get("bucket")
        if isinstance(bucket, dict) and bucket.get("spendControlReached") is True:
            return True
    return False


def _assess_codex_quota_pressure(
    provider_quotas: Sequence[ProviderQuotaSnapshotRecord | dict[str, Any]] | None,
    budget_policy: BudgetPolicy | None = None,
    *,
    now_epoch_s: float | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return `(pressure_state, detail_dict)` for Codex quota snapshots."""
    now = time.time() if now_epoch_s is None else float(now_epoch_s)
    policy = budget_policy or BudgetPolicy()
    headroom = max(0, min(100, int(policy.codex_soft_headroom_pct)))
    used_threshold = 100 - headroom

    codex_snaps: list[ProviderQuotaSnapshotRecord | dict[str, Any]] = [
        s for s in (provider_quotas or ()) if str(_extract_quota_field(s, "provider") or "").strip() == "codex"
    ]
    if not codex_snaps:
        return "unknown", {"soft_used_threshold_pct": used_threshold}

    chosen = next(
        (s for s in codex_snaps if str(_extract_quota_field(s, "limit_id") or "") == "codex"),
        codex_snaps[0],
    )
    primary_used = _extract_quota_field(chosen, "primary_used_percent")
    secondary_used = _extract_quota_field(chosen, "secondary_used_percent")
    ordinary_allowed = _extract_quota_field(chosen, "ordinary_usage_allowed")
    cooldown_until = _extract_quota_field(chosen, "cooldown_until_epoch_s")
    spend_ctrl = _is_quota_spend_control_reached(chosen)

    detail = {
        "primary_used_percent": primary_used,
        "secondary_used_percent": secondary_used,
        "ordinary_usage_allowed": ordinary_allowed,
        "spend_control_reached": spend_ctrl,
        "cooldown_until_epoch_s": cooldown_until,
        "soft_used_threshold_pct": used_threshold,
    }

    if ordinary_allowed is False or spend_ctrl:
        return "hard_blocked", detail
    if cooldown_until is not None:
        try:
            if float(cooldown_until) > now:
                return "hard_blocked", detail
        except (TypeError, ValueError):
            pass

    if headroom > 0:
        p_hit = isinstance(primary_used, (int, float)) and not isinstance(primary_used, bool) and float(primary_used) >= used_threshold
        s_hit = isinstance(secondary_used, (int, float)) and not isinstance(secondary_used, bool) and float(secondary_used) >= used_threshold
        if p_hit or s_hit:
            return "soft_headroom_low", detail

    return "normal", detail


def _available_providers_from_catalog_and_quotas(
    catalog: Sequence[dict[str, Any]],
    *,
    codex_pressure: str,
    provider_quotas: Sequence[ProviderQuotaSnapshotRecord | dict[str, Any]] | None = None,
    now_epoch_s: float | None = None,
) -> set[str]:
    now = time.time() if now_epoch_s is None else float(now_epoch_s)
    avail = {
        str(entry["provider"])
        for entry in catalog
        if bool(entry.get("available", True)) and str(entry.get("provider") or "")
    }
    if codex_pressure == "hard_blocked":
        avail.discard("codex")
    for s in provider_quotas or ():
        prov = str(_extract_quota_field(s, "provider") or "").strip()
        if prov == "antigravity":
            cd = _extract_quota_field(s, "cooldown_until_epoch_s")
            try:
                if cd is not None and float(cd) > now:
                    avail.discard("antigravity")
            except (TypeError, ValueError):
                pass
    return avail


def _pick_model_from_catalog(
    catalog: Sequence[dict[str, Any]],
    *,
    provider: str,
    preferred_model: str | None = None,
    preferred_reasoning: str,
) -> WorkflowNodeModel:
    provider_entries = [e for e in catalog if e["provider"] == provider]
    avail_entries = [e for e in provider_entries if e.get("available", True)]
    if preferred_model is None:
        preferred_model = get_provider_spec(provider).default_model
        if provider == Provider.DEEPSEEK_HARNESS and any(e["native_model"] == DSH_OPENKODO_1214 for e in avail_entries):
            preferred_model = DSH_OPENKODO_1214
    chosen = next((e for e in avail_entries if e["native_model"] == preferred_model), None)
    if chosen is None and avail_entries:
        chosen = avail_entries[0]
    if chosen is None:
        chosen = next((e for e in provider_entries if e["native_model"] == preferred_model), None)
    if chosen is None and provider_entries:
        chosen = provider_entries[0]

    if chosen is not None:
        levels = chosen.get("supported_reasoning_levels") or ["medium"]
        reasoning = preferred_reasoning if preferred_reasoning in levels else levels[0]
        return WorkflowNodeModel(
            provider=chosen["provider"],
            native_model=chosen["native_model"],
            reasoning_level=reasoning,
        )

    return WorkflowNodeModel(
        provider=provider,
        native_model=preferred_model,
        reasoning_level=preferred_reasoning,
    )


def singleton_review_provider(graph: WorkflowGraphSnapshot, catalog: Sequence[dict[str, Any]]) -> str | None:
    """A missing second installation differs from an exhausted quota or a user-selected preset."""
    live = {m.get("provider") for m in catalog if m.get("available") is True and m.get("provider") in ACTIVE_PROVIDERS}
    if len(live) == 1 and live == {n.model.provider for n in graph.nodes}:
        return str(next(iter(live)))
    return None


def _independent_available(graph: WorkflowGraphSnapshot, eligible: Sequence[str]) -> bool:
    writers = {n.model.provider for n in graph.nodes if n.kind == "execute" and n.execution_mode == "modify_code"}
    return bool(set(eligible) - writers) if writers else True


def choose_planner_model(catalog: Sequence[dict[str, Any]]) -> WorkflowNodeModel | None:
    active = {m["provider"] for m in catalog if m.get("available", True)}
    provider = next((p for p in ACTIVE_PROVIDERS if p in active), None)
    if provider is None:
        return None
    return _pick_model_from_catalog(catalog, provider=provider.value,
                                    preferred_model="gemini-4-neon" if provider == Provider.ANTIGRAVITY else None,
                                    preferred_reasoning="medium")


def _extract_repo_context_paths(repo_context: dict[str, Any] | None) -> list[str]:
    if not isinstance(repo_context, dict):
        return []
    paths: list[str] = []
    for key in ("target_paths", "changed_files", "declared_protected_paths", "mentioned_paths"):
        raw = repo_context.get(key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                norm = _strip_dot_slash(str(item or "").strip())
                if norm and norm not in paths:
                    paths.append(norm)
    return paths


def _distinct_top_modules(paths: Iterable[str]) -> set[str]:
    modules: set[str] = set()
    for raw in paths:
        norm = _strip_dot_slash(str(raw or "").strip())
        if not norm:
            continue
        parts = [p for p in norm.split("/") if p]
        if len(parts) >= 2:
            modules.add("/".join(parts[:2]) if parts[0] in ("nice", "desktop", "src", "packages") and len(parts) >= 3 else parts[0])
        elif parts:
            modules.add(parts[0])
    return modules


def should_trigger_on_demand_dag(
    goal: str,
    repo_context: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """Determine if a goal warrants bounded on-demand DAG generation (ambiguity or parallel split benefit)."""
    text = (goal or "").strip()
    low = text.lower()
    reasons: list[str] = []

    goal_paths = _extract_candidate_paths(text)
    ctx_paths = _extract_repo_context_paths(repo_context)
    all_paths = list(dict.fromkeys([*goal_paths, *ctx_paths]))
    modules = _distinct_top_modules(all_paths)

    if any(k in low for k in _ON_DEMAND_TRIGGERS):
        reasons.append("goal_requests_parallel_or_exploratory_split")
    if len(modules) >= 3:
        reasons.append(f"multi_module_parallel_benefit({len(modules)}_modules)")
    if isinstance(repo_context, dict):
        raw_mods = repo_context.get("touched_modules")
        if isinstance(raw_mods, (list, tuple)) and len({str(m).strip() for m in raw_mods if str(m).strip()}) >= 3:
            if not any(r.startswith("multi_module_parallel_benefit") for r in reasons):
                reasons.append("repo_context_multi_module_split")
        if repo_context.get("ambiguous_goal") is True:
            reasons.append("repo_context_marked_ambiguous")

    # Very vague multi-sentence / open-ended request with no concrete paths
    if len(text) >= 12 and not all_paths and any(w in low for w in ("整体", "全面", "端到端", "重新设计", "redesign", "end-to-end")):
        reasons.append("broad_ambiguous_scope")

    return bool(reasons), reasons


def _collect_graph_protected_paths(
    graph: WorkflowGraphSnapshot,
    *,
    goal: str = "",
    declared_protected_paths: Sequence[str] = (),
) -> tuple[bool, list[str]]:
    goal_high, _, goal_hits = _classify_mission_risk_and_protected(goal, "")
    all_hits: list[str] = list(goal_hits)
    is_high = bool(goal_high)

    for raw in declared_protected_paths:
        norm = _strip_dot_slash(str(raw or "").strip())
        if not norm:
            continue
        is_high = True
        if norm not in all_hits:
            all_hits.append(norm)

    for node in graph.nodes:
        instr = (node.instructions or "").strip()
        if not instr:
            continue
        cand_paths = _extract_candidate_paths(instr)
        for hit in matches_protected_paths(cand_paths, DEFAULT_PROTECTED_PATH_PATTERNS):
            is_high = True
            if hit not in all_hits:
                all_hits.append(hit)
        instr_high, _, instr_hits = _classify_mission_risk_and_protected(instr, "")
        if instr_high:
            is_high = True
            for h in instr_hits:
                if h not in all_hits:
                    all_hits.append(h)

    return is_high, sorted(set(all_hits))


def _compute_ancestors(
    nodes: Sequence[WorkflowNodeSpec],
    edges: Sequence[Any],
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, list[str]], dict[str, list[str]]]:
    outgoing: dict[str, list[str]] = {n.node_id: [] for n in nodes}
    incoming: dict[str, list[str]] = {n.node_id: [] for n in nodes}
    for e in edges:
        outgoing[e.source_node_id].append(e.target_node_id)
        incoming[e.target_node_id].append(e.source_node_id)

    ancestors: dict[str, set[str]] = {}
    for n in nodes:
        seen: set[str] = set()
        q: deque[str] = deque(incoming[n.node_id])
        while q:
            cur = q.popleft()
            if cur not in seen:
                seen.add(cur)
                q.extend(incoming[cur])
        ancestors[n.node_id] = seen

    descendants: dict[str, set[str]] = {}
    for n in nodes:
        seen_d: set[str] = set()
        q_d: deque[str] = deque(outgoing[n.node_id])
        while q_d:
            cur = q_d.popleft()
            if cur not in seen_d:
                seen_d.add(cur)
                q_d.extend(outgoing[cur])
        descendants[n.node_id] = seen_d

    return ancestors, descendants, outgoing, incoming


def _compute_effective_write_candidate_flow(
    graph: WorkflowGraphSnapshot,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Compute exact candidate flow matching `workflow_candidates.py` (`auto` / `base` / `explicit`).

    Returns:
      - `effective_active_writes[node_id]`: set of upstream `modify_code` node_ids whose candidate(s)
        reach `node_id` without being superseded by an intermediate integrating write node.
      - `consumed_writes_by_write[write_node_id]`: transitive set of upstream `modify_code` node_ids
        actually integrated into `write_node_id`'s candidate branch (excludes itself).
    """
    from nice.core.workflow_graph import compute_topological_order

    node_by_id = {n.node_id: n for n in graph.nodes}
    incoming: dict[str, list[str]] = {n.node_id: [] for n in graph.nodes}
    for e in graph.edges:
        incoming[e.target_node_id].append(e.source_node_id)

    order = compute_topological_order(graph)
    # `propagated_out[nid]` = active candidate-producing write node_ids emitted out of `nid`
    propagated_out: dict[str, set[str]] = {}
    effective_in: dict[str, set[str]] = {}
    consumed_by_write: dict[str, set[str]] = {}

    for nid in order:
        spec = node_by_id[nid]
        parents = incoming[nid]
        is_write = spec.kind == "execute" and spec.execution_mode == "modify_code"
        if is_write:
            pol = spec.candidate_source_policy or "auto"
            if pol == "base":
                selected_parents: list[str] = []
            elif pol == "explicit":
                selected_parents = [p for p in spec.selected_source_node_ids if p in parents]
            else:
                selected_parents = list(parents)

            in_writes: set[str] = set()
            for p in selected_parents:
                in_writes |= propagated_out.get(p, set())
            effective_in[nid] = in_writes

            consumed: set[str] = set(in_writes)
            for w in in_writes:
                consumed |= consumed_by_write.get(w, set())
            consumed_by_write[nid] = consumed
            # A write node produces a new candidate superseding its integrated inputs
            propagated_out[nid] = {nid}
        else:
            in_writes = set()
            for p in parents:
                in_writes |= propagated_out.get(p, set())
            effective_in[nid] = in_writes
            propagated_out[nid] = set(in_writes)

    return effective_in, consumed_by_write


def validate_generated_workflow_policy(
    graph: WorkflowGraphSnapshot | dict[str, Any],
    *,
    goal: str = "",
    allow_write: bool = True,
    allowed_models_catalog: Sequence[dict[str, Any]] | None = None,
    enforce_model_whitelist: bool = True,
    allow_custom_models: bool = False,
    gate_commands: Sequence[Any] | None = None,
    gate_source: str = "manual",
    declared_protected_paths: Sequence[str] = (),
    provider_quotas: Sequence[ProviderQuotaSnapshotRecord | dict[str, Any]] | None = None,
    budget_policy: BudgetPolicy | None = None,
    diff_truncated_requires_codex: bool = False,
    require_deliverable: bool = False,
    inherited_high_risk: bool = False,
    now_epoch_s: float | None = None,
) -> WorkflowPolicyValidationResult:
    """Mandatory 5-rule pre-freeze policy gate for generated / auto-routed workflows.

    Rules enforced:
    1. Write-intent authorization & model whitelist `(provider, native_model, reasoning_level)`.
    2. High-risk / protected paths mandate cross-provider independent `review(plan)` on every path to `modify_code`.
    3. No `gate_policy="defer"` island without a downstream `gate_policy="run"` integrator; every deliverable
       write path must have an eligible & available final reviewer (and Codex when truncated diff requires Codex).
    4. Multi-write candidate convergence: multiple `modify_code` branches must converge through an integrating
       write node unless the validated competition template keeps two separate final reviews.
    5. L2/L3 delivery threshold: graphs missing full L2 gates or L3 `review(candidate_diff)` are marked
       `deliverable=False` (candidates stay `active`, never `ready_to_merge`), and rejected if `require_deliverable=True`.
    """
    parsed_graph = (
        graph if isinstance(graph, WorkflowGraphSnapshot) else parse_and_validate_workflow_graph(graph)
    )
    catalog = _normalize_catalog(allowed_models_catalog)
    codex_pressure, _ = _assess_codex_quota_pressure(
        provider_quotas, budget_policy, now_epoch_s=now_epoch_s
    )
    avail_providers = _available_providers_from_catalog_and_quotas(
        catalog,
        codex_pressure=codex_pressure,
        provider_quotas=provider_quotas,
        now_epoch_s=now_epoch_s,
    )

    node_by_id = {n.node_id: n for n in parsed_graph.nodes}
    ancestors, descendants, outgoing, incoming = _compute_ancestors(parsed_graph.nodes, parsed_graph.edges)
    effective_write_in, consumed_by_write = _compute_effective_write_candidate_flow(parsed_graph)
    is_high_risk, protected_hits = _collect_graph_protected_paths(
        parsed_graph,
        goal=goal,
        declared_protected_paths=declared_protected_paths,
    )
    is_high_risk = is_high_risk or inherited_high_risk

    violations: list[WorkflowPolicyViolation] = []
    warnings: list[dict[str, Any]] = []

    write_nodes = [
        n for n in parsed_graph.nodes if n.kind == "execute" and n.execution_mode == "modify_code"
    ]
    write_node_ids = {n.node_id for n in write_nodes}
    diff_review_nodes = [
        n for n in parsed_graph.nodes if n.kind == "review" and n.review_target == "candidate_diff"
    ]

    # --- Rule 1: Write-intent authorization & model whitelist ---
    if not allow_write and write_nodes:
        violations.append(
            WorkflowPolicyViolation(
                code="POLICY_UNAUTHORIZED_WRITE_NODE",
                rule=1,
                message="当前任务未授权代码写入（allow_write=False），禁止包含 execute(modify_code) 节点。",
                node_ids=tuple(n.node_id for n in write_nodes),
            )
        )

    if enforce_model_whitelist:
        catalog_index: dict[tuple[str, str], dict[str, Any]] = {
            (e["provider"], e["native_model"]): e for e in catalog
        }
        for node in parsed_graph.nodes:
            if allow_custom_models and node.model.is_custom is True:
                continue
            key = (node.model.provider, node.model.native_model)
            entry = catalog_index.get(key)
            if entry is None:
                violations.append(
                    WorkflowPolicyViolation(
                        code="POLICY_MODEL_NOT_IN_WHITELIST",
                        rule=1,
                        message=(
                            f"节点「{node.title}」使用的模型 `{node.model.provider}:{node.model.native_model}` "
                            "不在可用模型白名单内。"
                        ),
                        node_ids=(node.node_id,),
                    )
                )
            elif not entry.get("available", True):
                violations.append(
                    WorkflowPolicyViolation(
                        code="POLICY_MODEL_UNAVAILABLE",
                        rule=1,
                        message=(
                            f"节点「{node.title}」使用的模型 `{node.model.provider}:{node.model.native_model}` "
                            "当前不可用。"
                        ),
                        node_ids=(node.node_id,),
                    )
                )
            elif node.model.reasoning_level not in entry.get("supported_reasoning_levels", ()):
                violations.append(
                    WorkflowPolicyViolation(
                        code="POLICY_REASONING_NOT_IN_WHITELIST",
                        rule=1,
                        message=(
                            f"节点「{node.title}」的推理档位 `{node.model.reasoning_level}` 不在模型 "
                            f"`{node.model.native_model}` 允许列表中。"
                        ),
                        node_ids=(node.node_id,),
                    )
                )

    manual_provider = singleton_review_provider(parsed_graph, catalog)
    if manual_provider and write_nodes:
        warnings.append({"code": "SAME_PROVIDER_REVIEW", "severity": "warning",
                         "message": "单 Provider 同源审阅：候选需要人工确认合并，不能用于无人值守自动合并。"})

    # --- Rule 2: High-risk / protected path mandatory cross-provider independent review(plan) ---
    if is_high_risk and write_nodes:
        qualifying_plan_review_ids: set[str] = set()
        for n in parsed_graph.nodes:
            if n.kind != "review" or n.review_target != "plan":
                continue
            upstream_plans = [
                node_by_id[aid] for aid in ancestors[n.node_id] if node_by_id[aid].kind == "plan"
            ]
            if not upstream_plans:
                continue
            plan_providers = {p.model.provider for p in upstream_plans}
            if n.model.provider not in plan_providers or n.model.provider == manual_provider:
                qualifying_plan_review_ids.add(n.node_id)

        # Check every path from any entry node (in-degree 0) to every modify_code node crosses a qualifying review(plan)
        entry_nodes = [n.node_id for n in parsed_graph.nodes if not incoming[n.node_id]]
        bypass_write_ids: list[str] = []
        for wn in write_nodes:
            has_qualifying_ancestor = bool(ancestors[wn.node_id] & qualifying_plan_review_ids)
            if not has_qualifying_ancestor:
                bypass_write_ids.append(wn.node_id)
                continue
            # BFS from all non-blocked entry nodes while cutting all qualifying plan-review nodes
            visited_without_gate: set[str] = set()
            q_bypass: deque[str] = deque(
                eid for eid in entry_nodes if eid not in qualifying_plan_review_ids
            )
            while q_bypass:
                cur = q_bypass.popleft()
                if cur in visited_without_gate:
                    continue
                visited_without_gate.add(cur)
                for nxt in outgoing[cur]:
                    if nxt not in qualifying_plan_review_ids and nxt not in visited_without_gate:
                        q_bypass.append(nxt)
            if wn.node_id in visited_without_gate:
                bypass_write_ids.append(wn.node_id)

        if bypass_write_ids:
            violations.append(
                WorkflowPolicyViolation(
                    code="POLICY_HIGH_RISK_MISSING_INDEPENDENT_PLAN_REVIEW",
                    rule=2,
                    message=(
                        "高风险或涉及受保护路径的任务，所有通往 execute(modify_code) 的路径"
                        "必须经过跨 Provider 独立的 review(plan) 关卡。"
                    ),
                    node_ids=tuple(bypass_write_ids),
                )
            )

    # --- Rule 3: No `defer` gate islands + eligible & available final reviewer check ---
    # Exact candidate-flow check (P1-4): a `defer` write node is only integrated if a downstream
    # `gate_policy=run` write node ACTUALLY consumes its candidate (respecting `base` / `explicit`).
    for wn in write_nodes:
        if wn.gate_policy == "defer":
            has_downstream_run_integrator = any(
                other.node_id != wn.node_id
                and (other.gate_policy or "run") == "run"
                and wn.node_id in consumed_by_write.get(other.node_id, set())
                for other in write_nodes
            )
            if not has_downstream_run_integrator:
                violations.append(
                    WorkflowPolicyViolation(
                        code="POLICY_DEFERRED_GATE_ISLAND",
                        rule=3,
                        message=(
                            f"暂缓门禁写节点「{wn.title}」(`gate_policy=defer`) 未被任何下游 "
                            "`gate_policy=run` 整合写节点实际接收（注意 explicit/base 候选来源），禁止门禁孤岛。"
                        ),
                        node_ids=(wn.node_id,),
                    )
                )

    # Terminal write nodes = write nodes whose candidate is NOT actually consumed by any other write node
    all_consumed_writes: set[str] = set()
    for consumed_set in consumed_by_write.values():
        all_consumed_writes |= consumed_set
    terminal_write_nodes = [
        wn for wn in write_nodes if wn.node_id not in all_consumed_writes
    ]

    overall_eligible_reviewers: list[str] = []
    if write_nodes:
        eligible_intersection: set[str] | None = None
        for twn in terminal_write_nodes:
            contributing = sorted(
                {
                    node_by_id[nid].model.provider
                    for nid in (consumed_by_write.get(twn.node_id, set()) | {twn.node_id})
                    if nid in write_node_ids
                }
            )
            elig_by_indep = list(
                compute_eligible_reviewer_providers(contributing, is_high_risk=is_high_risk, manual_review_provider=manual_provider)
            )
            elig_avail = [p for p in elig_by_indep if p in avail_providers]
            if diff_truncated_requires_codex and not manual_provider:
                elig_avail = [p for p in elig_avail if p == "codex"]

            if eligible_intersection is None:
                eligible_intersection = set(elig_avail)
            else:
                eligible_intersection &= set(elig_avail)

            if not elig_avail:
                violations.append(
                    WorkflowPolicyViolation(
                        code="POLICY_NO_ELIGIBLE_FINAL_REVIEWER",
                        rule=3,
                        message=(
                            f"写路径终点「{twn.title}」不存在满足独立性"
                            f"{'及截断 diff 需 Codex ' if diff_truncated_requires_codex else ''}"
                            f"要求的可用终审 Provider（写贡献方：{', '.join(contributing)}）。"
                        ),
                        node_ids=(twn.node_id,),
                    )
                )

        overall_eligible_reviewers = sorted(eligible_intersection or set())

        # Verify each review(candidate_diff) node against the candidates that actually flow into it
        for rn in diff_review_nodes:
            eff_writes = effective_write_in.get(rn.node_id, set())
            if not eff_writes:
                continue
            contributing_write_ids: set[str] = set(eff_writes)
            for wid in eff_writes:
                contributing_write_ids |= consumed_by_write.get(wid, set())
            contributing = sorted({node_by_id[wid].model.provider for wid in contributing_write_ids})
            elig_by_indep = list(
                compute_eligible_reviewer_providers(contributing, is_high_risk=is_high_risk, manual_review_provider=manual_provider)
            )
            elig_avail = [p for p in elig_by_indep if p in avail_providers]
            if diff_truncated_requires_codex and not manual_provider:
                elig_avail = [p for p in elig_avail if p == "codex"]

            if rn.model.provider not in elig_avail:
                violations.append(
                    WorkflowPolicyViolation(
                        code="POLICY_INELIGIBLE_FINAL_REVIEW_NODE",
                        rule=3,
                        message=(
                            f"终审节点「{rn.title}」使用的 Provider `{rn.model.provider}` 不在合格可用终审池"
                            f"（{', '.join(elig_avail) or '无'}）内。"
                        ),
                        node_ids=(rn.node_id,),
                    )
                )

    # --- Rule 4: Multi-write candidate convergence (exact candidate flow) ---
    if len(write_nodes) > 1:
        if len(terminal_write_nodes) > 1 and parsed_graph.delivery_mode != "competition":
            violations.append(
                WorkflowPolicyViolation(
                    code="POLICY_MULTI_WRITE_MISSING_INTEGRATOR",
                    rule=4,
                    message=(
                        f"工作流存在 {len(terminal_write_nodes)} 个未汇合的终端写节点"
                        f"（{', '.join(n.node_id for n in terminal_write_nodes)}），"
                        "多写节点必须通过合法整合写节点实际汇合。"
                    ),
                    node_ids=tuple(n.node_id for n in terminal_write_nodes),
                )
            )

        for rn in diff_review_nodes:
            eff_writes = effective_write_in.get(rn.node_id, set())
            if len(eff_writes) > 1:
                violations.append(
                    WorkflowPolicyViolation(
                        code="POLICY_UNCONVERGED_MULTI_WRITE_CANDIDATES",
                        rule=4,
                        message=(
                            f"终审节点「{rn.title}」直接面对 {len(eff_writes)} 个未汇合的上游写候选"
                            f"（{', '.join(sorted(eff_writes))}），请先通过整合写节点汇合候选。"
                        ),
                        node_ids=(rn.node_id, *sorted(eff_writes)),
                    )
                )

    # --- Rule 5: L2 / L3 delivery hard threshold ---
    deliverable = True
    if write_nodes:
        # P1-5: Never treat `gate_commands=None` as configured L2 gates in manual mode.
        # In `gate_source="auto"` mode, Nice discovers & executes real L2 gates against the
        # committed candidate before allowing `ready_to_merge` or merge.
        auto_gate_pending = (gate_source == "auto") and not gate_commands
        gates_configured = bool(gate_commands) or auto_gate_pending
        all_terminal_run_gates = all(
            (twn.gate_policy or "run") == "run" for twn in terminal_write_nodes
        )
        l2_complete = bool(gates_configured and all_terminal_run_gates)

        invalid_review_ids = {
            nid
            for v in violations
            if v.code == "POLICY_INELIGIBLE_FINAL_REVIEW_NODE"
            for nid in v.node_ids
        }
        l3_complete = bool(terminal_write_nodes) and all(
            any(
                twn.node_id in effective_write_in.get(rn.node_id, set())
                and rn.node_id not in invalid_review_ids
                for rn in diff_review_nodes
            )
            for twn in terminal_write_nodes
        )

        if not l2_complete or not l3_complete:
            deliverable = False
            missing_parts: list[str] = []
            if not gates_configured:
                missing_parts.append("未配置 L2 质量门禁命令")
            elif not all_terminal_run_gates:
                missing_parts.append("终端写节点未执行 L2 门禁")
            if not l3_complete:
                missing_parts.append("缺少合格的 L3 review(candidate_diff) 终审节点")
            msg = (
                f"当前工作流缺少完整交付门槛（{'；'.join(missing_parts)}），"
                "产出候选一律只能停在 active，绝不可标为 ready_to_merge。"
            )
            warnings.append(
                {
                    "code": "POLICY_NOT_DELIVERABLE_MISSING_L2_OR_L3",
                    "severity": "warning",
                    "message": msg,
                }
            )
            if require_deliverable:
                violations.append(
                    WorkflowPolicyViolation(
                        code="POLICY_MISSING_L2_OR_L3_DELIVERY_GATE",
                        rule=5,
                        message=msg,
                        node_ids=tuple(twn.node_id for twn in terminal_write_nodes),
                    )
                )
    else:
        deliverable = False

    return WorkflowPolicyValidationResult(
        valid=len(violations) == 0,
        deliverable=deliverable,
        is_high_risk=is_high_risk,
        violations=tuple(violations),
        warnings=tuple(warnings),
        matched_protected_paths=tuple(protected_hits),
        eligible_final_review_providers=tuple(overall_eligible_reviewers),
    )


def _build_template_graph(
    template_id: str,
    *,
    catalog: Sequence[dict[str, Any]],
    pause_after_plan_approved: bool = False,
    offload_non_final_to_antigravity: bool = False,
    preferred_non_final_provider: str | None = None,
) -> WorkflowGraphSnapshot:
    """Build one of the deterministic v2 DAG templates validated by `parse_and_validate_workflow_graph`."""
    available = [p.value for p in ACTIVE_PROVIDERS if any(
        e["provider"] == p and e.get("available", True) for e in catalog)]
    non_final_provider = available[0] if available else "antigravity"
    if not offload_non_final_to_antigravity and preferred_non_final_provider in available:
        non_final_provider = preferred_non_final_provider

    m_neon_med = _pick_model_from_catalog(
        catalog,
        provider=non_final_provider,
        preferred_model="gemini-4-neon" if non_final_provider == "antigravity" else None,
        preferred_reasoning="medium",
    )
    m_neon_high = _pick_model_from_catalog(
        catalog,
        provider=non_final_provider,
        preferred_model="gemini-4-neon" if non_final_provider == "antigravity" else None,
        preferred_reasoning="high",
    )
    m_h2_med = _pick_model_from_catalog(
        catalog,
        provider=non_final_provider,
        preferred_reasoning="medium",
    )
    review_provider = next((p for p in available if p != non_final_provider), non_final_provider if available else "codex")
    m_rev_med = _pick_model_from_catalog(
        catalog,
        provider=review_provider,
        preferred_model="gemini-4-neon" if review_provider == "antigravity" else None,
        preferred_reasoning="medium",
    )
    m_rev_high = _pick_model_from_catalog(
        catalog,
        provider=review_provider,
        preferred_model="gemini-4-neon" if review_provider == "antigravity" else None,
        preferred_reasoning="high",
    )

    if template_id == "readonly":
        raw = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "node_analyze",
                    "kind": "execute",
                    "title": "只读分析",
                    "model": m_neon_med.to_dict(),
                    "instructions": "",
                    "execution_mode": "answer",
                    "position": {"x": 160, "y": 140},
                }
            ],
            "edges": [],
        }
        return parse_and_validate_workflow_graph(raw)

    if template_id == "lean":
        raw = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "node_implement",
                    "kind": "execute",
                    "title": "实现与门禁",
                    "model": m_h2_med.to_dict(),
                    "instructions": "",
                    "execution_mode": "modify_code",
                    "gate_policy": "run",
                    "position": {"x": 160, "y": 140},
                },
                {
                    "node_id": "node_code_review",
                    "kind": "review",
                    "title": "核验与合并",
                    "model": m_rev_med.to_dict(),
                    "instructions": "",
                    "review_target": "candidate_diff",
                    "position": {"x": 480, "y": 140},
                },
            ],
            "edges": [
                {
                    "edge_id": "edge_implement_to_code_review",
                    "source_node_id": "node_implement",
                    "target_node_id": "node_code_review",
                }
            ],
        }
        return parse_and_validate_workflow_graph(raw)

    if template_id == "standard":
        raw = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "node_plan",
                    "kind": "plan",
                    "title": "需求规划",
                    "model": m_neon_med.to_dict(),
                    "instructions": "",
                    "pause_after_complete": bool(pause_after_plan_approved),
                    "position": {"x": 120, "y": 140},
                },
                {
                    "node_id": "node_implement",
                    "kind": "execute",
                    "title": "实现与门禁",
                    "model": m_h2_med.to_dict(),
                    "instructions": "",
                    "execution_mode": "modify_code",
                    "gate_policy": "run",
                    "position": {"x": 440, "y": 140},
                },
                {
                    "node_id": "node_code_review",
                    "kind": "review",
                    "title": "核验与合并",
                    "model": m_rev_high.to_dict(),
                    "instructions": "",
                    "review_target": "candidate_diff",
                    "position": {"x": 760, "y": 140},
                },
            ],
            "edges": [
                {
                    "edge_id": "edge_plan_to_implement",
                    "source_node_id": "node_plan",
                    "target_node_id": "node_implement",
                },
                {
                    "edge_id": "edge_implement_to_code_review",
                    "source_node_id": "node_implement",
                    "target_node_id": "node_code_review",
                },
            ],
        }
        return parse_and_validate_workflow_graph(raw)

    # Default / Deep: canonical 4-stage DAG with independent cross-provider plan review + rework
    raw_deep = {
        "format_version": 2,
        "nodes": [
            {
                "node_id": "node_plan",
                "kind": "plan",
                "title": "需求规划",
                "model": m_neon_high.to_dict(),
                "instructions": "",
                "position": {"x": 80, "y": 140},
            },
            {
                "node_id": "node_plan_review",
                "kind": "review",
                "title": "方案审阅",
                "model": m_rev_high.to_dict(),
                "instructions": "",
                "review_target": "plan",
                "rework_target_node_id": "node_plan",
                "max_rework_rounds": DEFAULT_REWORK_ROUNDS,
                "pause_after_complete": bool(pause_after_plan_approved),
                "position": {"x": 380, "y": 140},
            },
            {
                "node_id": "node_implement",
                "kind": "execute",
                "title": "实现与门禁",
                "model": m_h2_med.to_dict(),
                "instructions": "",
                "execution_mode": "modify_code",
                "gate_policy": "run",
                "position": {"x": 680, "y": 140},
            },
            {
                "node_id": "node_code_review",
                "kind": "review",
                "title": "核验与合并",
                "model": m_rev_high.to_dict(),
                "instructions": "",
                "review_target": "candidate_diff",
                "position": {"x": 980, "y": 140},
            },
        ],
        "edges": [
            {
                "edge_id": "edge_plan_to_review",
                "source_node_id": "node_plan",
                "target_node_id": "node_plan_review",
            },
            {
                "edge_id": "edge_review_to_implement",
                "source_node_id": "node_plan_review",
                "target_node_id": "node_implement",
            },
            {
                "edge_id": "edge_implement_to_code_review",
                "source_node_id": "node_implement",
                "target_node_id": "node_code_review",
            },
        ],
    }
    graph = parse_and_validate_workflow_graph(raw_deep)
    return apply_pause_after_plan_to_graph(graph, pause_after_plan_approved=pause_after_plan_approved)


def route_workflow_template(
    goal: str,
    repo_context: dict[str, Any] | None = None,
    *,
    models_catalog: Sequence[dict[str, Any]] | None = None,
    budget_policy: BudgetPolicy | None = None,
    provider_quotas: Sequence[ProviderQuotaSnapshotRecord | dict[str, Any]] | None = None,
    allow_write: bool = True,
    now_epoch_s: float | None = None,
) -> WorkflowRouteDecision:
    """Phase 4D.1 pure deterministic workflow template router (0 LLM calls)."""
    ctx = dict(repo_context) if isinstance(repo_context, dict) else {}
    text = (goal or "").strip()
    low = text.lower()
    catalog = _normalize_catalog(models_catalog)
    policy = budget_policy or BudgetPolicy()

    codex_pressure, quota_detail = _assess_codex_quota_pressure(
        provider_quotas, policy, now_epoch_s=now_epoch_s
    )
    avail_providers = _available_providers_from_catalog_and_quotas(
        catalog,
        codex_pressure=codex_pressure,
        provider_quotas=provider_quotas,
        now_epoch_s=now_epoch_s,
    )

    goal_high, risk_reasons, protected_hits = _classify_mission_risk_and_protected(text, "")
    ctx_paths = _extract_repo_context_paths(ctx)
    goal_paths = _extract_candidate_paths(text)
    all_paths = list(dict.fromkeys([*goal_paths, *ctx_paths]))
    ctx_protected = matches_protected_paths(ctx_paths, DEFAULT_PROTECTED_PATH_PATTERNS)
    declared_protected = [
        _strip_dot_slash(str(p))
        for p in (ctx.get("declared_protected_paths") or ())
        if str(p).strip()
    ]
    all_protected = sorted(set([*protected_hits, *ctx_protected, *declared_protected]))

    modules = _distinct_top_modules(all_paths)
    touched_modules = ctx.get("touched_modules")
    if isinstance(touched_modules, (list, tuple)):
        modules |= {str(m).strip() for m in touched_modules if str(m).strip()}

    reasons: list[str] = list(risk_reasons)
    warnings: list[dict[str, Any]] = []
    requires_human = False

    is_high_risk = bool(goal_high or all_protected)
    has_deep_keyword = any(k in low for k in _DEEP_COMPLEXITY_KEYWORDS)
    is_cross_module = len(modules) >= 2
    if has_deep_keyword and "deep_complexity_keyword" not in reasons:
        reasons.append("deep_complexity_keyword")
    if is_cross_module:
        reasons.append(f"cross_module_scope({len(modules)}_modules)")
    if all_protected and "protected_path_detected" not in reasons:
        reasons.append("protected_path_detected")

    rec_on_demand, on_demand_reasons = should_trigger_on_demand_dag(text, ctx)
    if rec_on_demand:
        reasons.extend(r for r in on_demand_reasons if r not in reasons)

    raw_gates = ctx.get("gate_commands")
    gate_source = "auto" if str(ctx.get("gate_source") or "manual").strip() == "auto" else "manual"
    if "has_gate_commands" in ctx:
        has_gate_commands = bool(ctx["has_gate_commands"])
    elif raw_gates is not None:
        has_gate_commands = len(list(raw_gates)) > 0
    else:
        has_gate_commands = False
    auto_gate_pending = (gate_source == "auto") and not has_gate_commands

    pause_after_plan = bool(ctx.get("pause_after_plan_approved", False))
    preferred_non_final = ctx.get("preferred_non_final_provider")
    offload_non_final = codex_pressure in ("soft_headroom_low", "hard_blocked")

    if offload_non_final and preferred_non_final == "codex" and "antigravity" in avail_providers:
        reasons.append("codex_soft_headroom_offload_non_final_to_antigravity")
    elif codex_pressure == "soft_headroom_low":
        reasons.append("codex_soft_headroom_preserved_for_final_review")

    # Select deterministic template
    if not allow_write:
        template_id = "readonly"
        risk_level = "high" if is_high_risk else "low"
        reasons.append("write_not_authorized_degraded_to_readonly")
    elif is_high_risk or has_deep_keyword or is_cross_module:
        template_id = "deep"
        risk_level = "high" if is_high_risk else "medium"
        reasons.append("template_deep_cross_provider_plan_and_final_review" if len(avail_providers) > 1 else "template_deep_plan_and_final_review")
    else:
        has_lean_kw = any(k in low for k in _LEAN_LOCAL_KEYWORDS)
        has_std_kw = any(k in low for k in _STANDARD_SCOPE_KEYWORDS)
        is_short_clear_local = (
            len(text) <= 120
            and len(modules) <= 1
            and (has_lean_kw or (len(all_paths) == 1 and not has_std_kw))
        )
        if is_short_clear_local and not has_std_kw and not pause_after_plan:
            template_id = "lean"
            risk_level = "low"
            reasons.append("template_lean_local_low_risk_skips_plan_keeps_l2_l3")
        else:
            template_id = "standard"
            risk_level = "low" if (is_short_clear_local and not has_std_kw) else "medium"
            if is_short_clear_local and not has_std_kw and pause_after_plan:
                reasons.append("pause_after_plan_approved_upgrades_lean_to_standard")
            else:
                reasons.append("template_standard_plan_execute_l2_l3")

    graph = _build_template_graph(
        template_id,
        catalog=[{**e, "available": e["available"] and e["provider"] in avail_providers} for e in catalog],
        pause_after_plan_approved=pause_after_plan,
        offload_non_final_to_antigravity=offload_non_final,
        preferred_non_final_provider=str(preferred_non_final) if isinstance(preferred_non_final, str) else None,
    )

    if codex_pressure == "soft_headroom_low" and allow_write and any(n.model.provider == "codex" for n in graph.nodes):
        p_used = quota_detail.get("primary_used_percent")
        s_used = quota_detail.get("secondary_used_percent")
        warnings.append(
            {
                "code": "CODEX_SOFT_HEADROOM_LOW",
                "severity": "warning",
                "message": (
                    f"Codex 额度已触及软保护阈值（primary={p_used}% / secondary={s_used}%），"
                    "优先将非终审节点分配给其他可用 Provider，为终审保留余量。"
                ),
            }
        )
        if template_id == "deep":
            requires_human = True
            warnings.append(
                {
                    "code": "CODEX_SOFT_HEADROOM_DEEP_PLAN_REVIEW_AT_RISK",
                    "severity": "warning",
                    "message": (
                        "Deep 模板包含 Codex 跨 Provider 方案审阅节点；当前 Codex 软余量偏低，"
                        "运行期方案审阅可能触发额度暂停，请在冻结前确认或等待额度恢复。"
                    ),
                }
            )

    policy_val = validate_generated_workflow_policy(
        graph,
        goal=text,
        allow_write=allow_write,
        allowed_models_catalog=catalog,
        enforce_model_whitelist=True,
        gate_commands=list(raw_gates) if raw_gates is not None else ([["__configured__"]] if has_gate_commands else []),
        gate_source=gate_source,
        declared_protected_paths=all_protected,
        provider_quotas=provider_quotas,
        budget_policy=policy,
        require_deliverable=False,
        now_epoch_s=now_epoch_s,
    )

    for w in policy_val.warnings:
        if w not in warnings:
            warnings.append(dict(w))

    independent_reviewer_available = True
    if allow_write:
        if not _independent_available(graph, policy_val.eligible_final_review_providers):
            independent_reviewer_available = False
            requires_human = True
            warnings.append(
                {
                    "code": "INDEPENDENT_REVIEWER_UNAVAILABLE",
                    "severity": "warning",
                    "message": (
                        "当前无满足独立性要求的可用终审 Provider（例如 Codex 额度硬阻断或不可用），"
                        "冻结启动前需人工确认或调整 Provider 状态。"
                    ),
                }
            )
        elif not has_gate_commands and not auto_gate_pending:
            warnings.append(
                {
                    "code": "NO_GATE_COMMANDS_CONFIGURED",
                    "severity": "warning",
                    "message": "当前未配置 L2 质量门禁命令，产出候选将仅能停在 active，需配置并补跑门禁后才可交付。",
                }
            )

    if is_high_risk and allow_write and not independent_reviewer_available:
        requires_human = True

    return WorkflowRouteDecision(
        template_id=template_id,
        source="deterministic_template",
        risk_level=risk_level,
        is_high_risk=is_high_risk,
        matched_protected_paths=tuple(all_protected),
        reasons=tuple(dict.fromkeys(reasons)),
        warnings=tuple(warnings),
        requires_human_confirmation=requires_human,
        recommend_on_demand_generation=rec_on_demand,
        deliverable=policy_val.deliverable if (has_gate_commands or auto_gate_pending) else False,
        allow_write=bool(allow_write),
        codex_quota_pressure=codex_pressure,
        independent_reviewer_available=independent_reviewer_available,
        eligible_final_review_providers=policy_val.eligible_final_review_providers,
        estimated_node_count=len(graph.nodes),
        estimated_calls=len(graph.nodes),
        graph=graph,
        policy_validation=policy_val,
        planner_calls_used=0,
    )


def _build_on_demand_planner_prompt(
    goal: str,
    repo_context: dict[str, Any],
    *,
    catalog: Sequence[dict[str, Any]],
    allow_write: bool,
    attempt: int,
    previous_errors: Sequence[dict[str, Any]],
) -> str:
    avail_models = [
        f"- {e['provider']}:{e['native_model']} (reasoning: {', '.join(e.get('supported_reasoning_levels', []))})"
        for e in catalog
        if e.get("available", True)
    ]
    parts = [
        "# 角色\n你是 Nice Studio 只读工作流规划器，仅输出严格符合 format_version=2 的单个 JSON 对象，不得修改任何文件。",
        f"# 任务目标\n{goal.strip()}",
        f"# 写权限授权\nallow_write={str(bool(allow_write)).lower()}",
        "# 可用模型白名单\n" + ("\n".join(avail_models) if avail_models else "- 无可用模型"),
        (
            "# 强约束\n"
            "1. 输出 JSON 格式：{\"workflow\": {\"format_version\": 2, \"nodes\": [...], \"edges\": [...]}, "
            "\"declared_protected_paths\": [...], \"reasons\": [...]}\n"
            "2. 所有节点模型必须在可用模型白名单内；若 allow_write=false 严禁生成 execute(modify_code)。\n"
            "3. 高风险或触及受保护路径时，通往 modify_code 的所有路径必须经过跨 Provider 独立 review(plan)。\n"
            "4. gate_policy='defer' 写节点必须汇合到下游 gate_policy='run' 整合写节点；多写节点必须汇合后进入 review(candidate_diff)。\n"
            "5. 可交付写图必须包含完整 L2 门禁与合格独立 L3 review(candidate_diff) 节点。"
            + (
                "\n6. 当前已勾选 pause_after_plan_approved=true：所有 execute(modify_code) 节点上游必须包含 plan 或 review(plan) 节点，且需设置 pause_after_complete=true。"
                if allow_write and bool(repo_context.get("pause_after_plan_approved", False))
                else ""
            )
        ),
    ]
    if repo_context:
        ctx_compact = json.dumps(repo_context, ensure_ascii=False, sort_keys=True)[:1500]
        parts.append(f"# 仓库上下文\n{ctx_compact}")
    if attempt > 1 and previous_errors:
        err_json = json.dumps(list(previous_errors), ensure_ascii=False, indent=2)
        parts.append(
            "# 上一轮校验失败（请严格逐条修复，这是最后一次修复机会）\n" + err_json
        )
    return "\n\n".join(parts)


class _PlannerDispatchFencedError(Exception):
    """Raised when atomic pre-dispatch slot consumption refuses RPC send."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class PlannerCancelledCleanupError(RuntimeError):
    """Raised when cleanup (e.g. adapter.close()) fails while unwinding a cancelled planner call."""


def validate_pause_after_plan_requirement(
    graph: WorkflowGraphSnapshot,
    *,
    pause_after_plan_approved: bool,
    allow_write: bool = True,
) -> list[WorkflowPolicyViolation]:
    """Ensure every `execute(modify_code)` node has an upstream pausing plan/plan-review node when requested."""
    if not pause_after_plan_approved or not allow_write:
        return []
    ancestors_map, _, _, _ = _compute_ancestors(graph.nodes, graph.edges)
    pause_plan_ids = {
        n.node_id
        for n in graph.nodes
        if n.pause_after_complete
        and (n.kind == "plan" or (n.kind == "review" and n.review_target == "plan"))
    }
    violations: list[WorkflowPolicyViolation] = []
    for wn in graph.nodes:
        if wn.kind == "execute" and wn.execution_mode == "modify_code":
            if not (ancestors_map.get(wn.node_id, set()) & pause_plan_ids):
                violations.append(
                    WorkflowPolicyViolation(
                        code="PAUSE_AFTER_PLAN_NODE_MISSING",
                        rule=0,
                        node_ids=(wn.node_id,),
                        message=(
                            f"已勾选「计划批准后暂停」，但写节点 `{wn.node_id}` 上游缺少带暂停点的 "
                            "`plan` 或 `review(plan)` 节点。"
                        ),
                    )
                )
    return violations


def _planner_accepts_dispatch_hook(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    if any(p.name == "on_before_dispatch" for p in params):
        return True
    pos_count = sum(
        1
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )
    return pos_count >= 4


PlannerCallable = Callable[..., Awaitable[str | dict[str, Any]] | str | dict[str, Any]]


async def generate_workflow_dag_on_demand(
    goal: str,
    repo_context: dict[str, Any] | None = None,
    *,
    planner_call: PlannerCallable,
    models_catalog: Sequence[dict[str, Any]] | None = None,
    budget_policy: BudgetPolicy | None = None,
    provider_quotas: Sequence[ProviderQuotaSnapshotRecord | dict[str, Any]] | None = None,
    allow_write: bool = True,
    gate_commands: Sequence[Any] | None = None,
    require_deliverable: bool = False,
    diff_truncated_requires_codex: bool = False,
    max_calls: int = MAX_PLANNER_GENERATION_CALLS,
    prior_calls_used: int = 0,
    require_budget_context: bool = False,
    budget_manager: BudgetManager | None = None,
    store: NiceStore | None = None,
    mission_id: str | None = None,
    owner_generation: int | None = None,
    planner_provider: str | None = None,
    planner_model: str | None = None,
    planner_reasoning: str | None = None,
    now_epoch_s: float | None = None,
) -> OnDemandDagGenerationResult:
    """Phase 4D.2 bounded on-demand DAG generation (hard cap <= 2 read-only calls).

    - Call 1: Generate v2 DAG JSON from goal + repo_context.
    - Call 2 (only if Call 1 fails topology or 5-rule policy validation): Structured-error self-repair.
    - If Call 2 still fails (or persisted mission/caller planner calls already reached 2), immediately stop
      (never loop) and return `requires_human=True` alongside a deterministic fallback `deep` / `readonly` route decision.
    - When `budget_manager` is supplied (or `require_budget_context=True`), every call performs real
      transactional reservation (`try_reserve -> mark_dispatched -> settle / refund_if_undispatched`) and
      `node_telemetry` accounting; missing `mission_id`/`owner_generation` fails closed.
    """
    ctx = dict(repo_context) if isinstance(repo_context, dict) else {}
    catalog = _normalize_catalog(models_catalog)
    policy = budget_policy or BudgetPolicy()
    effective_max_calls = max(1, min(int(max_calls), MAX_PLANNER_GENERATION_CALLS))

    # Build deterministic safe fallback (Deep for write / Readonly for non-write) upfront
    fallback_ctx = dict(ctx)
    fallback_decision = route_workflow_template(
        goal,
        fallback_ctx,
        models_catalog=catalog,
        budget_policy=policy,
        provider_quotas=provider_quotas,
        allow_write=allow_write,
        now_epoch_s=now_epoch_s,
    )
    if allow_write and fallback_decision.template_id != "deep":
        codex_pressure_fb, _ = _assess_codex_quota_pressure(
            provider_quotas, policy, now_epoch_s=now_epoch_s
        )
        deep_graph = _build_template_graph(
            "deep",
            catalog=catalog,
            pause_after_plan_approved=bool(ctx.get("pause_after_plan_approved", False)),
            offload_non_final_to_antigravity=codex_pressure_fb in ("soft_headroom_low", "hard_blocked"),
        )
        deep_pv = validate_generated_workflow_policy(
            deep_graph,
            goal=goal,
            allow_write=allow_write,
            allowed_models_catalog=catalog,
            enforce_model_whitelist=True,
            gate_commands=gate_commands,
            gate_source="auto" if str(ctx.get("gate_source") or "manual").strip() == "auto" else "manual",
            provider_quotas=provider_quotas,
            budget_policy=policy,
            diff_truncated_requires_codex=diff_truncated_requires_codex,
            require_deliverable=False,
            now_epoch_s=now_epoch_s,
        )
        fallback_decision = WorkflowRouteDecision(
            template_id="deep",
            source="deterministic_template",
            risk_level="high" if deep_pv.is_high_risk else "medium",
            is_high_risk=deep_pv.is_high_risk,
            matched_protected_paths=deep_pv.matched_protected_paths,
            reasons=("fallback_to_deterministic_deep_template",),
            warnings=deep_pv.warnings,
            requires_human_confirmation=True,
            recommend_on_demand_generation=False,
            deliverable=deep_pv.deliverable,
            allow_write=bool(allow_write),
            codex_quota_pressure=codex_pressure_fb,
            independent_reviewer_available=_independent_available(deep_graph, deep_pv.eligible_final_review_providers),
            eligible_final_review_providers=deep_pv.eligible_final_review_providers,
            estimated_node_count=len(deep_graph.nodes),
            estimated_calls=len(deep_graph.nodes),
            graph=deep_graph,
            policy_validation=deep_pv,
            planner_calls_used=0,
        )

    planner_selection = choose_planner_model(catalog)
    if planner_selection is None:
        return OnDemandDagGenerationResult(ok=False, error_code="PLANNER_PROVIDER_UNAVAILABLE",
                                           error_message="没有探测到可用的规划模型。",
                                           fallback_decision=fallback_decision, requires_human=True)
    planner_provider = planner_provider or planner_selection.provider
    planner_model = planner_model or planner_selection.native_model
    planner_reasoning = planner_reasoning or planner_selection.reasoning_level

    # P1-3: Fail-closed when budget accounting is required or partially configured
    if require_budget_context or budget_manager is not None:
        if budget_manager is None or not mission_id or owner_generation is None:
            return OnDemandDagGenerationResult(
                ok=False,
                decision=None,
                fallback_decision=fallback_decision,
                calls_used=0,
                max_calls=effective_max_calls,
                error_code="PLANNER_BUDGET_CONTEXT_REQUIRED",
                error_message="按需 DAG 规划调用缺少完整的 BudgetManager / mission_id / owner_generation 计费上下文。",
                requires_human=True,
            )

    eff_store = store or (budget_manager.store if budget_manager is not None else None)

    def _count_persisted_planner_calls() -> int:
        """Read durable pre-dispatch planner call counter from `missions.plan_rounds`.

        Completely independent of `BudgetPolicy.enabled` and free of 500-row telemetry truncation:
        every real dispatch atomically increments `missions.plan_rounds` inside `BEGIN IMMEDIATE`
        BEFORE the RPC leaves the process.
        """
        if eff_store is not None and mission_id and owner_generation is not None:
            return eff_store.get_planner_calls_used(mission_id, int(owner_generation))
        return 0

    persisted_prior = max(max(0, int(prior_calls_used)), _count_persisted_planner_calls())

    if persisted_prior >= effective_max_calls:
        return OnDemandDagGenerationResult(
            ok=False,
            decision=None,
            fallback_decision=fallback_decision,
            calls_used=0,
            max_calls=effective_max_calls,
            error_code="PLANNER_GENERATION_LIMIT_EXCEEDED",
            error_message=(
                f"当前任务按需 DAG 规划累计调用已达硬上限（{persisted_prior}/{effective_max_calls}），"
                "禁止重复调用绕过上限，请人工确认或回退至确定性 Deep 模板。"
            ),
            requires_human=True,
        )

    codex_pressure, _ = _assess_codex_quota_pressure(
        provider_quotas, policy, now_epoch_s=now_epoch_s
    )

    def _next_planner_reservation_attempt_no(min_attempt: int) -> int:
        """Allocate a monotonically increasing attempt_no from persisted planner reservations.

        Prevents an init-failed (refunded) attempt + same-request retry from colliding with a
        later request's attempt_no when the mission still has remaining planner call capacity.
        """
        if eff_store is None or not mission_id or owner_generation is None:
            return min_attempt
        planner_scope_key = make_budget_scope_key("dag_node", node_id="__planner__")
        existing = [
            int(r.attempt_no)
            for r in eff_store.list_budget_reservations(mission_id)
            if r.owner_generation == int(owner_generation) and r.scope_key == planner_scope_key
        ]
        return max(min_attempt, (max(existing) + 1) if existing else 1)

    previous_errors: list[dict[str, Any]] = []
    last_violations: tuple[WorkflowPolicyViolation, ...] = ()
    calls_used = 0
    remaining_calls = effective_max_calls - persisted_prior
    accepts_hook = _planner_accepts_dispatch_hook(planner_call)

    for local_step in range(1, remaining_calls + 1):
        cur_task = asyncio.current_task()
        if cur_task is not None and cur_task.cancelling() > 0:
            raise asyncio.CancelledError()

        attempt = persisted_prior + local_step
        res_attempt_no = _next_planner_reservation_attempt_no(attempt)
        prompt = _build_on_demand_planner_prompt(
            goal,
            ctx,
            catalog=catalog,
            allow_write=allow_write,
            attempt=attempt,
            previous_errors=previous_errors,
        )

        reservation_id: str | None = None
        if budget_manager is not None and mission_id and owner_generation is not None:
            # Re-check against persisted planner calls before reserving the next slot
            cur_used = _count_persisted_planner_calls()
            if cur_used >= effective_max_calls:
                return OnDemandDagGenerationResult(
                    ok=False,
                    decision=None,
                    fallback_decision=fallback_decision,
                    calls_used=calls_used,
                    max_calls=effective_max_calls,
                    error_code="PLANNER_GENERATION_LIMIT_EXCEEDED",
                    error_message=(
                        f"当前任务按需 DAG 规划累计调用已达硬上限（{cur_used}/{effective_max_calls}），"
                        "已停止自动重试。"
                    ),
                    violations=last_violations,
                    requires_human=True,
                )
            b_dec = budget_manager.try_reserve(
                mission_id=mission_id,
                owner_generation=owner_generation,
                scope_kind="dag_node",
                node_id="__planner__",
                attempt_no=res_attempt_no,
                provider=planner_provider,
                native_model=planner_model,
                is_final_review=False,
                has_review_obligation=bool(allow_write),
                eligible_review_providers=(
                    fallback_decision.eligible_final_review_providers
                    if allow_write
                    else None
                ),
                diff_truncated_requires_codex=(diff_truncated_requires_codex
                    and singleton_review_provider(fallback_decision.graph, catalog) is None),
                now_epoch_s=now_epoch_s,
            )
            if not b_dec.allowed:
                return OnDemandDagGenerationResult(
                    ok=False,
                    decision=None,
                    fallback_decision=fallback_decision,
                    calls_used=calls_used,
                    max_calls=effective_max_calls,
                    error_code=b_dec.reason_code or "PLANNER_BUDGET_DENIED",
                    error_message=b_dec.message or "Planner call denied by BudgetManager.",
                    violations=last_violations,
                    requires_human=True,
                )
            if b_dec.reservation is not None:
                reservation_id = b_dec.reservation.reservation_id

        dispatched = False

        def _on_before_dispatch() -> None:
            nonlocal dispatched
            if dispatched:
                return
            if eff_store is not None and mission_id and owner_generation is not None:
                ok_slot, _new_used, err_code = eff_store.try_consume_planner_call_slot(
                    mission_id,
                    int(owner_generation),
                    max_calls=effective_max_calls,
                    reservation_id=reservation_id,
                )
                if not ok_slot:
                    raise _PlannerDispatchFencedError(
                        err_code or "PLANNER_DISPATCH_FENCED",
                        (
                            f"按需 DAG 规划已达硬上限（{effective_max_calls} 次）或租约被拒绝（{err_code}），"
                            "已在发送前阻断本次调用。"
                        ),
                    )
            elif reservation_id is not None and budget_manager is not None and owner_generation is not None:
                ok_disp, disp_err = budget_manager.mark_dispatched(reservation_id, owner_generation)
                if not ok_disp:
                    raise _PlannerDispatchFencedError(
                        "PLANNER_DISPATCH_FENCED",
                        disp_err or "Failed to mark planner reservation dispatched.",
                    )
            dispatched = True

        t0 = time.monotonic()
        err_category = ""
        dispatch_fenced_code: str | None = None
        dispatch_fenced_msg: str | None = None
        call_cleanup_errors: list[str] = []
        try:
            if accepts_hook:
                raw_res = planner_call(prompt, attempt, list(previous_errors), _on_before_dispatch)
            else:
                _on_before_dispatch()
                raw_res = planner_call(prompt, attempt, list(previous_errors))
            if inspect.isawaitable(raw_res):
                raw_res = await raw_res
        except _PlannerDispatchFencedError as exc:
            err_category = "planner_dispatch_fenced"
            dispatch_fenced_code = exc.code
            dispatch_fenced_msg = exc.message
            raw_res = None
        except PlannerCancelledCleanupError as exc:
            err_category = "planner_cancelled_cleanup_failed"
            call_cleanup_errors.append(str(exc))
            raw_res = None
        except asyncio.CancelledError:
            err_category = "planner_cancelled" if dispatched else "planner_init_error"
            raise
        except Exception as exc:
            active_task = asyncio.current_task()
            if active_task is not None and active_task.cancelling() > 0:
                err_category = "planner_cancelled_cleanup_failed"
                call_cleanup_errors.append(f"cancelled_cleanup_error: {exc}")
                raw_res = None
            else:
                err_category = "planner_call_error" if dispatched else "planner_init_error"
                previous_errors = [
                    {"code": "PLANNER_CALL_FAILED", "message": str(exc)}
                ]
                last_violations = (
                    WorkflowPolicyViolation(
                        code="PLANNER_CALL_FAILED",
                        rule=0,
                        message=f"规划调用异常：{exc}",
                    ),
                )
                raw_res = None
        finally:
            dt_s = max(0.0, time.monotonic() - t0)
            if dispatched:
                calls_used += 1
            cleanup_errors: list[str] = list(call_cleanup_errors)
            if reservation_id is not None and budget_manager is not None and owner_generation is not None:
                try:
                    if dispatched:
                        ok_acc, acc_reason = budget_manager.settle(reservation_id, owner_generation)
                    else:
                        ok_acc, acc_reason = budget_manager.refund_if_undispatched(
                            reservation_id, owner_generation
                        )
                    if not ok_acc:
                        cleanup_errors.append(f"budget_accounting_failed: {acc_reason or 'unknown'}")
                except Exception as exc:
                    cleanup_errors.append(f"budget_accounting_error: {exc}")
            if eff_store is not None and mission_id and owner_generation is not None:
                try:
                    eff_store.upsert_node_telemetry(
                        NodeTelemetryRecord(
                            id=f"tel_{uuid.uuid4().hex[:12]}",
                            mission_id=mission_id,
                            owner_generation=int(owner_generation),
                            scope_kind="dag_node",
                            node_id="__planner__",
                            attempt_no=res_attempt_no,
                            provider=planner_provider,
                            native_model=planner_model,
                            reasoning_level=planner_reasoning,
                            duration_s=dt_s,
                            usage_observation=ObservationKind.UNKNOWN.value,
                            error_category=err_category,
                            created_at=utc_now_iso(),
                        )
                    )
                except Exception as exc:
                    cleanup_errors.append(f"telemetry_write_error: {exc}")
            if cleanup_errors:
                raise RuntimeError("PLANNER_CLEANUP_FAILED: " + "; ".join(cleanup_errors))

        if dispatch_fenced_msg is not None:
            return OnDemandDagGenerationResult(
                ok=False,
                decision=None,
                fallback_decision=fallback_decision,
                calls_used=calls_used,
                max_calls=effective_max_calls,
                error_code=dispatch_fenced_code or "PLANNER_DISPATCH_FENCED",
                error_message=dispatch_fenced_msg,
                violations=last_violations,
                requires_human=True,
            )

        if raw_res is None:
            continue

        # Parse JSON payload
        try:
            payload = (
                dict(raw_res)
                if isinstance(raw_res, dict)
                else extract_single_json_object(str(raw_res))
            )
            raw_graph = payload.get("workflow") if isinstance(payload.get("workflow"), dict) else payload
            parsed_graph = parse_and_validate_workflow_graph(raw_graph)
        except MissionError as exc:
            previous_errors = [
                {
                    "code": exc.code,
                    "message": str(exc),
                    "details": exc.details,
                }
            ]
            last_violations = (
                WorkflowPolicyViolation(
                    code=exc.code,
                    rule=0,
                    message=str(exc),
                ),
            )
            continue
        except Exception as exc:
            previous_errors = [{"code": "INVALID_WORKFLOW_JSON", "message": str(exc)}]
            last_violations = (
                WorkflowPolicyViolation(
                    code="INVALID_WORKFLOW_JSON",
                    rule=0,
                    message=str(exc),
                ),
            )
            continue

        pause_after_plan_req = bool(ctx.get("pause_after_plan_approved", False))
        if pause_after_plan_req:
            parsed_graph = apply_pause_after_plan_to_graph(
                parsed_graph, pause_after_plan_approved=True
            )

        declared_prot: list[str] = []
        raw_declared = payload.get("declared_protected_paths")
        if isinstance(raw_declared, (list, tuple)):
            declared_prot.extend(str(p).strip() for p in raw_declared if str(p).strip())
        ctx_declared = ctx.get("declared_protected_paths")
        if isinstance(ctx_declared, (list, tuple)):
            declared_prot.extend(str(p).strip() for p in ctx_declared if str(p).strip())

        policy_val = validate_generated_workflow_policy(
            parsed_graph,
            goal=goal,
            allow_write=allow_write,
            allowed_models_catalog=catalog,
            enforce_model_whitelist=True,
            gate_commands=gate_commands,
            gate_source="auto" if str(ctx.get("gate_source") or "manual").strip() == "auto" else "manual",
            declared_protected_paths=declared_prot,
            provider_quotas=provider_quotas,
            budget_policy=policy,
            diff_truncated_requires_codex=diff_truncated_requires_codex,
            require_deliverable=require_deliverable,
            now_epoch_s=now_epoch_s,
        )

        extra_violations = validate_pause_after_plan_requirement(
            parsed_graph,
            pause_after_plan_approved=pause_after_plan_req,
            allow_write=allow_write,
        )

        if policy_val.valid and not extra_violations:
            gen_reasons: list[str] = []
            raw_reasons = payload.get("reasons")
            if isinstance(raw_reasons, (list, tuple)):
                gen_reasons.extend(str(r).strip() for r in raw_reasons if str(r).strip())
            if not gen_reasons:
                gen_reasons.append(f"on_demand_dag_generated_in_{calls_used}_call(s)")
            decision = WorkflowRouteDecision(
                template_id="generated",
                source="on_demand_generated",
                risk_level="high" if policy_val.is_high_risk else "medium",
                is_high_risk=policy_val.is_high_risk,
                matched_protected_paths=policy_val.matched_protected_paths,
                reasons=tuple(gen_reasons),
                warnings=policy_val.warnings,
                requires_human_confirmation=bool(
                    policy_val.is_high_risk or not policy_val.deliverable or not _independent_available(parsed_graph, policy_val.eligible_final_review_providers)
                ),
                recommend_on_demand_generation=False,
                deliverable=policy_val.deliverable,
                allow_write=bool(allow_write),
                codex_quota_pressure=codex_pressure,
                independent_reviewer_available=_independent_available(parsed_graph, policy_val.eligible_final_review_providers),
                eligible_final_review_providers=policy_val.eligible_final_review_providers,
                estimated_node_count=len(parsed_graph.nodes),
                estimated_calls=len(parsed_graph.nodes),
                graph=parsed_graph,
                policy_validation=policy_val,
                planner_calls_used=calls_used,
            )
            return OnDemandDagGenerationResult(
                ok=True,
                decision=decision,
                fallback_decision=fallback_decision,
                calls_used=calls_used,
                max_calls=effective_max_calls,
                requires_human=False,
            )

        combined_violations = tuple(policy_val.violations) + tuple(extra_violations)
        last_violations = combined_violations
        previous_errors = [v.to_dict() for v in combined_violations]

    return OnDemandDagGenerationResult(
        ok=False,
        decision=None,
        fallback_decision=fallback_decision,
        calls_used=calls_used,
        max_calls=effective_max_calls,
        error_code="PLANNER_GENERATION_LIMIT_EXCEEDED",
        error_message=(
            f"按需 DAG 生成在 {calls_used}/{effective_max_calls} 次只读调用内仍未通过拓扑与策略门禁，"
            "已停止自动重试，请人工介入或回退至确定性 Deep 模板。"
        ),
        violations=last_violations,
        requires_human=True,
    )

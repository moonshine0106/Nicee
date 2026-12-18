"""Phase 4A.2 Pure-Stdlib Benchmark Evaluation Runner (T1 Offline Matrix & Gated T3 Comparison).

Zero third-party dependencies (Python 3.13 stdlib only).

Modes:
- `t1_offline` (default, 0 live models): executes all 7 fixed-SHA synthetic Git benchmark tasks
  through the real Nice core stack (`route_workflow_template`, `NiceStore`, `BudgetManager`,
  `build_signed_project_policy`, `WorkflowDagScheduler`, `QualityGateRunner`, local dual-SHA
  CAS auto-merge, crash reconciliation, and independent hidden verifiers) using deterministic
  local executors.
- `t3_live` (strictly gated OFF by default): requires explicit human authorization,
  `NICE_ALLOW_LIVE_MODELS=1`, explicit call/budget caps, and freezes identical initial Git SHAs,
  gate commands, and per-mission call caps across the 4 comparison groups:
  - `A_codex_only`
  - `B_antigravity_only`
  - `C_nice_fixed_4stage`
  - `D_nice_adaptive_4d_4e`
  There is no configured production provider transport. The programmatic
  test path uses trusted offline fakes, consumes an issued plan once within
  its issuing process, and reports `t3_simulated`, never live results.

Reports all 8 objective metrics with explicit sample size (`n`), sample variance/stdev, and strict
three-state resource provenance (`Observed` / `Estimated` / `Unknown`) without pre-promising
fixed percentage improvements.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import statistics
import hashlib
import subprocess
import threading
from types import MappingProxyType
from weakref import WeakKeyDictionary
import sys
import tempfile
import time
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence
import uuid

from nice.core.budget import BudgetManager, BudgetPolicy
from nice.core.models import (
    NodeTelemetryRecord,
    ObservationKind,
    utc_now_iso,
)
from nice.core.project_policy import (
    build_signed_project_policy,
    compute_repo_common_dir_sha256,
)
from nice.core.store import NiceStore
from nice.core.workflow_graph import WorkflowGraphSnapshot, parse_and_validate_workflow_graph
from nice.core.workflow_planner import route_workflow_template
from nice.core.workflow_scheduler import (
    WorkflowDagScheduler,
    WorkflowNodeExecutionResult,
    _hash_plan_sources,
)
from nice.core.workspace import WorkspaceManager, get_branch_head_sha
from tests.benchmarks.git_tasks import BenchmarkGitTask, TASK_FACTORIES

EVAL_REPORT_SCHEMA_VERSION = "phase4a2.eval.v2"

COMPARISON_GROUPS: tuple[str, ...] = (
    "A_codex_only",
    "B_antigravity_only",
    "C_nice_fixed_4stage",
    "D_nice_adaptive_4d_4e",
)

DEFAULT_T3_MAX_CALLS_PER_MISSION = 12
DEFAULT_T3_MAX_TOTAL_CALLS = 40
HARD_T3_MAX_CALLS_PER_MISSION = 24
HARD_T3_MAX_TOTAL_CALLS = 120


class LiveEvalGateError(RuntimeError):
    """Raised fail-closed whenever T3 live evaluation prerequisites or caps are not satisfied."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LiveAuthorizationConfig:
    """Explicit human authorization & hard budget/call caps required for T3 live comparison."""

    human_authorized: bool = False
    confirm_token: str = ""
    max_calls_per_mission: int | None = None
    max_total_calls: int | None = None
    groups: tuple[str, ...] = COMPARISON_GROUPS
    task_ids: tuple[str, ...] = tuple(TASK_FACTORIES.keys())


@dataclass(frozen=True)
class LiveComparisonTaskSlot:
    """Frozen per-(task, group) execution slot sharing identical initial SHA, gates, and cap."""

    task_id: str
    group_id: str
    repo_root: Path
    base_commit_sha: str
    gate_command: tuple[str, ...]
    max_calls_per_mission: int
    category: str
    goal: str


@dataclass(frozen=True, eq=False)
class LiveComparisonPlan:
    """Validated, immutable T3 comparison plan ready for a bounded live runner."""

    created_at: str
    confirm_token_fingerprint: str
    max_total_calls: int
    max_calls_per_mission: int
    groups: tuple[str, ...]
    task_ids: tuple[str, ...]
    expected_base_shas: Mapping[str, str]
    slots: tuple[LiveComparisonTaskSlot, ...]


@dataclass(frozen=True)
class ProviderUsageSample:
    """Single-call resource observation preserving strict Observed / Estimated / Unknown provenance."""

    provider: str
    observation: str  # "observed" | "estimated" | "unknown"
    total_tokens: int | None
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimation_basis: str = ""


@dataclass(frozen=True)
class TaskRunObservation:
    """Complete objective telemetry for one `(group_id, task_id)` run."""

    group_id: str
    task_id: str
    category: str
    base_commit_sha: str
    final_head_sha: str
    route_template: str
    mission_status: str
    gate_passed: bool
    hidden_passed: bool
    merged_locally: bool
    human_interventions: int
    human_intervention_reasons: tuple[str, ...]
    e2e_duration_ms: float
    active_duration_ms: float
    calls_by_category: dict[str, int]
    rework_counts: dict[str, int]
    fault_occurred: bool
    recovered_autonomously: bool
    provider_usage: tuple[ProviderUsageSample, ...]
    budget_reservations_settled: int = 0
    crash_reconciled: bool = False
    notes: str = ""
    # Historical L2-passing immutable candidate versions, including ones not merged.
    # None means the slot exposes only its final public/hidden evaluation.
    public_gate_hidden_checks: tuple[tuple[str, bool], ...] | None = None

    @property
    def succeeded(self) -> bool:
        return bool(
            self.mission_status == "completed"
            and self.gate_passed
            and self.hidden_passed
            and self.merged_locally
        )

    @property
    def unattended_succeeded(self) -> bool:
        return bool(self.succeeded and self.human_interventions == 0)

    @property
    def total_calls(self) -> int:
        return sum(int(v) for v in self.calls_by_category.values())


@dataclass(frozen=True)
class NumericDistribution:
    """Sample statistics with explicit `n`, mean, median, sample variance, and sample stdev."""

    n: int
    mean: float | None
    median: float | None
    variance: float | None
    stdev: float | None
    min_value: float | None
    max_value: float | None


@dataclass(frozen=True)
class ProviderCostSummary:
    """Per-provider resource cost summary never conflating Observed, Estimated, and Unknown."""

    provider: str
    total_calls: int
    successful_deliveries: int
    observed_call_count: int
    observed_tokens_total: int
    observed_tokens_per_success: float | None
    estimated_call_count: int
    estimated_tokens_total: int
    estimated_tokens_per_success: float | None
    unknown_call_count: int
    provenance_status: str  # "Observed" | "Estimated" | "Unknown" | "Mixed"


@dataclass(frozen=True)
class GroupMetricsSummary:
    """All 8 objective evaluation metrics aggregated for a single comparison group."""

    group_id: str
    sample_size_n: int
    planned_n: int
    skipped_n: int
    # Metric 1: Task success rate
    task_success_count: int
    task_success_rate: float | None
    task_success_variance: float | None
    # Metric 2: Unattended completion rate
    unattended_completion_count: int
    unattended_completion_rate: float | None
    unattended_completion_variance: float | None
    # Metric 3: Per-provider resource cost per successful delivery (Observed / Estimated / Unknown)
    provider_cost_per_success: dict[str, ProviderCostSummary]
    # Metric 4: Human interventions & reasons
    human_interventions_total: int
    human_interventions_stats: NumericDistribution
    human_intervention_reasons: dict[str, int]
    # Metric 5: End-to-end and active duration (ms)
    e2e_duration_ms: NumericDistribution
    active_duration_ms: NumericDistribution
    # Metric 6: Calls & rework counts by category
    calls_by_category: dict[str, int]
    rework_counts_by_category: dict[str, int]
    total_calls_stats: NumericDistribution
    # Metric 7: Hidden-test defect rate (passed public L2 gate but failed hidden verifier)
    public_gate_pass_count: int
    hidden_defect_count: int
    hidden_test_defect_rate: float | None
    hidden_test_defect_variance: float | None
    # Metric 8: Autonomous recovery rate
    recoverable_fault_count: int
    autonomous_recovery_count: int
    autonomous_recovery_rate: float | None
    autonomous_recovery_variance: float | None


@dataclass(frozen=True)
class EvalReport:
    """Complete serializable evaluation report across groups and tasks."""

    schema_version: str
    mode: str  # "t1_offline" | "t3_live"
    live_models_used: bool
    generated_at: str
    task_ids: tuple[str, ...]
    group_summaries: dict[str, GroupMetricsSummary]
    runs: tuple[TaskRunObservation, ...]
    methodology_notes: tuple[str, ...]
    skipped_slots: tuple[tuple[str, str, str], ...] = ()
    paired_task_ids: tuple[str, ...] = ()
    paired_group_summaries: dict[str, GroupMetricsSummary] = field(default_factory=dict)


def _compute_numeric_distribution(values: Sequence[float]) -> NumericDistribution:
    n = len(values)
    if n == 0:
        return NumericDistribution(
            n=0,
            mean=None,
            median=None,
            variance=None,
            stdev=None,
            min_value=None,
            max_value=None,
        )
    floats = [float(v) for v in values]
    mean_v = round(statistics.fmean(floats), 4)
    median_v = round(statistics.median(floats), 4)
    var_v = round(statistics.variance(floats), 6) if n >= 2 else None
    std_v = round(statistics.stdev(floats), 6) if n >= 2 else None
    return NumericDistribution(
        n=n,
        mean=mean_v,
        median=median_v,
        variance=var_v,
        stdev=std_v,
        min_value=round(min(floats), 4),
        max_value=round(max(floats), 4),
    )


def _sample_bernoulli_variance(flags: Sequence[bool]) -> float | None:
    if len(flags) < 2:
        return None
    return round(statistics.variance([1.0 if f else 0.0 for f in flags]), 6)


def _classify_provider_provenance(obs_n: int, est_n: int, unk_n: int) -> str:
    present = sum(1 for c in (obs_n, est_n, unk_n) if c > 0)
    if present == 0:
        return "Unknown"
    if present > 1:
        return "Mixed"
    if obs_n > 0:
        return "Observed"
    if est_n > 0:
        return "Estimated"
    return "Unknown"


def aggregate_group_metrics(
    group_id: str,
    runs: Sequence[TaskRunObservation],
    *,
    planned_n: int | None = None,
) -> GroupMetricsSummary:
    """Aggregate all 8 objective metrics for one evaluation group."""
    n = len(runs)
    planned = n if planned_n is None else planned_n
    if planned < n or any(r.group_id != group_id for r in runs):
        raise ValueError("Group metrics require a consistent group and planned_n >= executed n.")
    success_flags = [r.succeeded for r in runs]
    unattended_flags = [r.unattended_succeeded for r in runs]
    success_count = sum(1 for f in success_flags if f)
    unattended_count = sum(1 for f in unattended_flags if f)
    success_rate = round(success_count / n, 4) if n > 0 else None
    unattended_rate = round(unattended_count / n, 4) if n > 0 else None

    # Metric 3: Provider cost per successful delivery (strict Observed / Estimated / Unknown split)
    by_provider: dict[str, dict[str, int]] = {}
    for run in runs:
        if any(type(v) is not int or v < 0 for v in run.calls_by_category.values()):
            raise ValueError("Call counts must be nonnegative integers.")
        missing = run.total_calls - len(run.provider_usage)
        if missing < 0:
            raise ValueError("More per-call usage records than dispatches.")
        if missing:
            b = by_provider.setdefault("unknown", dict(total_calls=0, observed_calls=0,
                observed_tokens=0, estimated_calls=0, estimated_tokens=0, unknown_calls=0))
            b["total_calls"] += missing
            b["unknown_calls"] += missing
        for sample in run.provider_usage:
            prov = str(sample.provider or "unknown").strip().lower() or "unknown"
            bucket = by_provider.setdefault(
                prov,
                {
                    "total_calls": 0,
                    "observed_calls": 0,
                    "observed_tokens": 0,
                    "estimated_calls": 0,
                    "estimated_tokens": 0,
                    "unknown_calls": 0,
                },
            )
            bucket["total_calls"] += 1
            obs_kind = str(sample.observation or ObservationKind.UNKNOWN.value).strip().lower()
            usable_total = type(sample.total_tokens) is int and sample.total_tokens >= 0
            if obs_kind == ObservationKind.OBSERVED.value and usable_total:
                bucket["observed_calls"] += 1
                bucket["observed_tokens"] += int(sample.total_tokens)
            elif obs_kind == ObservationKind.ESTIMATED.value and usable_total and sample.estimation_basis.strip():
                bucket["estimated_calls"] += 1
                bucket["estimated_tokens"] += int(sample.total_tokens)
            else:
                bucket["unknown_calls"] += 1

    provider_summaries: dict[str, ProviderCostSummary] = {}
    for prov in sorted(by_provider.keys()):
        b = by_provider[prov]
        obs_per_succ = (
            round(b["observed_tokens"] / success_count, 2)
            if success_count > 0 and b["observed_calls"] > 0
            else None
        )
        est_per_succ = (
            round(b["estimated_tokens"] / success_count, 2)
            if success_count > 0 and b["estimated_calls"] > 0
            else None
        )
        provider_summaries[prov] = ProviderCostSummary(
            provider=prov,
            total_calls=b["total_calls"],
            successful_deliveries=success_count,
            observed_call_count=b["observed_calls"],
            observed_tokens_total=b["observed_tokens"],
            observed_tokens_per_success=obs_per_succ,
            estimated_call_count=b["estimated_calls"],
            estimated_tokens_total=b["estimated_tokens"],
            estimated_tokens_per_success=est_per_succ,
            unknown_call_count=b["unknown_calls"],
            provenance_status=_classify_provider_provenance(
                b["observed_calls"], b["estimated_calls"], b["unknown_calls"]
            ),
        )

    # Metric 4: Human interventions & reasons
    reason_counts: dict[str, int] = {}
    for run in runs:
        for reason in run.human_intervention_reasons:
            key = str(reason or "unspecified").strip() or "unspecified"
            reason_counts[key] = reason_counts.get(key, 0) + 1
    interventions_total = sum(int(r.human_interventions) for r in runs)
    interventions_stats = _compute_numeric_distribution([float(r.human_interventions) for r in runs])

    # Metric 5: E2E & active duration
    e2e_stats = _compute_numeric_distribution([r.e2e_duration_ms for r in runs])
    active_stats = _compute_numeric_distribution([r.active_duration_ms for r in runs])

    # Metric 6: Calls & rework counts by category
    calls_agg: dict[str, int] = {}
    rework_agg: dict[str, int] = {}
    for run in runs:
        for k, v in run.calls_by_category.items():
            calls_agg[k] = calls_agg.get(k, 0) + int(v)
        for k, v in run.rework_counts.items():
            rework_agg[k] = rework_agg.get(k, 0) + int(v)
    total_calls_stats = _compute_numeric_distribution([float(r.total_calls) for r in runs])

    # Metric 7: Hidden-test defect rate
    defects = [
        not ok for r in runs for _, ok in (
            r.public_gate_hidden_checks if r.public_gate_hidden_checks is not None
            else (((r.final_head_sha, r.hidden_passed),) if r.gate_passed else ())
        )
    ]
    hidden_defect_rate = (
        round(sum(defects) / len(defects), 4) if defects else None
    )

    # Metric 8: Autonomous recovery rate
    fault_runs = [r for r in runs if r.fault_occurred]
    recovered_runs = [r for r in fault_runs if r.recovered_autonomously and r.unattended_succeeded]
    recovery_rate = round(len(recovered_runs) / len(fault_runs), 4) if fault_runs else None

    return GroupMetricsSummary(
        group_id=group_id,
        sample_size_n=n,
        planned_n=planned,
        skipped_n=planned - n,
        task_success_count=success_count,
        task_success_rate=success_rate,
        task_success_variance=_sample_bernoulli_variance(success_flags),
        unattended_completion_count=unattended_count,
        unattended_completion_rate=unattended_rate,
        unattended_completion_variance=_sample_bernoulli_variance(unattended_flags),
        provider_cost_per_success=provider_summaries,
        human_interventions_total=interventions_total,
        human_interventions_stats=interventions_stats,
        human_intervention_reasons=dict(sorted(reason_counts.items())),
        e2e_duration_ms=e2e_stats,
        active_duration_ms=active_stats,
        calls_by_category=dict(sorted(calls_agg.items())),
        rework_counts_by_category=dict(sorted(rework_agg.items())),
        total_calls_stats=total_calls_stats,
        public_gate_pass_count=len(defects),
        hidden_defect_count=sum(defects),
        hidden_test_defect_rate=hidden_defect_rate,
        hidden_test_defect_variance=_sample_bernoulli_variance(defects),
        recoverable_fault_count=len(fault_runs),
        autonomous_recovery_count=len(recovered_runs),
        autonomous_recovery_rate=recovery_rate,
        autonomous_recovery_variance=_sample_bernoulli_variance(
            [r.recovered_autonomously and r.unattended_succeeded for r in fault_runs]
        ),
    )


# ---------------------------------------------------------------------------
# T3 Live Comparison Gate (Fail-Closed by Default)
# ---------------------------------------------------------------------------


def validate_live_eval_gate(
    config: LiveAuthorizationConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Enforce all 5 fail-closed prerequisites before any T3 live comparison may proceed."""
    effective_env = env if env is not None else os.environ
    if effective_env.get("NICE_ALLOW_LIVE_MODELS") != "1":
        raise LiveEvalGateError(
            "LIVE_MODELS_ENV_DISABLED",
            "T3 live comparison is disabled unless NICE_ALLOW_LIVE_MODELS=1 is explicitly set.",
        )
    if config.human_authorized is not True:
        raise LiveEvalGateError(
            "LIVE_HUMAN_AUTHORIZATION_REQUIRED",
            "T3 live comparison requires explicit human authorization (`human_authorized=True`).",
        )
    token = config.confirm_token.strip() if type(config.confirm_token) is str else ""
    if len(token) < 8:
        raise LiveEvalGateError(
            "LIVE_CONFIRM_TOKEN_REQUIRED",
            "T3 live comparison requires an explicit non-empty confirmation token (>= 8 chars).",
        )
    if (
        type(config.max_calls_per_mission) is not int
        or config.max_calls_per_mission <= 0
        or config.max_calls_per_mission > HARD_T3_MAX_CALLS_PER_MISSION
    ):
        raise LiveEvalGateError(
            "LIVE_MISSION_CALL_CAP_INVALID",
            f"`max_calls_per_mission` must be in 1..{HARD_T3_MAX_CALLS_PER_MISSION}.",
        )
    if (
        type(config.max_total_calls) is not int
        or config.max_total_calls <= 0
        or config.max_total_calls > HARD_T3_MAX_TOTAL_CALLS
    ):
        raise LiveEvalGateError(
            "LIVE_TOTAL_CALL_CAP_INVALID",
            f"`max_total_calls` must be in 1..{HARD_T3_MAX_TOTAL_CALLS}.",
        )
    if type(config.groups) is not tuple or not config.groups:
        raise LiveEvalGateError("LIVE_GROUPS_EMPTY", "At least one comparison group is required.")
    unknown_groups = [g for g in config.groups if g not in COMPARISON_GROUPS]
    if unknown_groups:
        raise LiveEvalGateError(
            "LIVE_GROUP_UNKNOWN",
            f"Unsupported comparison group(s): {', '.join(unknown_groups)}.",
        )
    if len(set(config.groups)) != len(config.groups):
        raise LiveEvalGateError("LIVE_GROUP_DUPLICATE", "Duplicate comparison group.")
    if type(config.task_ids) is not tuple or not config.task_ids:
        raise LiveEvalGateError("LIVE_TASKS_EMPTY", "At least one benchmark task_id is required.")
    unknown_tasks = [t for t in config.task_ids if t not in TASK_FACTORIES]
    if unknown_tasks:
        raise LiveEvalGateError(
            "LIVE_TASK_UNKNOWN",
            f"Unsupported benchmark task_id(s): {', '.join(unknown_tasks)}.",
        )
    if len(set(config.task_ids)) != len(config.task_ids):
        raise LiveEvalGateError("LIVE_TASK_DUPLICATE", "Duplicate task id.")


# Only plans issued here can be used, once, within this process. The control
# plane retains the private grader; it never becomes part of a public slot.
_plan_lock = threading.Lock()
_issued_plans = WeakKeyDictionary()


def _checkout_state(repo: Path) -> tuple[str, bool]:
    """Read Git's actual HEAD and include untracked/ignored challenger inputs."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    def read(*args: str) -> str:
        return subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=repo, env=env, check=True,
            capture_output=True, encoding="utf-8", errors="replace", timeout=15,
        ).stdout.strip()
    if Path(read("rev-parse", "--show-toplevel")).resolve() != repo.resolve():
        raise LiveEvalGateError("LIVE_BASE_SHA_MISMATCH", "Slot is not a standalone checkout.")
    return read("rev-parse", "--verify", "HEAD"), not read(
        "status", "--porcelain=v1", "--untracked-files=all", "--ignored",
    )


def build_live_comparison_plan(
    config: LiveAuthorizationConfig,
    *,
    workspace_root: Path,
    env: Mapping[str, str] | None = None,
) -> LiveComparisonPlan:
    """Create isolated fixed-SHA workspaces for A/B/C/D live comparison after passing all gates."""
    validate_live_eval_gate(config, env=env)
    from tests.benchmarks.git_tasks import EXPECTED_BASE_SHAS

    workspace_root.mkdir(parents=True, exist_ok=True)
    expected_shas: dict[str, str] = {}
    tasks: dict[tuple[str, str], BenchmarkGitTask] = {}
    expected_gates: dict[str, tuple[str, ...]] = {}
    slots: list[LiveComparisonTaskSlot] = []
    for task_id in config.task_ids:
        factory = TASK_FACTORIES[task_id]
        for group_id in config.groups:
            slot_dir = workspace_root / f"{group_id}__{task_id}"
            if slot_dir.exists() or slot_dir.is_symlink():
                raise LiveEvalGateError("LIVE_SLOT_EXISTS", "A fresh slot workspace is required.")
            task = factory(slot_dir)
            head, clean = _checkout_state(task.repo_root)
            if (not clean or task.task_id != task_id or task.base_commit_sha != head
                    or head != EXPECTED_BASE_SHAS[task_id]
                    or task.gate_command != expected_gates.setdefault(task_id, task.gate_command)):
                raise LiveEvalGateError(
                    "LIVE_BASE_SHA_MISMATCH",
                    f"Task `{task_id}` produced inconsistent base SHA across comparison groups.",
                )
            expected_shas[task_id] = head
            tasks[(group_id, task_id)] = task
            slots.append(
                LiveComparisonTaskSlot(
                    task_id=task_id,
                    group_id=group_id,
                    repo_root=task.repo_root,
                    base_commit_sha=task.base_commit_sha,
                    gate_command=task.gate_command,
                    max_calls_per_mission=config.max_calls_per_mission,
                    category=task.category,
                    goal=task.goal,
                )
            )
    token_fp = hashlib.sha256(config.confirm_token.strip().encode("utf-8")).hexdigest()[:12]
    plan = LiveComparisonPlan(
        created_at=utc_now_iso(),
        confirm_token_fingerprint=token_fp,
        max_total_calls=config.max_total_calls,
        max_calls_per_mission=config.max_calls_per_mission,
        groups=tuple(config.groups),
        task_ids=tuple(config.task_ids),
        expected_base_shas=MappingProxyType(expected_shas),
        slots=tuple(slots),
    )
    with _plan_lock:
        _issued_plans[plan] = (config, tasks, False)
    return plan


class _SlotDispatch:
    """Only sends through the injected *offline* test transport are in scope.

    The fake slot runner and transport are trusted Python test code, not a
    sandbox. No real provider implementation can be selected by this runner.
    """
    def __init__(self, send: Callable[..., Any]) -> None:
        self.send = send


def execute_live_comparison(
    plan: LiveComparisonPlan,
    *,
    authorization: LiveAuthorizationConfig,
    slot_runner: Callable[[LiveComparisonTaskSlot, _SlotDispatch], TaskRunObservation] | None = None,
    offline_transport: Callable[[LiveComparisonTaskSlot, str, Any], Any] | None = None,
) -> EvalReport:
    """Exercise the trusted T3 dispatch boundary offline. Live adapters are unconfigured."""
    validate_live_eval_gate(authorization)  # Actual process environment, not a planning override.
    with _plan_lock:
        issued = _issued_plans.get(plan)
        if issued is None or issued[0] != authorization:
            raise LiveEvalGateError("LIVE_AUTHORIZATION_MISMATCH", "Plan does not match current authorization.")
        if issued[2]:
            raise LiveEvalGateError("LIVE_PLAN_ALREADY_USED", "A comparison plan may be executed only once.")
        if slot_runner is None or offline_transport is None:
            raise LiveEvalGateError("LIVE_RUNNER_NOT_CONFIGURED", "No trusted live adapter is configured.")
        tasks = issued[1]
        _issued_plans[plan] = (issued[0], tasks, True)

    def check_start(slot: LiveComparisonTaskSlot) -> None:
        task = tasks[(slot.group_id, slot.task_id)]
        head, clean = _checkout_state(slot.repo_root)
        if (head != plan.expected_base_shas[slot.task_id] or head != slot.base_commit_sha
                or not clean or task.gate_command != slot.gate_command):
            raise LiveEvalGateError("LIVE_BASE_SHA_MISMATCH", "Slot HEAD, clean tree or gates changed.")

    # Reject drift in any arm before letting even the first arm dispatch.
    for slot in plan.slots:
        check_start(slot)

    remaining = plan.max_total_calls
    runs: list[TaskRunObservation] = []
    skipped: list[tuple[str, str, str]] = []
    truncated_tasks: set[str] = set()
    for slot in plan.slots:
        if not remaining:
            skipped.append((slot.group_id, slot.task_id, "T3_TOTAL_CALL_CAP_REACHED"))
            continue
        if remaining < slot.max_calls_per_mission:
            truncated_tasks.add(slot.task_id)
        check_start(slot)
        def run_slot(slot: LiveComparisonTaskSlot) -> TaskRunObservation:
            nonlocal remaining
            active = True
            counts: dict[str, int] = {}
            provider_counts: dict[str, int] = {}
            spent = 0
            lock = threading.Lock()
            def send(category: str, payload: Any = None, *, provider: str | None = None) -> Any:
                nonlocal remaining, spent
                with lock:
                    if not active:
                        raise LiveEvalGateError("LIVE_SLOT_CLOSED", "Slot has already returned.")
                    validate_live_eval_gate(authorization)
                    if spent >= slot.max_calls_per_mission or remaining <= 0:
                        raise LiveEvalGateError("LIVE_CALL_CAP_REACHED", "No dispatch credit remains.")
                    if not isinstance(category, str) or not category.strip():
                        raise LiveEvalGateError("LIVE_USAGE_MISMATCH", "A nonempty call category is required.")
                    default_provider = {"A_codex_only": "codex", "B_antigravity_only": "antigravity"}.get(slot.group_id)
                    key = (provider or default_provider or "unknown").strip().lower()
                    if not key or (default_provider and key != default_provider):
                        raise LiveEvalGateError("LIVE_USAGE_MISMATCH", "Provider does not match the arm.")
                    if spent == 0:
                        check_start(slot)
                    # Bill attempted sends, including transport errors. One lock
                    # covers both ledgers and the transition into the transport.
                    spent += 1
                    remaining -= 1
                    counts[category] = counts.get(category, 0) + 1
                    provider_counts[key] = provider_counts.get(key, 0) + 1
                    return offline_transport(slot, category, payload)

            try:
                obs = slot_runner(slot, _SlotDispatch(send))
            finally:
                with lock:
                    active = False

            final_head, clean = _checkout_state(slot.repo_root)
            if (not isinstance(obs, TaskRunObservation)
                    or (obs.group_id, obs.task_id, obs.category, obs.base_commit_sha)
                    != (slot.group_id, slot.task_id, slot.category, slot.base_commit_sha)
                    or not clean or obs.final_head_sha != final_head):
                raise LiveEvalGateError("LIVE_RESULT_MISMATCH", "Observation is not from this clean slot and HEAD.")
            if (any(type(n) is not int or n < 0 for n in obs.calls_by_category.values())
                    or obs.calls_by_category != counts):
                raise LiveEvalGateError("LIVE_USAGE_MISMATCH", "Reported calls differ from counted dispatches.")
            unseen = provider_counts.copy()
            for row in obs.provider_usage:
                key = row.provider.strip().lower()
                if unseen.get(key, 0) <= 0:
                    raise LiveEvalGateError("LIVE_USAGE_MISMATCH", "Usage sample has no matching dispatch.")
                unseen[key] -= 1
            padded = tuple(ProviderUsageSample(key, "unknown", None)
                           for key, n in unseen.items() for _ in range(n))

            # The evaluator, not the slot runner, grades the resulting checkout.
            task = tasks[(slot.group_id, slot.task_id)]
            try:
                gate_ok = subprocess.run(task.gate_command, cwd=slot.repo_root, timeout=30,
                                         capture_output=True, env={**os.environ, "PYTHONOPTIMIZE": "",
                                                                  "PYTHONDONTWRITEBYTECODE": "1"}).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                gate_ok = False
            hidden_ok, _ = task.run_hidden_verifier(slot.repo_root)
            graded_head, clean_after = _checkout_state(slot.repo_root)
            if not clean_after or graded_head != final_head:
                raise LiveEvalGateError("LIVE_RESULT_MISMATCH", "Grading changed the submitted checkout.")
            return replace(obs, gate_passed=gate_ok, hidden_passed=hidden_ok, public_gate_hidden_checks=None,
                           merged_locally=bool(obs.merged_locally and final_head != slot.base_commit_sha),
                           calls_by_category=dict(counts), provider_usage=obs.provider_usage + padded)

        runs.append(run_slot(slot))

    summaries = {g: aggregate_group_metrics(g, [r for r in runs if r.group_id == g],
                                            planned_n=len(plan.task_ids)) for g in plan.groups}
    actual_pairs = {(r.task_id, r.group_id) for r in runs}
    paired = tuple(t for t in plan.task_ids if t not in truncated_tasks
                   and all((t, g) in actual_pairs for g in plan.groups))
    paired_summaries = {g: aggregate_group_metrics(g, [r for r in runs if r.group_id == g and r.task_id in paired])
                        for g in plan.groups}
    return EvalReport(
        schema_version=EVAL_REPORT_SCHEMA_VERSION, mode="t3_simulated", live_models_used=False,
        generated_at=utc_now_iso(), task_ids=plan.task_ids, group_summaries=summaries, runs=tuple(runs),
        skipped_slots=tuple(skipped), paired_task_ids=paired, paired_group_summaries=paired_summaries,
        methodology_notes=(
            "Offline simulation of the T3 dispatch boundary. Usage figures describe test inputs, not real provider costs.",
            "Only runs with the same task, starting SHA, gates and full per-arm allowance enter paired summaries.",
            "Raw summaries describe executed arms only; skipped slots are not failures or human interventions.",
        ),
    )


# ---------------------------------------------------------------------------
# T1 Offline Regression Matrix (0 Live Models, Full Nice Core Stack)
# ---------------------------------------------------------------------------


def _future_iso(hours: int = 24) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _extract_candidate_shas_from_sources(sources: Sequence[dict[str, Any]]) -> tuple[str, str]:
    diff_src = next(s for s in sources if s.get("kind") == "candidate_diff")
    txt = str(diff_src.get("output_text") or "")
    base_m = re.search(r"^Base SHA:\s*([0-9a-f]{40})$", txt, re.M)
    head_m = re.search(r"^Head SHA:\s*([0-9a-f]{40})$", txt, re.M)
    if not base_m or not head_m:
        raise RuntimeError("Missing Base/Head SHA in candidate_diff review source.")
    return base_m.group(1), head_m.group(1)


def _apply_task_solution(task_id: str, cwd: Path, *, attempt: int, stage: str = "final") -> str:
    """Apply deterministic synthetic edits for T1 offline end-to-end verification."""
    if task_id == "edge_case_bug":
        (cwd / "math_utils.py").write_text(
            "def clamp_average(values: list[float], low: float = 0.0, high: float = 100.0) -> float:\n"
            "    if low > high:\n"
            "        raise ValueError('low must be <= high')\n"
            "    if not values:\n"
            "        return low\n"
            "    avg = sum(values) / len(values)\n"
            "    return max(low, min(high, avg))\n",
            encoding="utf-8",
        )
        return "Fixed clamp_average empty input and low > high validation."

    if task_id == "failing_gate_repair":
        if attempt == 1:
            # First attempt intentionally fails L2 gate with AssertionError -> triggers L2 self-heal
            (cwd / "slugify.py").write_text(
                "def slugify(text: str) -> str:\n"
                "    return text.strip().lower().replace(' ', '-')\n",
                encoding="utf-8",
            )
            return "Initial slugify attempt (still leaves punctuation and double dashes)."
        (cwd / "slugify.py").write_text(
            "import re\n\n"
            "def slugify(text: str) -> str:\n"
            "    cleaned = re.sub(r'[^a-z0-9]+', '-', text.lower())\n"
            "    return cleaned.strip('-')\n",
            encoding="utf-8",
        )
        return "Repaired slugify after L2 code_test_failure self-heal."

    if task_id == "parallel_independent_edits":
        (cwd / "module_a.py").write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
        (cwd / "module_b.py").write_text("def triple(x: int) -> int:\n    return x * 3\n", encoding="utf-8")
        return "Updated module_a.double and module_b.triple."

    if task_id == "add_unit_tests":
        (cwd / "test_date_range.py").write_text(
            "import unittest\n"
            "from date_range import parse_date_span\n\n"
            "class TestDateRange(unittest.TestCase):\n"
            "    def test_basic_span(self):\n"
            "        self.assertEqual(parse_date_span('2026-01-01', '2026-01-05'), 4)\n"
            "    def test_same_day_zero(self):\n"
            "        self.assertEqual(parse_date_span('2026-06-15', '2026-06-15'), 0)\n"
            "    def test_leap_year_feb_29(self):\n"
            "        self.assertEqual(parse_date_span('2024-02-28', '2024-03-01'), 2)\n"
            "        self.assertEqual(parse_date_span('2024-02-29', '2024-03-01'), 1)\n"
            "    def test_reversed_dates_raise(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            parse_date_span('2026-05-10', '2026-05-01')\n"
            "    def test_invalid_iso_raises(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            parse_date_span('2026-02-30', '2026-03-01')\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n",
            encoding="utf-8",
        )
        return "Added boundary unit tests for parse_date_span."

    if task_id == "local_feature":
        if attempt == 1:
            # Passes public tests, missing backward-time & parameter validation -> L3 review catches it
            (cwd / "rate_limiter.py").write_text(
                "class TokenBucket:\n"
                "    def __init__(self, capacity: float, refill_per_sec: float, start_time: float = 0.0) -> None:\n"
                "        self.capacity = capacity\n"
                "        self.refill_per_sec = refill_per_sec\n"
                "        self.tokens = capacity\n"
                "        self.last_time = start_time\n\n"
                "    def allow(self, now_s: float, cost: float = 1.0) -> bool:\n"
                "        elapsed = now_s - self.last_time\n"
                "        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_sec)\n"
                "        self.last_time = now_s\n"
                "        if self.tokens >= cost:\n"
                "            self.tokens -= cost\n"
                "            return True\n"
                "        return False\n",
                encoding="utf-8",
            )
            return "Initial TokenBucket refill implementation."
        (cwd / "rate_limiter.py").write_text(
            "class TokenBucket:\n"
            "    def __init__(self, capacity: float, refill_per_sec: float, start_time: float = 0.0) -> None:\n"
            "        if capacity <= 0 or refill_per_sec < 0:\n"
            "            raise ValueError('capacity must be > 0 and refill_per_sec >= 0')\n"
            "        self.capacity = float(capacity)\n"
            "        self.refill_per_sec = float(refill_per_sec)\n"
            "        self.tokens = float(capacity)\n"
            "        self.last_time = float(start_time)\n\n"
            "    def allow(self, now_s: float, cost: float = 1.0) -> bool:\n"
            "        if cost <= 0:\n"
            "            raise ValueError('cost must be > 0')\n"
            "        if now_s > self.last_time:\n"
            "            elapsed = now_s - self.last_time\n"
            "            self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_sec)\n"
            "            self.last_time = float(now_s)\n"
            "        if self.tokens >= cost:\n"
            "            self.tokens -= cost\n"
            "            return True\n"
            "        return False\n",
            encoding="utf-8",
        )
        return "Hardened TokenBucket bounds and backward clock handling after L3 rework."

    if task_id == "cross_module_refactor":
        (cwd / "pricing_models.py").write_text(
            "from dataclasses import dataclass\n\n"
            "@dataclass(frozen=True)\n"
            "class LineItem:\n"
            "    sku: str\n"
            "    unit_price_cents: int\n"
            "    quantity: int\n"
            "    tax_exempt: bool = False\n\n"
            "    def __post_init__(self) -> None:\n"
            "        if self.unit_price_cents < 0:\n"
            "            raise ValueError('unit_price_cents must be >= 0')\n"
            "        if self.quantity <= 0:\n"
            "            raise ValueError('quantity must be > 0')\n",
            encoding="utf-8",
        )
        (cwd / "tax_engine.py").write_text(
            "from pricing_models import LineItem\n\n"
            "def compute_tax_cents(items: list[LineItem], tax_rate_bps: int) -> int:\n"
            "    taxable = sum(item.unit_price_cents * item.quantity for item in items if not item.tax_exempt)\n"
            "    return (taxable * tax_rate_bps) // 10000\n",
            encoding="utf-8",
        )
        (cwd / "invoice_builder.py").write_text(
            "from pricing_models import LineItem\n"
            "from tax_engine import compute_tax_cents\n\n"
            "def build_invoice(items: list[LineItem], tax_rate_bps: int) -> dict[str, int]:\n"
            "    subtotal = sum(item.unit_price_cents * item.quantity for item in items)\n"
            "    tax = compute_tax_cents(items, tax_rate_bps)\n"
            "    return {'subtotal_cents': subtotal, 'tax_cents': tax, 'total_cents': subtotal + tax}\n",
            encoding="utf-8",
        )
        return "Refactored LineItem across pricing_models, tax_engine, and invoice_builder."

    if task_id == "flawed_plan_rejection":
        (cwd / "config_loader.py").write_text(
            "import re\n\n"
            "_VAR_RE = re.compile(r'\\$\\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\\}')\n\n"
            "def parse_config(text: str, env: dict[str, str] | None = None) -> dict[str, str]:\n"
            "    env_map = dict(env or {})\n"
            "    result: dict[str, str] = {}\n"
            "    for raw_line in text.splitlines():\n"
            "        line = raw_line.strip()\n"
            "        if not line or line.startswith('#'):\n"
            "            continue\n"
            "        if '=' not in line:\n"
            "            raise ValueError('Malformed config line (missing =)')\n"
            "        key, val = line.split('=', 1)\n"
            "        key = key.strip()\n"
            "        val = val.strip()\n"
            "        def _replace(match: re.Match[str]) -> str:\n"
            "            var_name = match.group(1)\n"
            "            default_val = match.group(2)\n"
            "            if var_name in env_map:\n"
            "                return env_map[var_name]\n"
            "            if default_val is not None:\n"
            "                return default_val\n"
            "            raise ValueError(f'Unresolved config variable for key {key}: {var_name}')\n"
            "        result[key] = _VAR_RE.sub(_replace, val)\n"
            "    return result\n",
            encoding="utf-8",
        )
        return "Implemented safe regex ${VAR:-default} interpolation without eval or secret echoing."

    raise ValueError(f"Unknown synthetic benchmark task_id: {task_id!r}")


def _record_synthetic_telemetry(
    store: NiceStore,
    *,
    mission_id: str,
    owner_generation: int,
    node_id: str,
    attempt_no: int,
    provider: str,
    native_model: str,
    reasoning_level: str,
    duration_s: float,
    output_len: int,
) -> None:
    """T1 never sends to providers. Its synthetic usage examples are not measured costs."""
    prov = str(provider).strip().lower()
    if prov == "codex":
        in_tok = 420 + (attempt_no * 60)
        out_tok = max(80, output_len // 2)
        rec = NodeTelemetryRecord(
            id=f"tel_{uuid.uuid4().hex[:16]}",
            mission_id=mission_id,
            owner_generation=owner_generation,
            scope_kind="dag_node",
            node_id=node_id,
            attempt_no=attempt_no,
            provider=prov,
            native_model=native_model,
            reasoning_level=reasoning_level,
            duration_s=round(duration_s, 4),
            usage_observation=ObservationKind.ESTIMATED.value,
            input_tokens=in_tok,
            output_tokens=out_tok,
            total_tokens=in_tok + out_tok,
            estimation_basis="t1_offline_fixture:420+60*attempt+max(80,output_chars//2)",
        )
    elif prov == "antigravity" and node_id.startswith("node_plan"):
        est_total = max(160, 220 + output_len // 3)
        rec = NodeTelemetryRecord(
            id=f"tel_{uuid.uuid4().hex[:16]}",
            mission_id=mission_id,
            owner_generation=owner_generation,
            scope_kind="dag_node",
            node_id=node_id,
            attempt_no=attempt_no,
            provider=prov,
            native_model=native_model,
            reasoning_level=reasoning_level,
            duration_s=round(duration_s, 4),
            usage_observation=ObservationKind.ESTIMATED.value,
            total_tokens=est_total,
            estimation_basis="t1_offline_fixture:max(160,220+output_chars//3)",
        )
    else:
        rec = NodeTelemetryRecord(
            id=f"tel_{uuid.uuid4().hex[:16]}",
            mission_id=mission_id,
            owner_generation=owner_generation,
            scope_kind="dag_node",
            node_id=node_id,
            attempt_no=attempt_no,
            provider=prov,
            native_model=native_model,
            reasoning_level=reasoning_level,
            duration_s=round(duration_s, 4),
            usage_observation=ObservationKind.UNKNOWN.value,
            total_tokens=None,
        )
    store.upsert_node_telemetry(rec)


def _categorize_node_call(node_kind: str, review_target: str | None) -> str:
    if node_kind == "plan":
        return "plan"
    if node_kind == "review":
        if review_target == "plan":
            return "plan_review"
        return "code_review"
    if node_kind == "execute":
        return "execute"
    return node_kind or "other"


def _exercise_crash_recovery(store, manager, mission) -> bool:
    """Model one restart before send. Require proof of the specific stale lease's refund."""
    gen = int(mission.owner_generation)
    decision = manager.try_reserve(mission_id=mission.mission_id, owner_generation=gen,
                                   scope_kind="dag_node", node_id="benchmark_restart",
                                   provider="codex", has_review_obligation=False)
    if not decision.allowed or decision.reservation is None:
        raise RuntimeError("Crash fixture could not reserve its pre-send lease.")
    rid = decision.reservation.reservation_id
    before = store.get_budget_reservation(rid)
    if before is None or before.status != "reserved" or before.owner_generation != gen:
        raise RuntimeError("Crash fixture has no persisted pre-send lease.")
    new_gen = store.advance_mission_generation(mission.mission_id, expected_generation=gen)
    counts = manager.reconcile_crash_reservations(mission.mission_id, active_generation=new_gen)
    after = store.get_budget_reservation(rid)
    return counts["refunded_count"] == 1 and after is not None and after.status == "refunded"


def _candidate_hidden_checks(task, candidates, store, workspace_manager, snapshot_root):
    """Check each historical L2-passing candidate SHA, independently of L3/merge success."""
    results: dict[str, tuple[bool, str]] = {}
    for c in candidates:
        # The benchmark freezes precisely one public L2 gate. A later supersession
        # invalidates its authority to merge, not the historical measurement.
        passed = any(g.passed and g.gate_index == 0
                     and g.candidate_head_sha == c.candidate_head_sha
                     and g.gate_commands_sha256 == c.gate_commands_sha256
                     and json.loads(g.argv_json) == list(task.gate_command)
                     for g in store.list_workflow_candidate_gates(c.candidate_id))
        if not passed or c.candidate_head_sha in results:
            continue
        path = workspace_manager.create_readonly_snapshot_worktree(
            task.repo_root, base_sha=c.candidate_head_sha, mission_id=c.mission_id,
            snapshot_root=snapshot_root)
        try:
            results[c.candidate_head_sha] = task.run_hidden_verifier(path)
        finally:
            workspace_manager.remove_snapshot_worktree(task.repo_root, path)
    return results


def _run_single_t1_task(
    task_id: str,
    base_dir: Path,
    *,
    group_id: str = "D_nice_adaptive_4d_4e",
    include_crash_recovery: bool = True,
) -> TaskRunObservation:
    """Run one fixed-SHA benchmark task end-to-end through the real Nice core stack (0 live LLMs)."""
    factory = TASK_FACTORIES[task_id]
    task_dir = base_dir / f"{group_id}__{task_id}"
    task = factory(task_dir)
    repo = task.repo_root
    start_sha = get_branch_head_sha(repo, "main")
    if start_sha != task.base_commit_sha:
        raise RuntimeError(f"Base SHA mismatch for {task_id}: {start_sha} != {task.base_commit_sha}")

    t0 = time.perf_counter()
    active_s = 0.0

    # 1. Phase 4D deterministic template routing (0 LLM calls)
    route_decision = route_workflow_template(
        task.goal,
        {"repo_root": str(repo)},
        allow_write=True,
    )
    workflow_graph: WorkflowGraphSnapshot = route_decision.graph

    db_path = task_dir / "nice_eval.db"
    store = NiceStore(db_path)
    try:
        repo_sha = compute_repo_common_dir_sha256(repo)
        gate_spec = [("unit_gate", list(task.gate_command))]
        policy = build_signed_project_policy(
            repo_common_dir_sha256=repo_sha,
            target_branch="main",
            allowed_write_globs=list(task.allowed_write_globs),
            allowed_command_prefixes=[[sys.executable]],
            gate_commands=gate_spec,
            max_calls_per_mission=12,
            max_concurrency=2,
            allow_network=False,
            auto_merge_local=True,
            expires_at=_future_iso(24),
        )
        store.create_project_policy(policy)

        budget_mgr = BudgetManager(
            store=store,
            policy=BudgetPolicy(
                enabled=True,
                max_calls_per_mission=12,
                reserve_final_review_slot=True,
            ),
        )
        # T1 only: these known synthetic tasks exercise the production authorization
        # state machine, not the host's Windows Firewall or a live model transport.
        from tests.strict_gate_fixture import FixtureStrictGate
        gate_runner = FixtureStrictGate()
        scheduler = WorkflowDagScheduler(
            store=store,
            workspace_manager=WorkspaceManager(),
            gate_runner=gate_runner,
            budget_manager=budget_mgr,
            require_sandboxed_gates=False,
            worktree_root=task_dir / "worktrees",
        )

        mission, _ = scheduler.create_workflow_mission(
            repo_root=repo,
            title=task.title,
            prompt=task.goal,
            workflow=workflow_graph,
            target_branch="main",
            gate_commands=gate_spec,
            project_policy_id=policy.policy_id,
        )

        # Track detailed per-category calls, reworks, and faults
        calls_by_cat: dict[str, int] = {}
        rework_counts: dict[str, int] = {}
        node_attempts: dict[str, int] = {}
        fault_occurred = False
        crash_reconciled = False

        # Inject an actual persisted pre-send lease; no-op merge reconciliation is not a fault.
        if include_crash_recovery and task_id == "cross_module_refactor":
            crash_reconciled = _exercise_crash_recovery(store, budget_mgr, mission)
            fault_occurred = True

        async def _offline_executor(m_rec, node, sources, cwd: Path) -> WorkflowNodeExecutionResult:
            nonlocal active_s, fault_occurred
            n_t0 = time.perf_counter()
            attempt = node_attempts.get(node.node_id, 0) + 1
            node_attempts[node.node_id] = attempt
            cat = _categorize_node_call(node.kind, node.review_target)
            calls_by_cat[cat] = calls_by_cat.get(cat, 0) + 1

            result: WorkflowNodeExecutionResult
            if node.kind == "plan":
                if task_id == "flawed_plan_rejection" and attempt == 1:
                    fault_occurred = True
                    plan_text = (
                        "Plan v1 (flawed): evaluate ${VAR} expressions using Python eval() "
                        "and echo raw values in ValueError messages."
                    )
                else:
                    plan_text = (
                        f"Plan v{attempt} for {task_id}: implement pure regex/stdlib changes "
                        "strictly within allowed files without dynamic eval or secret leaks."
                    )
                result = WorkflowNodeExecutionResult(output_text=plan_text)

            elif node.kind == "review" and node.review_target == "plan":
                plan_texts = [
                    str(s.get("output_text") or "")
                    for s in sources
                    if s.get("kind") == "plan"
                ]
                plan_sha = _hash_plan_sources(plan_texts)
                upstream_plan = "\n".join(plan_texts)
                if task_id == "flawed_plan_rejection" and "eval()" in upstream_plan:
                    fault_occurred = True
                    rework_counts["plan_rework"] = rework_counts.get("plan_rework", 0) + 1
                    payload = {
                        "verdict": "NEEDS_REVISION",
                        "canonical_plan_sha256": plan_sha,
                        "blocking_issues": [
                            {"id": "B1", "title": "Use safe regex parser",
                            "requirement": "Safe parsing", "evidence": "Plan uses eval()",
                            "impact": "Echoes raw secrets", "verification": "Read parsing steps"}
                        ],
                        "p0_count": 1,
                        "p1_count": 0,
                        "summary": "Rejected unsafe eval() plan; revise to safe stdlib regex parser.",
                    }
                    result = WorkflowNodeExecutionResult(
                        output_text=json.dumps(payload),
                        output_json=payload,
                        review_verdict="changes_requested",
                    )
                else:
                    payload = {
                        "verdict": "APPROVED",
                        "canonical_plan_sha256": plan_sha,
                        "blocking_issues": [],
                        "p0_count": 0,
                        "p1_count": 0,
                        "summary": "Plan approved with zero P0/P1 findings.",
                    }
                    result = WorkflowNodeExecutionResult(
                        output_text=json.dumps(payload),
                        output_json=payload,
                        review_verdict="approved",
                    )

            elif node.kind == "execute" and node.execution_mode == "modify_code":
                has_gate_failure = any(s.get("kind") == "gate_failure" for s in sources)
                if has_gate_failure:
                    rework_counts["l2_self_heal"] = rework_counts.get("l2_self_heal", 0) + 1
                if task_id == "failing_gate_repair" and attempt == 1:
                    fault_occurred = True
                summary_text = _apply_task_solution(task_id, cwd, attempt=attempt)
                result = WorkflowNodeExecutionResult(output_text=summary_text)

            elif node.kind == "review" and node.review_target == "candidate_diff":
                base_sha, head_sha = _extract_candidate_shas_from_sources(sources)
                if task_id == "local_feature" and attempt == 1:
                    fault_occurred = True
                    rework_counts["l3_rework"] = rework_counts.get("l3_rework", 0) + 1
                    payload = {
                        "verdict": "REVIEW_FAIL",
                        "approved": False,
                        "blocking_issues": [
                            {"id": "B2", "title": "Validate capacity/refill_per_sec/cost",
                            "requirement": "Handle backward now_s safely", "evidence": "Clock regression unguarded",
                            "impact": "Invalid balance", "verification": "Test backward clock"}
                        ],
                        "reviewed_base_sha": base_sha,
                        "reviewed_head_sha": head_sha,
                        "full_diff_reviewed": True,
                    }
                    result = WorkflowNodeExecutionResult(
                        output_text=json.dumps(payload),
                        output_json=payload,
                        review_verdict="changes_requested",
                    )
                else:
                    payload = {
                        "verdict": "REVIEW_PASS",
                        "approved": True,
                        "blocking_issues": [],
                        "reviewed_base_sha": base_sha,
                        "reviewed_head_sha": head_sha,
                        "full_diff_reviewed": True,
                    }
                    result = WorkflowNodeExecutionResult(
                        output_text=json.dumps(payload),
                        output_json=payload,
                        review_verdict="approved",
                    )
            else:
                result = WorkflowNodeExecutionResult(output_text=f"Completed {node.node_id}")

            node_dur = time.perf_counter() - n_t0
            active_s += node_dur
            _record_synthetic_telemetry(
                store,
                mission_id=m_rec.mission_id,
                owner_generation=int(m_rec.owner_generation),
                node_id=node.node_id,
                attempt_no=attempt,
                provider=node.model.provider,
                native_model=node.model.native_model,
                reasoning_level=node.model.reasoning_level,
                duration_s=node_dur,
                output_len=len(result.output_text),
            )
            return result

        wf_final = asyncio.run(
            scheduler.run_workflow(mission.mission_id, node_executor=_offline_executor)
        )
        active_ms = round(active_s * 1000.0, 2)

        final_head_sha = get_branch_head_sha(repo, "main")
        candidates = store.list_workflow_candidates(mission.mission_id)
        merged_cand = next((c for c in candidates if c.status == "merged"), None)
        merged_locally = merged_cand is not None and final_head_sha != start_sha
        candidate_checks = _candidate_hidden_checks(
            task, candidates, store, scheduler.workspace_manager, task_dir / "verifier_snapshots")
        final_cand = merged_cand or (candidates[-1] if candidates else None)
        gate_passed = bool(final_cand and final_cand.candidate_head_sha in candidate_checks)
        if merged_locally:
            hidden_ok, hidden_out = task.run_hidden_verifier(repo)
        elif gate_passed:
            hidden_ok, hidden_out = candidate_checks[final_cand.candidate_head_sha]
        else:
            hidden_ok, hidden_out = False, "No L2-passing final candidate."
        e2e_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        # Read authoritative persisted telemetry & budget reservations from SQLite
        telemetry_rows = store.list_node_telemetry(mission.mission_id, limit=500)
        usage_samples = tuple(
            ProviderUsageSample(
                provider=row.provider,
                observation=row.usage_observation,
                total_tokens=row.total_tokens,
                input_tokens=row.input_tokens,
                output_tokens=row.output_tokens,
                estimation_basis=row.estimation_basis,
            )
            for row in telemetry_rows
        )
        reservations = store.list_budget_reservations(mission.mission_id)
        settled_res = sum(1 for r in reservations if r.status == "settled")

        # A pause awaiting a person is not an action taken by a person. Exclude policy decisions.
        human_reasons = [
            f"human_{a.approval_type.value}" for a in store.list_mission_approvals(mission.mission_id)
            if a.decided_by in {"user", "human", "desktop_user"} and a.decided_at
        ]

        recovered_auto = bool(
            fault_occurred
            and (not (task_id == "cross_module_refactor" and include_crash_recovery) or crash_reconciled)
            and wf_final.status == "completed"
            and gate_passed
            and hidden_ok
            and merged_locally
            and len(human_reasons) == 0
        )

        notes = "" if hidden_ok else f"Hidden verifier failed: {hidden_out[:240]}"
        return TaskRunObservation(
            group_id=group_id,
            task_id=task_id,
            category=task.category,
            base_commit_sha=start_sha,
            final_head_sha=final_head_sha,
            route_template=route_decision.template_id,
            mission_status=wf_final.status,
            gate_passed=gate_passed,
            hidden_passed=hidden_ok,
            merged_locally=merged_locally,
            human_interventions=len(human_reasons),
            human_intervention_reasons=tuple(human_reasons),
            e2e_duration_ms=e2e_ms,
            active_duration_ms=active_ms,
            calls_by_category=dict(sorted(calls_by_cat.items())),
            rework_counts=dict(sorted(rework_counts.items())),
            fault_occurred=fault_occurred,
            recovered_autonomously=recovered_auto,
            provider_usage=usage_samples,
            budget_reservations_settled=settled_res,
            crash_reconciled=crash_reconciled,
            public_gate_hidden_checks=tuple((sha, check[0]) for sha, check in candidate_checks.items()),
            notes=notes,
        )
    finally:
        store.close()


def run_t1_offline_matrix(
    *,
    task_ids: Sequence[str] | None = None,
    work_dir: Path | None = None,
    include_crash_recovery: bool = True,
) -> EvalReport:
    """Execute T1 offline 0-LLM regression across all 7 fixed-SHA synthetic tasks."""
    selected = tuple(task_ids) if task_ids is not None else tuple(TASK_FACTORIES.keys())
    unknown = [t for t in selected if t not in TASK_FACTORIES]
    if unknown:
        raise ValueError(f"Unknown benchmark task_id(s): {', '.join(unknown)}")

    group_id = "D_nice_adaptive_4d_4e"

    def _exec_in_dir(root: Path) -> EvalReport:
        runs: list[TaskRunObservation] = []
        for tid in selected:
            runs.append(
                _run_single_t1_task(
                    tid,
                    root,
                    group_id=group_id,
                    include_crash_recovery=include_crash_recovery,
                )
            )
        summary = aggregate_group_metrics(group_id, runs)
        return EvalReport(
            schema_version=EVAL_REPORT_SCHEMA_VERSION,
            mode="t1_offline",
            live_models_used=False,
            generated_at=utc_now_iso(),
            task_ids=selected,
            group_summaries={group_id: summary},
            runs=tuple(runs),
            methodology_notes=(
                "Mode: t1_offline (0 live LLM calls). Exercises real Nice core stack: 4D routing, 4B budget/telemetry, 4E signed policy, L2 self-heal, L3 rework, local dual-SHA CAS auto-merge, and independent hidden verifiers.",
                "T1 executes fixture tests locally and simulates strict L2 isolation receipts in the disposable benchmark databases. These are not observed OS/network isolation results or production delivery evidence.",
                "T1 offline metrics verify state-machine correctness, telemetry provenance separation, and reporting math; they do not substitute for authorized T3 live model comparisons.",
                "T1 provider calls and token estimates are synthetic fixtures, not observed provider usage or monetary costs. Per-success subtotals divide each provider's known category totals (including failed runs) by all successful deliveries in that group; missing usage remains Unknown.",
                "E2E is wall time from routing through final verification (including historical candidate checks); active time is the sum of synthetic executor body times, not elapsed application time. Variance is the sample variance across these fixed tasks, not a confidence interval.",
                "Metric 7 samples unique L2-passing candidate SHAs per run, including unmerged versions. Crash recovery verifies a stale pre-send lease was refunded after owner generation advances.",
            ),
        )

    if work_dir is not None:
        work_dir.mkdir(parents=True, exist_ok=True)
        return _exec_in_dir(work_dir)
    with tempfile.TemporaryDirectory(prefix="nice_eval_t1_") as td:
        return _exec_in_dir(Path(td))


# ---------------------------------------------------------------------------
# Report Serialization (JSON + Markdown)
# ---------------------------------------------------------------------------


def eval_report_to_dict(report: EvalReport) -> dict[str, Any]:
    """Convert `EvalReport` into a JSON-serializable dictionary."""
    return asdict(report)


def _fmt_opt(value: float | int | None, suffix: str = "") -> str:
    if value is None:
        return "N/A"
    return f"{value}{suffix}"


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100:.1f}%"


def render_eval_report_markdown(report: EvalReport) -> str:
    """Render an objective Markdown evaluation report covering all 8 metrics."""
    lines: list[str] = [
        f"# Nice Studio Benchmark Evaluation Report (`{report.mode}`)",
        "",
        f"- **Schema Version**: `{report.schema_version}`",
        f"- **Generated At (UTC)**: `{report.generated_at}`",
        f"- **Live Models Used**: `{report.live_models_used}`",
        f"- **Tasks ({len(report.task_ids)})**: {', '.join(f'`{t}`' for t in report.task_ids)}",
        "",
        "## Methodology Notes",
        "",
    ]
    for note in report.methodology_notes:
        lines.append(f"- {note}")
    lines.append("")

    summaries = [("Group", group, summary) for group, summary in report.group_summaries.items()]
    if report.mode in ("t3_live", "t3_simulated"):
        lines.append("## Matched comparison")
        if report.paired_task_ids:
            lines.append("Common executed task IDs: " + ", ".join(report.paired_task_ids))
            summaries.extend(("Matched group", group, summary)
                             for group, summary in report.paired_group_summaries.items())
        else:
            lines.append("No complete matched tasks; do not rank groups.")
        if report.skipped_slots:
            lines.append("Skipped slots (not failures, times, or human interventions):")
            lines.extend(f"- {group} / {task}: {reason}" for group, task, reason in report.skipped_slots)
        lines.append("")
    for label, group_id, summary in summaries:
        lines.extend(
            [
                f"## {label}: `{group_id}` (n = {summary.sample_size_n}, planned={summary.planned_n}, skipped={summary.skipped_n})",
                "",
                "### 8 Objective Metrics Summary",
                "",
                "| # | Metric | Value | Sample Size / Variance |",
                "| --- | --- | --- | --- |",
                (
                    f"| 1 | Task Success Rate | {_fmt_pct(summary.task_success_rate)} "
                    f"({summary.task_success_count}/{summary.sample_size_n}) "
                    f"| n={summary.sample_size_n}, var={_fmt_opt(summary.task_success_variance)} |"
                ),
                (
                    f"| 2 | Unattended Completion Rate | {_fmt_pct(summary.unattended_completion_rate)} "
                    f"({summary.unattended_completion_count}/{summary.sample_size_n}) "
                    f"| n={summary.sample_size_n}, var={_fmt_opt(summary.unattended_completion_variance)} |"
                ),
                (
                    f"| 4 | Human Interventions | total={summary.human_interventions_total}, "
                    f"mean={_fmt_opt(summary.human_interventions_stats.mean)} "
                    f"| var={_fmt_opt(summary.human_interventions_stats.variance)}, "
                    f"reasons={json.dumps(summary.human_intervention_reasons, ensure_ascii=False)} |"
                ),
                (
                    f"| 5 | Duration (E2E / Active ms) | E2E mean={_fmt_opt(summary.e2e_duration_ms.mean, 'ms')} "
                    f"/ Active mean={_fmt_opt(summary.active_duration_ms.mean, 'ms')} "
                    f"| E2E stdev={_fmt_opt(summary.e2e_duration_ms.stdev, 'ms')}, "
                    f"Active stdev={_fmt_opt(summary.active_duration_ms.stdev, 'ms')} |"
                ),
                (
                    f"| 6 | Calls & Rework by Category | calls={json.dumps(summary.calls_by_category)} "
                    f"| rework={json.dumps(summary.rework_counts_by_category)}, "
                    f"calls_mean={_fmt_opt(summary.total_calls_stats.mean)} |"
                ),
                (
                    f"| 7 | Hidden-Test Defect Rate | {_fmt_pct(summary.hidden_test_defect_rate)} "
                    f"({summary.hidden_defect_count}/{summary.public_gate_pass_count} public-gate passes) "
                    f"| L2-passing candidates={summary.public_gate_pass_count}, var={_fmt_opt(summary.hidden_test_defect_variance)} |"
                ),
                (
                    f"| 8 | Autonomous Recovery Rate | {_fmt_pct(summary.autonomous_recovery_rate)} "
                    f"({summary.autonomous_recovery_count}/{summary.recoverable_fault_count} fault runs) "
                    f"| faults={summary.recoverable_fault_count}, var={_fmt_opt(summary.autonomous_recovery_variance)} |"
                ),
                "",
                "### Metric 3: Per-Provider Resource Cost per Successful Delivery",
                "",
                "| Provider | Provenance | Total Calls | Observed Calls / Tokens (Per Success) | Estimated Calls / Tokens (Per Success) | Unknown Calls |",
                "| --- | --- | ---: | --- | --- | ---: |",
            ]
        )
        if summary.provider_cost_per_success:
            for prov, ps in summary.provider_cost_per_success.items():
                lines.append(
                    f"| `{prov}` | **{ps.provenance_status}** | {ps.total_calls} "
                    f"| {ps.observed_call_count} calls / {ps.observed_tokens_total} tok ({_fmt_opt(ps.observed_tokens_per_success)}/succ) "
                    f"| {ps.estimated_call_count} calls / {ps.estimated_tokens_total} tok ({_fmt_opt(ps.estimated_tokens_per_success)}/succ) "
                    f"| {ps.unknown_call_count} |"
                )
        else:
            lines.append("| (none) | Unknown | 0 | 0 | 0 | 0 |")
        lines.append("")

    lines.extend(
        [
            "## Per-Task Run Details",
            "",
            "| Group | Task | Route | Base SHA (10) | Status | L2 Gate | Hidden | Merged | Human | Fault -> Auto-Recovered | E2E ms |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | ---: | --- | ---: |",
        ]
    )
    for r in report.runs:
        fault_str = (
            ("yes -> yes" if r.recovered_autonomously else "yes -> no")
            if r.fault_occurred
            else "no"
        )
        lines.append(
            f"| `{r.group_id}` | `{r.task_id}` | `{r.route_template}` | `{r.base_commit_sha[:10]}` "
            f"| `{r.mission_status}` | {'PASS' if r.gate_passed else 'FAIL'} "
            f"| {'PASS' if r.hidden_passed else 'FAIL'} | {'YES' if r.merged_locally else 'NO'} "
            f"| {r.human_interventions} | {fault_str} | {r.e2e_duration_ms:.1f} |"
        )
    lines.append("")
    return "\n".join(lines)


def export_eval_report(
    report: EvalReport,
    *,
    json_path: Path | None = None,
    markdown_path: Path | None = None,
) -> dict[str, str]:
    """Write JSON and/or Markdown report artifacts to disk."""
    written: dict[str, str] = {}
    if json_path is not None:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(eval_report_to_dict(report), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        written["json"] = str(json_path)
    if markdown_path is not None:
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.write_text(render_eval_report_markdown(report), encoding="utf-8")
        written["markdown"] = str(markdown_path)
    return written


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Nice Studio Phase 4A.2 Benchmark Evaluation Runner (pure stdlib)."
    )
    p.add_argument(
        "--mode",
        choices=("t1_offline", "t3_live"),
        default="t1_offline",
        help="Evaluation mode: default `t1_offline` (0 live models) or strictly gated `t3_live`.",
    )
    p.add_argument(
        "--tasks",
        default="",
        help="Comma-separated benchmark task IDs (defaults to all 7 tasks).",
    )
    p.add_argument(
        "--groups",
        default=",".join(COMPARISON_GROUPS),
        help="Comma-separated comparison groups for t3_live mode.",
    )
    p.add_argument("--json-out", default="", help="Optional output path for JSON report.")
    p.add_argument("--md-out", default="", help="Optional output path for Markdown report.")
    p.add_argument(
        "--i-authorize-live-models",
        action="store_true",
        help="Explicit human authorization flag required for t3_live mode.",
    )
    p.add_argument(
        "--confirm-token",
        default="",
        help="Explicit human confirmation token (>= 8 chars) required for t3_live mode.",
    )
    p.add_argument(
        "--max-calls-per-mission",
        type=int,
        default=None,
        help="Hard per-mission model call cap for t3_live mode.",
    )
    p.add_argument(
        "--max-total-calls",
        type=int,
        default=None,
        help="Hard global model call cap for t3_live mode.",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    task_ids = tuple(t.strip() for t in str(args.tasks).split(",") if t.strip()) or tuple(
        TASK_FACTORIES.keys()
    )

    if args.mode == "t3_live":
        groups = tuple(g.strip() for g in str(args.groups).split(",") if g.strip())
        cfg = LiveAuthorizationConfig(
            human_authorized=bool(args.i_authorize_live_models),
            confirm_token=str(args.confirm_token or ""),
            max_calls_per_mission=args.max_calls_per_mission,
            max_total_calls=args.max_total_calls,
            groups=groups,
            task_ids=task_ids,
        )
        try:
            validate_live_eval_gate(cfg)
        except LiveEvalGateError as exc:
            sys.stderr.write(f"T3_LIVE_GATE_BLOCKED: {exc}\n")
            return 2
        sys.stderr.write(
            "T3_LIVE_RUNNER_NOT_CONFIGURED: Authorization passed, but no trusted live adapter is configured; no model was called.\n"
        )
        return 3

    report = run_t1_offline_matrix(task_ids=task_ids)
    json_path = Path(args.json_out) if args.json_out else None
    md_path = Path(args.md_out) if args.md_out else None
    export_eval_report(report, json_path=json_path, markdown_path=md_path)
    if not md_path:
        sys.stdout.write(render_eval_report_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

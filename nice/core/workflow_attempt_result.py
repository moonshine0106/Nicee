"""Interpret finished DAG attempts without changing scheduler or persistence state."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import json
from typing import Any

from nice.adapters.base import MissionError
from nice.core.acceptance import normalize_requirements
from nice.core.models import WORKFLOW_REVIEW_VERDICTS
from nice.core.scrubbing import scrub_secret_text
from nice.core.workflow_graph import WorkflowNodeSpec
from nice.core.workflow_policy import (
    _classify_mission_risk_and_protected,
    extract_single_json_object,
    parse_plan_review_verdict,
)


@dataclass(frozen=True)
class WorkflowNodeExecutionResult:
    """Normalized execution output returned by a DAG node executor."""

    output_text: str
    output_json: dict[str, Any] = field(default_factory=dict)
    review_verdict: str | None = None
    native_session_id: str | None = None
    session_resumed: bool = False
    clean_side_effect_free: bool = True


def _normalize_review_verdict(raw_verdict: Any) -> str | None:
    if raw_verdict is None:
        return None
    norm = str(raw_verdict).strip().lower()
    mapping = {
        "approved": "approved",
        "approve": "approved",
        "review_pass": "approved",
        "pass": "approved",
        "changes_requested": "changes_requested",
        "needs_revision": "changes_requested",
        "review_fail": "changes_requested",
        "fail": "changes_requested",
        "needs_human": "needs_human",
        "blocked": "needs_human",
        "review_block": "needs_human",
    }
    return mapping.get(norm)


def parse_review_node_output(raw_text: str) -> tuple[str, dict[str, Any]]:
    """Extract structured review verdict and findings from model output (never failing the node on changes_requested)."""
    findings: list[dict[str, Any]] = []
    verdict: str | None = None
    summary = ""
    try:
        parsed = extract_single_json_object(raw_text)
        verdict = _normalize_review_verdict(
            parsed.get("review_verdict") or parsed.get("verdict")
        )
        raw_findings = parsed.get("findings") or parsed.get("blocking_issues") or []
        if isinstance(raw_findings, list):
            for item in raw_findings:
                if isinstance(item, dict):
                    findings.append(item)
                elif isinstance(item, str) and item.strip():
                    findings.append({"severity": "p1", "title": item.strip(), "detail": item.strip()})
        summary = str(parsed.get("summary") or "")
    except Exception:
        parsed = {}

    if verdict is None:
        lower = (raw_text or "").lower()
        if "needs_human" in lower or "review_block" in lower:
            verdict = "needs_human"
        elif (
            "changes_requested" in lower
            or "needs_revision" in lower
            or "review_fail" in lower
        ):
            verdict = "changes_requested"
        else:
            verdict = "needs_human"

    if verdict not in WORKFLOW_REVIEW_VERDICTS:
        verdict = "changes_requested"

    output_obj = {
        "verdict": verdict,
        "summary": summary or _summarize_output_text(raw_text),
        "findings": findings,
    }
    if isinstance(parsed, dict):
        for k, v in parsed.items():
            if k not in output_obj:
                output_obj[k] = v
    return verdict, output_obj


def _summarize_output_text(text: str, *, max_len: int = 240) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1] + "…"


def _plan_sources(input_sources: list[dict[str, Any]]) -> list[str]:
    return [
        text for src in input_sources
        if src.get("kind") == "plan" and (text := str(src.get("output_text") or "").strip())
    ]


def _hash_plan_sources(plans: list[str]) -> str:
    if not plans:
        return ""
    payload = plans[0] if len(plans) == 1 else json.dumps(plans, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def classify_node_attempt_output(
    raw_res: WorkflowNodeExecutionResult | dict[str, Any] | str,
    *,
    spec: WorkflowNodeSpec,
    sources: list[dict[str, Any]],
    node_by_id: dict[str, WorkflowNodeSpec],
    mission_goal: str,
    has_plan_gate: bool,
) -> tuple[WorkflowNodeExecutionResult, bool]:
    """Normalize executor output; return whether an approved high-risk plan needs a checkpoint."""
    if isinstance(raw_res, WorkflowNodeExecutionResult):
        res = raw_res
    elif isinstance(raw_res, dict):
        res = WorkflowNodeExecutionResult(
            output_text=str(raw_res.get("output_text") or json.dumps(raw_res, ensure_ascii=False)),
            output_json=dict(raw_res.get("output_json") or raw_res),
            review_verdict=_normalize_review_verdict(raw_res.get("review_verdict")),
            native_session_id=raw_res.get("native_session_id"),
        )
    else:
        res = WorkflowNodeExecutionResult(
            output_text=str(raw_res),
            output_json={"summary": _summarize_output_text(str(raw_res))},
        )

    res = replace(res, output_text=scrub_secret_text(res.output_text))
    if spec.kind == "plan":
        try:
            plan = extract_single_json_object(res.output_text)
        except MissionError:
            plan = res.output_json
        criteria = normalize_requirements(plan.get("acceptance_criteria"))
        if criteria:
            res = replace(res, output_json={**res.output_json, "acceptance_criteria": criteria})
    high_risk_plan_checkpoint = False
    if spec.kind == "review" and spec.review_target == "plan" and (
        has_plan_gate or spec.rework_target_node_id
    ):
        plans = _plan_sources(sources)
        try:
            if not plans:
                raise MissionError("PLAN_REVIEW_INPUT_MISSING", "缺少可绑定到审阅结论的方案。")
            checked = parse_plan_review_verdict(
                res.output_text, expected_canonical_plan_sha256=_hash_plan_sources(plans),
            )
            verdict = {"APPROVED": "approved", "NEEDS_REVISION": "changes_requested", "BLOCKED": "needs_human"}[
                checked["verdict"]
            ]
            planners = {node_by_id[s["source_node_id"]].model.provider for s in sources if s.get("kind") == "plan"}
            high = any(_classify_mission_risk_and_protected(mission_goal, plan)[0] for plan in plans)
            if high and spec.model.provider in planners:
                raise MissionError("INDEPENDENT_REVIEWER_UNAVAILABLE", "高风险方案需要不同提供者独立审阅。")
            high_risk_plan_checkpoint = high and verdict == "approved" and has_plan_gate
        except MissionError as exc:
            checked = {"reason": exc.code, "summary": str(exc)}
            verdict = "needs_human"
        res = replace(res, review_verdict=verdict, output_json=checked)
    elif spec.kind == "review" and res.review_verdict is None:
        parsed_verdict, parsed_json = parse_review_node_output(res.output_text)
        res = WorkflowNodeExecutionResult(
            output_text=res.output_text,
            output_json={**parsed_json, **res.output_json},
            review_verdict=parsed_verdict,
            native_session_id=res.native_session_id,
        )
    return res, high_risk_plan_checkpoint

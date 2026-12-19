"""Bind a checklist to one writing attempt and enforce it before issuing a review receipt."""
from __future__ import annotations

from dataclasses import dataclass, field
import json

from nice.adapters.base import MissionError
from nice.core.acceptance import normalize_requirements, normalize_results
from nice.core.iteration_requirements import snapshot_new_requirements, snapshot_requirements
from nice.core.rework import is_review_suggestion, valid_blockers
from nice.core.scrubbing import scrub_secret_text


@dataclass(frozen=True)
class CandidateChecklist:
    goals: list[str]
    criteria: list[str]
    required: bool
    historical: list[dict] = field(default_factory=list)

    @property
    def current_items(self) -> list[str]:
        return normalize_requirements(self.criteria + self.goals[1:], 40) if self.criteria else self.goals

    @property
    def items(self) -> list[str]:
        keep = [item["requirement"] for item in self.historical if item["policy"] == "keep"]
        return list(dict.fromkeys(keep + self.current_items))

    @property
    def optional(self) -> list[str]:
        return [item["requirement"] for item in self.historical
                if item["policy"] == "flexible" and item["requirement"] not in self.items]

    @property
    def mandatory(self) -> list[str]:
        return self.items if self.required else [item["requirement"] for item in self.historical if item["policy"] == "keep"]


def candidate_checklist(snapshot, goal, candidate, writer, requests) -> CandidateChecklist:
    """Read the writer's frozen inputs, never the latest plan of an unrelated branch."""
    sources = json.loads(writer.input_sources_json or "[]") if writer else []
    planned = normalize_requirements([item for source in sources if isinstance(source, dict)
                                      for item in normalize_requirements(source.get("planned_requirements"))])
    additions = [r["request"] for r in requests
                 if r["node_id"] == candidate.node_id and r["attempt_no"] <= candidate.attempt_no]
    original = snapshot.get("wish_text") or goal
    historical = snapshot_requirements(snapshot)
    retired = {item["requirement"] for item in historical if item["policy"] == "retired"}
    frozen_changes = snapshot_new_requirements(snapshot)
    planned = [item for item in planned if item not in retired]
    if frozen_changes is None:
        current = normalize_requirements([original, *additions], 21 if planned else 20)
        if planned:
            original, current = next(iter(current), original), current[1:]
    else:
        current = normalize_requirements([*frozen_changes, *additions])
    # With plan criteria the first position is reserved for the original wish.
    # The checklist and evidence projection use only the requirements after it.
    goals = ([original] if planned else []) + [item for item in current if item not in retired]
    return CandidateChecklist(goals, planned, bool(snapshot.get("require_acceptance")), historical)


def load_checklist(store, wf_run, candidate) -> CandidateChecklist:
    writer = store.get_workflow_node_run(candidate.mission_id, candidate.node_id, attempt_no=candidate.attempt_no)
    return candidate_checklist(
        json.loads(wf_run.snapshot_json), store.get_mission(candidate.mission_id).goal,
        candidate, writer, store.workflow_requirements(candidate.mission_id),
    )


def mock_results(items: list[str]) -> list[dict]:
    return [{"requirement": item, "status": "passed", "evidence": "模拟任务生成了预期的测试文件",
             "verification": "离线模拟审阅，仅用于测试界面和任务流程"} for item in items]


def _repair_issue(issue: dict) -> dict:
    limits = {"id": 120, "title": 240, "issue": 240, "requirement": 480, "impact": 360,
              "evidence": 600, "verification": 400}
    scope = {key: scrub_secret_text(issue[key], max_len=limit) for key, limit in limits.items()
             if isinstance(issue.get(key), str)}
    if isinstance(issue.get("files"), list):
        scope["files"] = [scrub_secret_text(path, max_len=260) for path in issue["files"][:8] if isinstance(path, str)]
    return scope


def enforce_checklist(parsed: dict, checklist: CandidateChecklist) -> dict:
    """Scope findings to this revision and identify gaps suitable for a read-only review."""
    retired = {item["requirement"] for item in checklist.historical if item["policy"] == "retired"}
    ignored = retired | set(checklist.optional)
    results = [row for row in normalize_results(parsed.get("acceptance_results")) if row["requirement"] not in retired]
    if "acceptance_results" in parsed:
        parsed = {**parsed, "acceptance_results": results}

    def requirement(issue):
        raw = issue.get("requirement") if isinstance(issue, dict) else issue
        return next(iter(normalize_requirements([raw])), "")

    def has_evidence(issue):
        if not valid_blockers([issue]):
            return False
        rows = normalize_results([{**issue, "status": "passed"}])
        return bool(rows and rows[0]["status"] == "passed")

    passed = {row["requirement"] for row in results if row["status"] == "passed"}
    findings = parsed.get("blocking_issues") or []
    excluded = [issue for issue in findings if requirement(issue) in ignored or is_review_suggestion(issue)]
    active = [issue for issue in findings if issue not in excluded]
    confirmed = [issue for issue in active if has_evidence(issue)]
    unknowns = [item for item in parsed.get("unverified") or [] if requirement(item) not in ignored]
    evidenced = {requirement(issue) for issue in confirmed}
    unknowns += [row["requirement"] for row in results
                 if row["status"] != "passed" and row["requirement"] not in ignored | evidenced]
    unknowns += [item for item in checklist.mandatory if item not in passed and item not in evidenced]
    gaps = list(dict.fromkeys(requirement(item) for item in unknowns if requirement(item)))
    if unknowns and not gaps:
        gaps = ["核实审阅报告中尚未明确的验证项"]
    if checklist.required and not checklist.items and not checklist.historical:
        gaps.append("未取得有效的验收要求")

    if excluded:
        parsed = {**parsed, "blocking_issues": active, "suggestions": [
            *parsed.get("suggestions", []), *(str(issue.get("title") or requirement(issue))
                                              if isinstance(issue, dict) else issue for issue in excluded),
        ]}
    if "unverified" in parsed or gaps:
        parsed = {**parsed, "unverified": gaps}
    if parsed.get("approved") and not gaps:
        return parsed
    if parsed.get("verdict") == "REVIEW_FAIL" and confirmed:
        unresolved = [requirement(issue) or "核对缺少复现依据的审阅意见" for issue in active if issue not in confirmed]
        return {**parsed, "blocking_issues": confirmed, "repair_scope": [_repair_issue(issue) for issue in confirmed],
                "unverified": list(dict.fromkeys(gaps + unresolved))}
    if active and not confirmed and all(isinstance(issue, dict) and requirement(issue) for issue in active):
        gaps = list(dict.fromkeys([*gaps, *(requirement(issue) for issue in active)]))
        parsed = {**parsed, "blocking_issues": [], "unverified": gaps}
        active = []
    has_retry_scope = not active and bool(gaps or findings)
    if (has_retry_scope or parsed.get("approved")) and not parsed.get("reason"):
        return {**parsed, "verdict": "REVIEW_BLOCK", "approved": False, "reason": "REVIEW_UNVERIFIED",
                "evidence_retry_items": gaps or ["重新核对只包含建议或可调整历史项的审阅结论"]}
    if parsed.get("verdict") == "REVIEW_FAIL":
        parsed = {**parsed, "verdict": "REVIEW_BLOCK", "reason": "REVIEW_REASON_CONFLICT"}
    return parsed


def review_record(raw: str, parsed: dict) -> str:
    """Keep the legacy response when possible. Preserve JSON and the effective verdict within the receipt limit."""
    raw = scrub_secret_text(raw)
    if not parsed.get("reason") and "unverified" not in parsed and not parsed.get("repair_scope") and len(raw) <= 32_000:
        return raw
    payload = dict(parsed)
    for limit in (None, 240, 96):
        if limit:
            for field in ("suggestions", "resolved_ids", "acceptance_criteria"):
                payload.pop(field, None)
            payload["acceptance_results"] = [
                {**row, "evidence": scrub_secret_text(row["evidence"], max_len=limit),
                 "verification": scrub_secret_text(row["verification"], max_len=limit)}
                for row in parsed.get("acceptance_results", [])
            ]
        text = scrub_secret_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        if len(text) <= 32_000:
            return text
    # Never sign an approval whose evidence cannot be read back from SQLite.
    raise MissionError("REVIEW_UNVERIFIED", "审阅证据超出记录上限，请精简后重新审阅。")

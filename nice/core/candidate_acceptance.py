"""Bind a checklist to one writing attempt and enforce it before issuing a review receipt."""
from __future__ import annotations

from dataclasses import dataclass
import json

from nice.adapters.base import MissionError
from nice.core.acceptance import normalize_requirements, normalize_results
from nice.core.scrubbing import scrub_secret_text


@dataclass(frozen=True)
class CandidateChecklist:
    goals: list[str]
    criteria: list[str]
    required: bool

    @property
    def items(self) -> list[str]:
        return normalize_requirements(self.criteria + self.goals[1:], 40) if self.criteria else self.goals


def candidate_checklist(snapshot, goal, candidate, writer, requests) -> CandidateChecklist:
    """Read the writer's frozen inputs, never the latest plan of an unrelated branch."""
    sources = json.loads(writer.input_sources_json or "[]") if writer else []
    planned = normalize_requirements([item for source in sources if isinstance(source, dict)
                                      for item in normalize_requirements(source.get("planned_requirements"))])
    additions = [r["request"] for r in requests
                 if r["node_id"] == candidate.node_id and r["attempt_no"] <= candidate.attempt_no]
    original = snapshot.get("wish_text") or goal
    goals = normalize_requirements([original, *additions], 21 if planned else 20)
    return CandidateChecklist(goals, planned, bool(snapshot.get("require_acceptance")))


def load_checklist(store, wf_run, candidate) -> CandidateChecklist:
    writer = store.get_workflow_node_run(candidate.mission_id, candidate.node_id, attempt_no=candidate.attempt_no)
    return candidate_checklist(
        json.loads(wf_run.snapshot_json), store.get_mission(candidate.mission_id).goal,
        candidate, writer, store.workflow_requirements(candidate.mission_id),
    )


def mock_results(items: list[str]) -> list[dict]:
    return [{"requirement": item, "status": "passed", "evidence": "模拟任务生成了预期的测试文件",
             "verification": "离线模拟审阅，仅用于测试界面和任务流程"} for item in items]


def enforce_checklist(parsed: dict, checklist: CandidateChecklist) -> dict:
    """A missing or contradictory result asks for evidence. It must not trigger speculative code repairs."""
    results = normalize_results(parsed.get("acceptance_results"))
    if results:
        parsed = {**parsed, "acceptance_results": results}
    if not parsed.get("approved"):
        gaps = [row["requirement"] for row in results if row["status"] == "unverified"]
        if parsed.get("verdict") == "REVIEW_BLOCK" and gaps and not parsed.get("unverified"):
            return {**parsed, "reason": "REVIEW_UNVERIFIED", "unverified": gaps}
        return parsed
    passed = {row["requirement"] for row in results if row["status"] == "passed"}
    missing = [item for item in checklist.items if checklist.required and item not in passed]
    conflicts = [row["requirement"] for row in results if row["status"] != "passed"]
    if missing or conflicts or (checklist.required and not checklist.items):
        return {**parsed, "verdict": "REVIEW_BLOCK", "approved": False, "reason": "REVIEW_UNVERIFIED",
                "unverified": list(dict.fromkeys(missing + conflicts)) or ["未取得有效的验收要求"]}
    return parsed


def review_record(raw: str, parsed: dict) -> str:
    """Keep the legacy response when possible. Preserve JSON and the effective verdict within the receipt limit."""
    raw = scrub_secret_text(raw)
    if not parsed.get("reason") and len(raw) <= 32_000:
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

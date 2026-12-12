"""Parity and query-shape regressions for the desktop's read-only projections."""

from dataclasses import asdict, replace
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from nice.core.models import (
    ApprovalRecord, ApprovalStatus, ApprovalType, MissionEventRecord, MissionRecord, WorkflowCandidateRecord,
    WorkflowCandidateGateRecord, WorkflowCandidateReviewRecord, WorkflowMergeAuthorizationRecord,
    WorkflowRunRecord,
)
from nice.core.store import NiceStore
from nice.desktop_workflow_worker import (
    WorkerProtocolError, WorkflowWorkerServer, _build_electron_summary, _serialize_workflow_candidates_dto,
    compute_candidate_binding_snapshot_sha256,
)


def mission(mid, **changes):
    return replace(MissionRecord(mid, mid, "目标", "/repo", "/repo/.git", "main", "base", "running"), **changes)


class DesktopReadProjectionTests(unittest.TestCase):
    def test_mission_read_stays_consistent_during_another_workers_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nice.db"
            reader = NiceStore(path)
            writer = NiceStore(path)
            try:
                reader.create_workflow_run(mission("a"), WorkflowRunRecord("a", "{}", "snapshot"), [])
                worker = WorkflowWorkerServer(in_stream=BytesIO(), out_stream=BytesIO(), enable_live_discovery=False)
                worker._store = reader
                get = reader.get_mission
                def race(mid):
                    before = get(mid)
                    writer.cancel_workflow_run_if_active(mid, pause_reason="STOP", expected_generation=1)
                    return before
                with patch.object(worker, "_require_bound", return_value=(reader, None)), patch.object(
                    reader, "get_mission", side_effect=race,
                ):
                    detail = worker._handle_request(1, "get_mission_detail", {"mission_id": "a"})
                self.assertEqual(detail["summary"]["status"], "running")
                self.assertEqual(detail["workflow_run"]["status"], "running")
                self.assertEqual(reader.get_mission("a").status, "cancelled")
            finally:
                reader.close()
                writer.close()

    def test_large_approval_history_never_hides_the_current_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = NiceStore(Path(tmp) / "nice.db")
            try:
                store.create_workflow_run(mission("a"), WorkflowRunRecord("a", "{}", "snapshot"), [])
                for i in range(128):
                    store.create_approval(ApprovalRecord(
                        str(i), "task", None, ApprovalType.COMMAND_EXEC, "low", "old",
                        {"command": "x" * 8192}, mission_id="a", mission_generation=1, status=ApprovalStatus.APPROVED,
                    ))
                store.create_approval(ApprovalRecord(
                    "current", "task", None, ApprovalType.COMMAND_EXEC, "low", "pending",
                    {"command": "test"}, mission_id="a", mission_generation=1,
                ))
                worker = WorkflowWorkerServer(in_stream=BytesIO(), out_stream=BytesIO(), enable_live_discovery=False)
                worker._store = store
                worker._push_mission_snapshot("a")
                state = json.loads(worker._control_outbox.get_nowait())
                self.assertEqual(state.get("event"), "mission_state_changed", state.get("error"))
                self.assertEqual(state["payload"]["detail"]["pending_approval"]["approval_id"], "current")
                self.assertEqual(json.loads(worker._control_outbox.get_nowait())["event"], "approval_requested")
                with patch.object(worker, "_require_bound", return_value=(store, None)):
                    for method in ("get_mission_detail", "get_mission"):
                        detail = worker._handle_request(1, method, {"mission_id": "a"})
                        self.assertLess(len(json.dumps(detail, ensure_ascii=False).encode()), 1 << 20)
                        self.assertEqual(detail["pending_approval"]["command_preview"], "test")
                self.assertEqual(len(store.list_mission_approvals("a")), 129)
            finally:
                store.close()

    def test_model_speech_pages_use_only_scrubbed_text_and_fence_workspace_and_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            store = NiceStore(root / "test.db")
            try:
                store.create_mission(mission("a", repo_root=str(root), owner_generation=2))
                store.create_mission(mission("b", repo_root=str(root / "elsewhere")))
                def put(mid, kind, text):
                    store.append_mission_event(MissionEventRecord(None, mid, "n", None, 1, kind,
                        payload={"text": text, "internal": "NEVER_RENDER", "attempt_no": 2, "native_model": "real"}))
                for kind in ("tool_output", "reasoning", "error", "workflow_finished"):
                    put("a", kind, "NEVER_RENDER")
                put("b", "stream_delta", "NOT_THIS_MISSION")
                for idx in range(35):
                    put("a", "stream_delta", f"line {idx}, token=not-for-display")
                worker = WorkflowWorkerServer(in_stream=BytesIO(), out_stream=BytesIO(), enable_live_discovery=False)
                worker._bound_repo_root = root
                worker._bound_workspace_handle = "w_1"
                req = {"mission_id": "a", "workspace_handle": "w_1", "owner_generation": 2}
                with patch.object(worker, "_require_bound", return_value=(store, None)):
                    rpc = lambda **kw: worker._handle_request(1, "get_model_speech", req | kw)
                    first = rpc()
                    self.assertTrue(first["has_more"])
                    self.assertEqual(len(first["chunks"]), 32)
                    rest = rpc(cursor=first["cursor"])
                    self.assertFalse(rest["has_more"])
                    all_chunks = first["chunks"] + rest["chunks"]
                    self.assertEqual([c["text"] for c in all_chunks], [f"line {i}, token=[REDACTED]" for i in range(35)])
                    self.assertTrue(all(set(c) == {"seq","ts","text","node_id","attempt_no","native_model"} for c in all_chunks))
                    self.assertEqual(rpc(cursor=rest["cursor"]), {"chunks": [], "cursor": rest["cursor"], "has_more": False})
                    for invalid in ({"mission_id": "b"}, {"workspace_handle": "old"}, {"owner_generation": 1}, {"cursor": "-1"}):
                        with self.subTest(invalid=invalid), self.assertRaises(WorkerProtocolError):
                            rpc(**invalid)
                self.assertEqual(len(store.list_mission_events("a")), 39)  # audit records remain intact
            finally:
                store.close()

    def test_list_rpc_actionable_approval_projection_in_one_select(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = NiceStore(Path(tmp) / "nice.db")
            try:
                # These all use DAG missions in the newest page. Only a live, current,
                # unexpired request is actionable; a pre-generation receipt grants nothing.
                now = "2026-12-10T00:00:00.000+00:00"
                future, past = "2030-01-01T00:00:00+00:00", "2020-01-01T00:00:00+00:00"
                pending, approved = ApprovalStatus.PENDING, ApprovalStatus.APPROVED
                # mission status, approval generation/status/deadline, expected display
                cases = {
                    200: ("running", 2, pending, future, "awaiting_approval"),
                    198: ("running", 1, pending, future, "running"),
                    196: ("running", 2, pending, past, "running"),
                    194: ("completed", 2, pending, future, "completed"),
                    192: ("failed", 2, pending, future, "failed"),
                    190: ("cancelled", 2, pending, future, "cancelled"),
                    188: ("running", None, pending, future, "running"),
                    186: ("running", 2, approved, future, "running"),
                    184: ("running", 2, pending, None, "awaiting_approval"),
                }
                for i in range(201):
                    mid = f"m{i:03}"
                    # Shared updated_at also exercises the secondary sort key.
                    mstatus, gen, astatus, deadline, _ = cases.get(i, (
                        "completed" if i % 6 == 0 else "running", 2,
                        approved if i % 5 == 0 else pending, None, None,
                    ))
                    m = mission(mid, created_at=f"t{i:03}", updated_at=f"t{i//3:03}",
                                status=mstatus, owner_generation=2)
                    if i % 2 == 0:
                        store.create_workflow_run(m, WorkflowRunRecord(mid, "{}", "snapshot"), [])
                    else:
                        store.create_mission(m)
                    store.create_approval(ApprovalRecord(
                        mid, "task", None, ApprovalType.OTHER, "low", "", {}, mission_id=mid,
                        status=astatus, mission_generation=gen, deadline_at=deadline,
                    ))
                store.create_mission(mission("internal", status="planner_scope", updated_at="zzz"))

                worker = WorkflowWorkerServer(in_stream=BytesIO(), out_stream=BytesIO(), enable_live_discovery=False)
                worker._bound_workspace_handle = "workspace"
                with (patch.object(worker, "_require_bound", return_value=(store, None)),
                      patch("nice.core.store.utc_now_iso", return_value=now)):
                    for params, limit in [({"limit": -1}, 1), ({}, 50), ({"limit": 1000}, 200)]:
                        with self.subTest(limit=limit):
                            statements = []
                            store._conn.set_trace_callback(statements.append)
                            try:
                                expected = []
                                for m in store.list_missions(limit):
                                    approvals = store.list_mission_approvals(m.mission_id)
                                    actionable = m.status not in {"completed", "failed", "cancelled"} and any(
                                        a.status == ApprovalStatus.PENDING and a.mission_generation == m.owner_generation
                                        and (a.deadline_at is None or a.deadline_at >= now) for a in approvals
                                    )
                                    dag = store.get_workflow_run(m.mission_id) is not None
                                    expected.append(asdict(m) | _build_electron_summary(
                                        m, has_pending_approval=actionable and dag, workflow_is_dag=dag,
                                        workspace_handle="workspace",
                                    ))
                                self.assertEqual(len(statements), 1 + 2 * limit)
                                statements.clear()
                                got = worker._handle_request(1, "list_missions", params)
                                self.assertEqual(len(statements), 1)
                                self.assertTrue(statements[0].lstrip().upper().startswith("SELECT"))
                            finally:
                                store._conn.set_trace_callback(None)
                            self.assertEqual(got, {"missions": expected})
                            if limit >= 50:
                                statuses = {row["mission_id"]: row["status"] for row in got["missions"]}
                                for i, (*_, display) in cases.items():
                                    self.assertEqual(statuses[f"m{i:03}"], display)
            finally:
                store.close()

    def test_candidate_receipts_keep_order_and_cross_candidate_inflight_blocks(self):
        store = Mock(spec=NiceStore)
        m = mission("m")
        wf = WorkflowRunRecord("m", "{}", "snapshot", gate_commands_json='[{}]', gate_commands_sha256="cmd")
        a = WorkflowCandidateRecord("A", "m", "node", "branch", "/wt", "base", "base", "head", "diff",
                                    has_code_changes=True)
        b = replace(a, candidate_id="B")
        c = replace(a, candidate_id="C")
        store.list_workflow_candidates.return_value = [b, c, a]
        g = WorkflowCandidateGateRecord("g1", "m", "A", "gate", 0, '["test"]', "argv", "cmd",
                                        "head", True, 0, "test", True, "deny", True, True)
        gs = [g, replace(g, gate_evidence_id="gb", candidate_id="B"), replace(g, gate_evidence_id="g2")]
        store.list_mission_workflow_candidate_gates.return_value = gs
        binding = compute_candidate_binding_snapshot_sha256(
            mission_id="m", candidate_id="A", candidate_head_sha="head", target_base_commit_sha="base",
            workflow_snapshot_sha256="snapshot", plan_output_sha256="", gate_commands_sha256="cmd",
            gate_receipt_ids_sha256="ids",
        )
        r = WorkflowCandidateReviewRecord("r1", "m", "A", "r1", "task", binding, "base", "head",
                                          "main", "base", "diff", "cmd", "ids", "codex", "model", "{}", "approved")
        rs = [r, replace(r, evidence_id="rb", candidate_id="B"),
              replace(r, evidence_id="r2", receipt_id="newest")]
        store.list_mission_workflow_candidate_reviews.return_value = rs
        store.get_review_receipt.return_value = Mock(diff_truncated=False)
        auth = WorkflowMergeAuthorizationRecord("id", "m", "B", 1, "rb", "binding", "base", "ref", "head",
                                                "main", "base", "diff", "ids", status="executing_git")
        store.list_workflow_merge_authorizations.return_value = [auth]
        with patch("nice.desktop_workflow_worker.verify_candidate_l2_evidence", return_value=([], "ids")) as check:
            b_dto, c_dto, a_dto = _serialize_workflow_candidates_dto(store, m, wf)
            self.assertEqual([call.args[2].candidate_id for call in check.call_args_list], ["B", "C", "A"])
            self.assertEqual(a_dto["gates"], [asdict(x) | {"argv": ["test"]} for x in (gs[0], gs[2])])
            self.assertEqual(a_dto["reviews"], [asdict(x) | {"same_provider_review": False, "diff_truncated": False}
                                                for x in (rs[0], rs[2])])
            self.assertEqual(b_dto["merge_authorizations"], [asdict(auth)])
            self.assertEqual(c_dto["gates"], [])
            self.assertEqual(c_dto["reviews"], [])
            self.assertTrue(b_dto["has_inflight_merge"])
            self.assertFalse(a_dto["has_inflight_merge"])
            self.assertFalse(a_dto["ready_to_merge"])

            store.list_workflow_merge_authorizations.return_value = []
            b_dto, _, a_dto = _serialize_workflow_candidates_dto(store, m, wf)
            self.assertFalse(b_dto["ready_to_merge"])  # review carries A's binding
            self.assertEqual(a_dto["pending_merge_confirmation"]["receipt_id"], "newest")

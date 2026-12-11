"""Seed only the Electron smoke harness's fresh, disposable database."""
import json
from pathlib import Path
import sys

from nice.core.models import MissionEventRecord, MissionRecord, WorkflowNodeRunRecord, WorkflowRunRecord
from nice.core.store import NiceStore
from nice.core.workflow_graph import build_default_four_stage_workflow


def seed(db: Path, repo: Path) -> None:
    if db.exists():
        raise FileExistsError(db)
    store = NiceStore(db)
    try:
        mid = "speech_history_fixture"
        ts = "2026-12-10T23:59:01.123+00:00"
        m = MissionRecord(mid, mid, "历史发言测试", str(repo), str(repo / ".git"), "main", "base", "failed")
        graph = build_default_four_stage_workflow()
        node = graph.nodes[0]
        nr = WorkflowNodeRunRecord("nr1", mid, node.node_id, node.kind, node.title, status="failed",
                                   native_model="fixture-model", started_at=ts, ended_at=ts)
        store.create_workflow_run(m, WorkflowRunRecord(mid, json.dumps({"workflow": graph.to_dict()}), "snapshot",
                                                       status="failed"), [nr])
        for kind, text in [("tool_output", "hidden tool result"), ("stream_delta", "真实发言："),
                           ("stream_delta", '{"summary":"已检查。","reasoning":"hidden reasoning"}')]:
            store.append_mission_event(MissionEventRecord(None, mid, node.node_id, None, 1, kind,
                                                           payload={"text": text, "node_id": node.node_id}, ts=ts))
    finally:
        store.close()


if __name__ == "__main__":
    seed(Path(sys.argv[1]), Path(sys.argv[2]))

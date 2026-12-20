import assert from "node:assert/strict";
import test from "node:test";
import { pageEnd, readNodeOutput } from "../src/state/nodeOutput";
import { wishFileBytes } from "../src/components/studio/wishFiles";
import { routeReason } from "../src/components/studio/routeLaneGuide";
import { changeProvider, pickModel } from "../src/shared/modelCenter";
import { runNodeStatusLabel, runNodeVerdictLabel, runStatusDotClass } from "../src/shared/runStatus";
import { isValidModelId } from "../src/shared/types";
import { removeFromGraph, stageModelsToWorkflowGraph, validateWorkflowGraph } from "../src/shared/workflowGraph";

test("route reasons and workflow IDs", () => {
  for (const name of ["standard", "micro", "deep", "competition", "lean", "readonly"]) {
    const reason = routeReason("template_" + name);
    assert.match(reason, /[一-龥]/);
    assert.notEqual(reason, routeReason("unknown"));
  }
  for (const id of ["_v1", "a".repeat(128)]) assert.ok(isValidModelId(id));
  for (const id of ["-x", "a+b", "a@b", "a".repeat(129)]) assert.ok(!isValidModelId(id));
});

test("save indirect sources and rework targets until the last path is removed", () => {
  const model = { provider: "deepseek_harness" as const, native_model: "openkodo/deepseek-v4.1-flash-1214", reasoning_level: "high" };
  const graph = stageModelsToWorkflowGraph({ plan: model, plan_review: model, implement: model, code_review: model });
  graph.nodes[2].candidate_source_policy = "explicit";
  graph.nodes[2].selected_source_node_ids = ["node_plan"];
  graph.nodes[3].rework_target_node_id = "node_plan";
  assert.ok(validateWorkflowGraph(JSON.parse(JSON.stringify(graph))).validForSave);
  graph.edges.push({ edge_id: "shortcut", source_node_id: "node_plan", target_node_id: "node_implement" });
  const kept = removeFromGraph(graph, "edge", "edge_2");
  assert.deepEqual(kept.nodes[2].selected_source_node_ids, ["node_plan"]);
  assert.equal(kept.nodes[3].rework_target_node_id, "node_plan");
  const lost = removeFromGraph(kept, "edge", "shortcut");
  assert.equal(lost.nodes[2].candidate_source_policy, "auto");
  assert.equal(lost.nodes[3].rework_target_node_id, undefined);
  graph.nodes[2].selected_source_node_ids = ["node_code_review"];
  assert.ok(validateWorkflowGraph(graph).issues.some(issue => issue.code === "INVALID_CANDIDATE_SOURCE"));
  graph.edges.push({ edge_id: "cycle", source_node_id: "node_code_review", target_node_id: "node_plan" });
  assert.equal(validateWorkflowGraph(graph).validForSave, false);
});

test("attachment byte count excludes padding on each file", () => {
  const sizes = [120001, 120001, 120001, 119997];
  const bytes = () => sizes.reduce((sum, n) => sum + wishFileBytes(Buffer.alloc(n).toString("base64")), 0);
  assert.equal(bytes(), 480000);
  sizes[3]++;
  assert.equal(bytes(), 480001);
});

test("page offsets count Unicode code points and reject broken progress", async () => {
  const text = "星🌙e\u0301";
  const page = { total_chars: 5, next_offset: 4, has_more: true };
  assert.equal(pageEnd(0, text, page), 4);
  const last = { total_chars: 0, next_offset: null, has_more: false };
  assert.equal(pageEnd(0, "", last), 0);
  for (const bad of [NaN, -1, 0.5, Infinity, Number.MAX_SAFE_INTEGER + 1]) {
    assert.equal(pageEnd(bad, "", last), null);
    assert.equal(pageEnd(0, "", { ...last, total_chars: bad }), null);
  }
  assert.equal(pageEnd(-1, "a", last), null);
  assert.equal(pageEnd(0, null as unknown as string, last), null);
  assert.equal(pageEnd(0, text, { ...page, next_offset: 5 }), null);
  assert.equal(pageEnd(4, "", page), null);
  assert.equal(pageEnd(4, "星", { ...page, has_more: false }), null);
  const run = { mission_id: "m", node_id: "n", attempt_no: 2 };
  const read = (attempt: number) => readNodeOutput(async ({ offset = 0 }) => ({
    ok: true, chunk: { ...run, ...page, status: "completed", review_verdict: null, offset, limit: 120000,
      ...(offset ? { output_text: "好", next_offset: null, has_more: false, attempt_no: attempt } : { output_text: text }) },
  }), "m", run);
  assert.equal(await read(2), text + "好");
  await assert.rejects(read(1), /分页位置/);
});

test("edge diagnostics preserve context without marking valid endpoint nodes", () => {
  const model = { provider: "codex" as const, native_model: "sample", reasoning_level: "high" };
  const graph = stageModelsToWorkflowGraph({ plan: model, plan_review: model, implement: model, code_review: model });
  const edge = graph.edges[0];
  graph.edges.push({ ...edge, edge_id: "duplicate" }, { ...edge, edge_id: "missing", target_node_id: "unknown" });
  const broken = validateWorkflowGraph(graph);
  assert.deepEqual(broken.errorNodeIds, []);
  assert.deepEqual(broken.errorEdgeIds, [edge.edge_id, "duplicate", "missing"]);
  assert.deepEqual(broken.issues.map(issue => issue.node_ids), [[edge.source_node_id, edge.target_node_id], [edge.source_node_id]]);
  graph.edges.push({ edge_id: "back", source_node_id: edge.target_node_id, target_node_id: edge.source_node_id });
  const cycle = validateWorkflowGraph(graph);
  assert.deepEqual(cycle.errorNodeIds, [edge.source_node_id, edge.target_node_id]);
  assert.deepEqual(cycle.errorEdgeIds, [...broken.errorEdgeIds, "back"]);
  assert.equal(cycle.runnable, false);
});

test("node editor and model center retain their own selection defaults", () => {
  const provider = "codex" as const;
  const offline = { provider, native_model: "offline", supported_reasoning_levels: ["low", "high"], available: false };
  const current = { provider, native_model: "old", reasoning_level: "high" };
  const ready = { ...offline, available: true, native_model: "ready" };
  assert.deepEqual(changeProvider([offline], provider), { provider, native_model: "offline", reasoning_level: "low", is_custom: false });
  assert.deepEqual(changeProvider([offline], provider, current), { ...current, native_model: "", is_custom: true });
  assert.equal(changeProvider([offline, ready], provider).native_model, "ready");
  assert.equal(changeProvider([ready], provider, current).reasoning_level, "high");
  assert.equal(pickModel({ ...ready, supported_reasoning_levels: [] }, current).reasoning_level, "medium");
  assert.deepEqual(changeProvider([], provider), { provider, native_model: "", reasoning_level: "medium", is_custom: true });
});

test("run labels distinguish approval, conflict and unknown values", () => {
  assert.equal(runNodeStatusLabel("awaiting_approval"), "待授权");
  assert.equal(runStatusDotClass("awaiting_approval"), "status-dot is-warn");
  assert.equal(runStatusDotClass("paused_conflict"), "status-dot is-err");
  assert.equal(runNodeStatusLabel("constructor"), "待命");
  assert.equal(runNodeVerdictLabel("needs_human"), "需人工介入");
  assert.equal(runNodeVerdictLabel("future"), "future");
});

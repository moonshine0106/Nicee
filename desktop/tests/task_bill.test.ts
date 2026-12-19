import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { buildTaskBill, costRow } from "../src/shared/taskBill";
import type { MissionDetailDto, MissionProviderTelemetryDto, WorkflowNodeRunDto, WorkflowRunDetailDto } from "../src/shared/types";

test("cumulative billing keeps unknown, zero, estimated and measured usage distinct", () => {
  const empty = {calls: 0, measured: 0, estimated: 0, timed: 0, duration_s: 0, measured_tokens: null, estimated_tokens: null};
  assert.equal(costRow(empty).calls, "未记录");
  const row = costRow({...empty, calls: 4, measured: 1, estimated: 2, measured_tokens: 0, estimated_tokens: 1100,
    timed: 3, duration_s: 7});
  assert.deepEqual(row, {calls: "4", measured: "0", estimated: "1,100", coverage: "1 次用量未知",
    time: "7 秒（部分：3/4 条有计时）"});
});

const run: WorkflowRunDetailDto = {
  mission_id: "m", format_version: 2, snapshot: { format_version: 2, nodes: [], edges: [] },
  snapshot_sha256: "", max_concurrency: 1, status: "completed", target_branch: "main", base_commit_sha: "",
  nodes: [], created_at: "", updated_at: "",
};
const mission: MissionDetailDto = {
  summary: { goal: "test", mission_id: "m", mission_handle: "m1", workspace_handle: "w1", status: "completed",
    current_stage: "plan", owner_generation: 1, pause_reason: null, target_branch: "main", created_at: "", updated_at: "" },
  workflow_run: run, pending_approval: null, events: [],
};
const row: MissionProviderTelemetryDto = { provider: "codex", call_count: 3, observed_call_count: 1,
  unknown_call_count: 1, timed_call_count: 2, rate_limited_count: 0, total_duration_s: 3.5, observed_total_tokens: null };
const telemetry = { mission_id: "m", by_provider: [row], observation: "partial", total_calls: 3, observed_calls: 1,
  estimated_calls: 1, unknown_calls: 1, rate_limited_calls: 0, total_duration_s: 3.5, observed_input_tokens: null,
  observed_cached_input_tokens: null, observed_output_tokens: null, observed_reasoning_tokens: null, observed_total_tokens: null,
  gate_timing: { record_count: 3, timed_count: 2, duration_s: 8 } };

test("bill keeps partial turn, gate, unknown quota and missing provider distinct from zero", () => {
  const bill = buildTaskBill({ ...mission, telemetry_summary: telemetry }, run);
  assert.equal(bill.modelTime, "3.5 秒（部分：2/3 条有计时）");
  assert.equal(bill.gateTime, "8 秒（部分：2/3 条有计时）");
  assert.equal(bill.providers[0].usage, "用量实测 1、估算 1、未知 1");
  assert.deepEqual(bill.providers.map(p => p.id), ["codex"]);
  assert.equal(bill.failedGates, undefined);
  const quota = { provider: "codex", limit_id: "codex", plan_type: "", primary_used_percent: 0,
    primary_window_mins: 300, primary_resets_at: null, secondary_used_percent: 92, secondary_window_mins: 10080,
    secondary_resets_at: null, ordinary_usage_allowed: true, rate_limit_reached_type: "", cooldown_until_epoch_s: null,
    observation: "observed", observed_at: "2026-01-02T03:04:05Z" };
  const saved = buildTaskBill({ ...mission, telemetry_summary: telemetry, provider_quotas: [quota, { ...quota, provider: "antigravity",
    observation: "unknown" }] }, run);
  assert.deepEqual(saved.providers[0].quotas, ["codex：5 小时已用 0%、7 天已用 92%（2026-01-02T03:04:05Z）"]);
  assert.deepEqual(saved.providers.map(p => p.id), ["codex"]);
  assert.equal(buildTaskBill({ ...mission, telemetry_summary: { ...telemetry, mission_id: "other" } }, run).modelTime, "未知");
  assert.equal(buildTaskBill({ ...mission, telemetry_summary: { ...telemetry,
    by_provider: [{ ...row, timed_call_count: undefined }] } }, run).modelTime, "3.5 秒（覆盖范围未知）");
});

test("provider bill reflects only telemetry and recorded model runs, not catalog-only providers", () => {
  const dsh = { ...row, provider: "deepseek_harness", call_count: 2 };
  const opNode = { provider: "opencode", attempt_no: 1 } as WorkflowNodeRunDto;
  const bill = buildTaskBill({ ...mission, telemetry_summary: { ...telemetry, by_provider: [dsh] } }, { ...run, nodes: [opNode] });
  assert.deepEqual(bill.providers.map(p => p.label), ["DeepSeek Harness", "OpenCode"]);
  assert.equal(bill.providers[1].attempts, "未知（无尝试记录）");
});

test("explicit rework evidence is separate from plain retries, an unexecuted fix and an earlier candidate", () => {
  const node: WorkflowNodeRunDto = { id: "n2", mission_id: "m", node_id: "n", kind: "execute", title: "fix", attempt_no: 2,
    status: "completed", review_verdict: null, provider: "codex", native_model: "model", reasoning_level: "high",
    input_sources: [{ kind: "gate_failure", source_node_id: "n", title: "gate failed", summary: "空输入测例失败" }],
    output_text: "", output_json: { summary: "修复空输入" }, error_code: null, error_message: null,
    started_at: "2026-01-01T00:00:00Z", ended_at: "2026-01-01T00:00:10Z", candidate_id: "c", candidate_head_sha: "h" };
  const runWithRework = { ...run, nodes: [node, { ...node, id: "queued", status: "cancelled", attempt_no: 3, started_at: null,
      ended_at: null, input_sources: [{ kind: "review_feedback", source_node_id: "r", title: "反馈" }] },
    { ...node, id: "ordinary", attempt_no: 4, input_sources: [] }],
    candidates: [{ candidate_id: "c", mission_id: "m", node_id: "n", attempt_no: 1, candidate_head_sha: "h",
      files_changed: ["not-the-fix.py"], gates: [{ passed: false }], reviews: [{ verdict: "changes_requested" }] }] } as WorkflowRunDetailDto;
  const bill = buildTaskBill(mission, runWithRework);
  assert.equal(bill.rework.length, 2);
  assert.equal(bill.reworkTime, "10 秒（部分：1/2 条有计时）");
  assert.equal(bill.rework[0].summary, "修复空输入");
  assert.deepEqual(bill.rework[0].files, []);
  assert.equal(bill.failedGates, 1);
  assert.equal(bill.requestedReviews, 1);
  const exact = { ...runWithRework, candidates: runWithRework.candidates!.map(c => ({ ...c, attempt_no: 2 })) };
  assert.deepEqual(buildTaskBill(mission, exact).rework[0].files, ["not-the-fix.py"]);
});

test("desktop shows the live ledger for new tasks and terminal bills for legacy tasks", async () => {
  // Node-side React render: no browser, provider, Electron permission or external quota call.
  const { createServer } = require("vite");
  const vite = await createServer({ root: path.resolve(__dirname, "../.."), server: {
    middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true }, logLevel: "silent" });
  try {
    const { WorkflowRunView } = await vite.ssrLoadModule("/src/components/studio/WorkflowRunView.tsx");
    const running = { ...run, status: "running", rework: {
      limits: { review: 2, test: 2, total: 3, candidate: 2 }, review: 1, test: 1, manual: 1,
      total: 2, bootstrap: 1, timeout: 1, entries: [],
    }};
    const live = renderToStaticMarkup(createElement(WorkflowRunView, {
      baseId: "live-bill", activeMission: mission, workflowRun: running, liveEvents: [], isBusy: false,
    }));
    assert.match(live, /自动返工 2\/3 次/);
    assert.match(live, /手动追加 1 次 · 补测 1 次 · 超时重试 1 次/);
    for (const status of ["running", "paused_for_human", "completed", "failed", "cancelled"]) {
      const detail = { ...mission, summary: { ...mission.summary, status }, workflow_run: { ...run, status },
        telemetry_summary: telemetry };
      const html = renderToStaticMarkup(createElement(WorkflowRunView, {
        baseId: "bill-test", activeMission: detail, workflowRun: detail.workflow_run, liveEvents: [], isBusy: false,
        onRecoverMission: async () => { throw new Error("report must be read-only"); },
      }));
      if (["running", "paused_for_human"].includes(status)) assert.doesNotMatch(html, /任务账单/);
      else {
        assert.match(html, /任务账单/);
        assert.match(html, /3 条尝试记录/);
        assert.match(html, /L2 门禁命令 8 秒/);
        assert.match(html, /本任务实际扣减未知/);
      }
    }
  } finally {
    await vite.close();
  }
});

import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import type { ApprovalPromptDto, MissionDetailDto, MissionSummaryDto, WorkflowCandidateDto, WorkflowNodeRunDto } from "../src/shared/types";
import { collectMissionAttention, resolveAttentionTarget } from "../src/state/missionAttention";
import { createInitialMissionState, type MissionStudioState } from "../src/state/missionState";

function summary(handle: string, status: string, reason: string | null = null): MissionSummaryDto {
  return { mission_handle: handle, mission_id: "id-" + handle, workspace_handle: "w_1", goal: "goal-" + handle,
    status, pause_reason: reason, owner_generation: 2, current_stage: "implement", target_branch: "main",
    created_at: "", updated_at: "", workflow_is_dag: true };
}
function detail(s: MissionSummaryDto): MissionDetailDto {
  return { summary: s, pending_approval: null, events: [],
    workflow_run: { mission_id: s.mission_id, snapshot: createInitialMissionState().activeWorkflow, format_version: 2,
      snapshot_sha256: "", max_concurrency: 2, status: s.status, target_branch: "main",
      base_commit_sha: "", nodes: [], candidates: [], created_at: "", updated_at: "" } };
}
function state(missions: MissionSummaryDto[], d: MissionDetailDto | null): MissionStudioState {
  return { ...createInitialMissionState(), missions, activeMissionDetail: d, selectedMissionHandle: d?.summary.mission_handle ?? null,
    workspace: { workspace_handle: "w_1", repo_label: "repo", repo_common_dir_sha256: "", target_branch: "main",
      head_sha: "abc", models_catalog: [], git_isolation_ok: true, working_tree_clean: false, warnings: [] } };
}
function node(id: string, status: string, attempt = 1): WorkflowNodeRunDto {
  return { id, node_id: id, mission_id: "id-m_1", title: id, attempt_no: attempt, status, review_verdict: null, kind: "review",
    provider: "codex", native_model: "", reasoning_level: "", input_sources: [], output_text: "", output_json: {},
    error_code: null, error_message: null, started_at: null, ended_at: null };
}
function candidate(id: string, extra: Partial<WorkflowCandidateDto> = {}): WorkflowCandidateDto {
  return { candidate_id: id, mission_id: "id-m_1", node_id: "write", attempt_no: 1, version_no: 1,
    status: "active", merge_authorizations: [], ready_to_merge: false, pending_merge_confirmation: null, ...extra } as WorkflowCandidateDto;
}
function approval(s: MissionSummaryDto): ApprovalPromptDto {
  return { approval_id: "A", approval_handle: "a_1", mission_id: s.mission_id, mission_handle: s.mission_handle,
    owner_generation: s.owner_generation, operation_summary: "需要许可的工具" } as ApprovalPromptDto;
}

test("the run view never offers generic completion for an unapproved candidate review", async () => {
  const { createElement } = require("react");
  const { renderToStaticMarkup } = require("react-dom/server");
  const server = await require("vite").createServer({ root: path.resolve(__dirname, "../.."), configFile: false,
    logLevel: "silent", server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  try {
    const { WorkflowRunView } = await server.ssrLoadModule("/src/components/studio/WorkflowRunView.tsx");
    const mission = detail(summary("m_1", "paused_for_human"));
    const run = mission.workflow_run!;
    const spec = run.snapshot.nodes.find(n => n.review_target === "candidate_diff")!;
    run.snapshot = { format_version: 2, nodes: [spec], edges: [] };
    const render = (code: string | null, verdict: string | null): string => {
      run.nodes = [{...node(spec.node_id, "awaiting_human"), error_code: code, review_verdict: verdict, candidate_id: "c"}];
      return renderToStaticMarkup(createElement(WorkflowRunView, { baseId: "checkpoint", activeMission: mission,
        workflowRun: run, liveEvents: [], isBusy: false, onRecoverMission: async () => {} }));
    };
    for (const code of ["FORMAL_REVIEW_REQUIRED", "INDEPENDENT_REVIEWER_UNAVAILABLE", "PROTECTED_PATH_APPROVAL_REQUIRED",
      "TARGET_BRANCH_MOVED_REQUIRES_REBASE", "REVIEW_REWORK_EXHAUSTED", "REVIEW_NEEDS_HUMAN", "UNKNOWN_REASON", null]) {
      for (const verdict of ["needs_human", "changes_requested", null]) {
        const html = render(code, verdict);
        assert.doesNotMatch(html, />确认完成<|>确认并继续下游<|>重新核验并启动审阅</);
        assert.match(html, /在「候选与合并」中检查门禁/);
        assert.match(html, />结束并保留版本</);
      }
    }
    for (const code of ["GATES_NOT_CONFIGURED", "L2_GATE_EVIDENCE_INVALID"]) {
      const html = render(code, "needs_human");
      assert.match(html, />重新核验并启动审阅</);
      assert.doesNotMatch(html, />确认完成</);
    }
    const timedOut = render("REVIEW_TIMEOUT", null);
    assert.match(timedOut, />继续审阅</);
    assert.doesNotMatch(timedOut, />确认完成<|>继续运行<|>打回重做</);
    assert.match(render("CHECKPOINT_AWAITING_HUMAN", "approved"), />确认完成</);
  } finally { await server.close(); }
});

test("inbox limits itself to loaded workspace DAGs and the selected matching generation", () => {
  const paused = summary("m_1", "paused_for_human", "REVIEW_NEEDS_HUMAN");
  const waiting = summary("m_2", "awaiting_approval");
  const missions = [paused, waiting, summary("m_3", "running"), {...paused, workspace_handle: "w_other"},
    {...summary("old", "paused_for_human"), workflow_is_dag: false}, summary("done", "completed", "REVIEW_NEEDS_HUMAN")];
  const d = detail(paused);
  d.workflow_run!.nodes = [{...node("review", "awaiting_human"), review_verdict: "changes_requested", error_message: "两轮修订仍未通过"}];
  const s = state(missions, d);
  const items = collectMissionAttention(s);
  assert.deepEqual(items.map(i => [i.scope, i.target]), [["detail", {kind: "node",id:"review"}], ["summary", {kind:"mission"}]]);
  assert.match(items[0].label, /审阅待裁定/);
  assert.equal(items[0].why, "两轮修订仍未通过");
  assert.deepEqual(collectMissionAttention({...s, workspace: null}), []);
  for (const stale of [
    {...s, selectedMissionHandle: waiting.mission_handle},
    {...s, activeMissionDetail: {...d, summary: {...paused, owner_generation: 1}}},
    {...s, activeMissionDetail: {...d, summary: {...paused, workspace_handle: "w_2"}}},
  ]) {
    assert.equal(collectMissionAttention(stale).some(i => i.scope === "detail"), false);
    assert.equal(resolveAttentionTarget(items[0], stale, collectMissionAttention(stale)), null);
  }
});

test("superseded attempts and historical merge records are not current blocks; dirty checkout alone proves nothing", () => {
  const m = summary("m_1", "running"); const d = detail(m);
  d.workflow_run!.nodes = [node("old", "completed", 2), node("old", "awaiting_human"), node("next", "pending")];
  d.workflow_run!.candidates = [candidate("retired", {status:"superseded", ready_to_merge:true}),
    candidate("idle"), candidate("landed", {merge_authorizations: [
      {status:"merged",worktree_sync_status:"synced"} as WorkflowCandidateDto["merge_authorizations"][number]]})];
  const s = state([m], d);
  assert.deepEqual(collectMissionAttention(s), []);
  d.workflow_run!.candidates.push(candidate("active", { merge_authorizations: [
    {status:"ref_landed",worktree_sync_status:"needs_human_sync"} as WorkflowCandidateDto["merge_authorizations"][number]]}));
  const [row] = collectMissionAttention(s);
  assert.match(row.why, /已落到目标分支/);
  assert.match(row.next, /不会替你覆盖/);
  assert.deepEqual(row.target, {kind:"candidate",id:"active",reconcile:true});
  assert.deepEqual(resolveAttentionTarget(row, s, collectMissionAttention(s)), row.target);
});

test("selecting a summary resolves to the currently loaded approval only, never an unrelated approval or stale item", () => {
  const m = summary("m_1", "awaiting_approval"); const d = detail(m);
  const unknown = state([m], null);
  const [initial] = collectMissionAttention(unknown);
  assert.equal(initial.target.kind, "mission");
  d.pending_approval = approval(m);
  const current = state([m], d); const [opened] = collectMissionAttention(current);
  assert.equal(opened.target.kind, "approval");
  assert.deepEqual(resolveAttentionTarget(initial, current, [opened]), {kind:"approval"});
  d.pending_approval = {...d.pending_approval, approval_handle: "a_2"};
  assert.equal(resolveAttentionTarget(opened, current, collectMissionAttention(current)), null);
  const next = {...m, owner_generation:3};
  assert.equal(resolveAttentionTarget(initial, state([next], detail(next)), []), null);
  d.pending_approval.owner_generation = 1;
  assert.notEqual(collectMissionAttention(current)[0].target.kind, "approval");
});

test("runner and candidate facts map to the existing exact inspection target, including completed-but-unmerged candidates", () => {
  const m = summary("m_1", "paused_for_human"); const d = detail(m);
  d.workflow_run!.candidates = [candidate("protected")];
  d.workflow_run!.nodes = [node("conf", "paused_conflict"), {...node("quota", "awaiting_human"), error_code:"PROVIDER_QUOTA_EXHAUSTED"},
    {...node("auth", "awaiting_approval"), candidate_id:"protected"}];
  const s = state([m], d);
  assert.deepEqual(collectMissionAttention(s).map(i => [i.label.split(" · ")[0], i.target]), [
    ["候选冲突",{kind:"node",id:"conf"}],["配额或预算暂停",{kind:"node",id:"quota"}],["受保护路径待授权",{kind:"candidate",id:"protected"}],
  ]);
  m.status = "completed";
  d.workflow_run!.candidates = [candidate("merge", { ready_to_merge:true,
    pending_merge_confirmation: { owner_generation:m.owner_generation, mission_id:m.mission_id, candidate_id:"merge" } as WorkflowCandidateDto["pending_merge_confirmation"] })];
  assert.deepEqual(collectMissionAttention(s).map(i => i.target), [{kind:"candidate",id:"merge"}]);
});

test("actual MissionStudio renderer exposes existing inbox navigation only (SSR, no browser or bridge)", async () => {
  const { createServer } = require("vite");
  const { createElement } = require("react");
  const { renderToStaticMarkup } = require("react-dom/server");
  const server = await createServer({ root:path.resolve(__dirname,"../.."), configFile:false, logLevel:"silent",
    server:{ middlewareMode:true, hmr:false, watch:null }, optimizeDeps:{ noDiscovery:true } });
  try {
    const { MissionStudio } = await server.ssrLoadModule("/src/components/MissionStudio.tsx");
    const m = summary("m_1","paused_for_human", "MERGE_LANDED_NEEDS_SYNC");
    const studio = state([m,summary("m_2","awaiting_approval")],detail(m));
    const render = () => renderToStaticMarkup(createElement(MissionStudio, { studio })) as string;
    const inbox = (html: string) => html.match(/<section[^>]*aria-label="待你处理"[\s\S]*?<\/section>/)?.[0] ?? "";
    const content = inbox(render());
    assert.match(content, /工作区待同步/); assert.match(content, /工具待授权/);
    assert.match(content, /需要你决定/); assert.match(content, /决定之后/);
    assert.doesNotMatch(content, /<button[^>]*>[^<]*(?:执行合并|允许|确认授权)/);
    studio.busyAction = "load_mission";
    assert.equal((inbox(render()).match(/<button[^>]+disabled/g) ?? []).length, 2);
  } finally { await server.close(); }
});

test("missing L2 evidence routes to the candidate, not to a completion confirmation", () => {
  for (const reason of ["GATES_NOT_CONFIGURED", "L2_GATE_EVIDENCE_INVALID"]) {
    const m = summary("m_1", "paused_for_human", reason), d = detail(m);
    d.workflow_run!.nodes = [{...node("verify", "awaiting_human"), candidate_id: "c", error_code: reason}];
    d.workflow_run!.candidates = [candidate("c")];
    const [item] = collectMissionAttention(state([m], d));
    assert.equal(item.category, "gates");
    assert.deepEqual(item.target, {kind: "candidate", id: "c"});
    assert.match(item.next, /不代表任务已经完成/);
  }
});

test("auto gate env-unsupported and no-tests pauses surface honest non-deliverable guidance", () => {
  for (const [reason, expectedCat] of [
    ["AUTO_GATE_ENV_UNSUPPORTED", "gate-environment"],
    ["AUTO_GATE_NO_TESTS_FOUND", "gates"],
  ] as const) {
    const m = summary("m_1", "paused_for_human", reason), d = detail(m);
    d.workflow_run!.nodes = [{...node("node_implement", "awaiting_human"), candidate_id: "c", error_code: reason}];
    d.workflow_run!.candidates = [candidate("c")];
    const [item] = collectMissionAttention(state([m], d));
    assert.equal(item.category, expectedCat);
    assert.match(item.next, /验证通过前不会合并/);
  }
});

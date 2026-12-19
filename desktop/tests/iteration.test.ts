import assert from "node:assert/strict";
import { test } from "node:test";
import { relatedMissions, validIteration, versionName } from "../src/shared/iteration";
import type { MissionSummaryDto, WorkflowRunDetailDto } from "../src/shared/types";

const ref = { candidate_id: "cB", candidate_head_sha: "d".repeat(40) };
const run = { status: "completed", mission_id: "m1",
  candidates: [{...ref, mission_id: "m1", status: "ready_to_merge"}] } as WorkflowRunDetailDto;
const preview = { source: ref, policies: { "acceptance-314": "keep" } };
const submit = { ...preview, token: "a".repeat(64), route: "fix" };

test("desktop accepts only recorded candidate identities, retention choices and routes", () => {
  assert.ok(validIteration(run, preview, false));
  assert.ok(validIteration(run, submit, true));
  for (const input of [{...submit,source: {...ref,candidate_id:"cA"}},
    {...submit, source:{...ref,candidate_head_sha:"b".repeat(40)}},
    {...submit,token:undefined}, {...submit,policies:{"id":"omit"}}, {...submit,repo_path:"other"},
    {...submit,workflow:{}}, {...submit,route:"unsafe"}]) assert.equal(validIteration(run,input,true),false);
  assert.equal(validIteration({...run, mission_id:"other"},submit,true),false);
  assert.equal(validIteration({...run, status:"running"},preview,false),false);
  assert.ok(validIteration({...run,status:"paused_for_human"},submit,true));
  assert.equal(validIteration({...run,status:"paused_for_human"},{...submit,source:null},true),false);
  assert.ok(validIteration(run,{...submit,source:null},true));
  assert.equal(versionName({node_id:"variant_b",version_no:2}),"方案 B · 版本 2");
});

function item(id: string, parent?: string, workspace = "here") {
  return { mission_id: id, parent_mission_id: parent, workspace_handle: workspace,
    created_at: id, target_branch: "main" } as MissionSummaryDto;
}
test("lineage includes siblings, excludes unrelated tasks and terminates on malformed history", () => {
  const recent = [item("3","1"), item("4","2"), item("1"), item("x","1","other"), item("y"),
    {...item("z","1"),target_branch:"dev"}];
  const tree=relatedMissions(item("2","1"),recent);
  assert.deepEqual(tree.map(row=>[row.mission.mission_id,row.depth]), [["1",0],["2",1],["4",2],["3",1]]);
  assert.equal(relatedMissions(item("5","6"),[item("6","5")]).length,2);
  assert.equal(relatedMissions(item("5","unknown"),recent).length,1);
});

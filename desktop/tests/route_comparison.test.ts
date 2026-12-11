import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { resolveTrustedPythonExecutable } from "../electron/workflowClient";
import type { WorkflowRoutePreviewDto } from "../src/shared/types";
import { compareRouteLanes, routeReason } from "../src/components/studio/routeLaneGuide";

test("read-only lane guide agrees with real worker previews, including gates, pauses and estimates", () => {
  const root = path.resolve(__dirname, "../../..");
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "nice-route-guide-"));
  try {
    const repo = path.join(temp, "repo");
    fs.mkdirSync(repo);
    execFileSync("git", ["init", "-q", "-b", "main"], { cwd: repo });
    execFileSync("git", ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
      "commit", "--allow-empty", "-qm", "initial"], { cwd: repo });
    const cases = [
      { goal: "fix typo in utils.py", pause: false, expected: "lean" },
      { goal: "fix typo in utils.py", pause: true, expected: "standard" },
      { goal: "change authentication logic", pause: true, expected: "deep" },
      { goal: "read only", pause: false, expected: "readonly" },
    ];
    const requests = [{ id: 1, method: "bind_workspace", params: { repo_path: repo } },
      ...cases.map(({ goal, pause, expected }, i) => ({ id: 2 + i, method: "preview_workflow_route",
        params: { repo_path: repo, goal, gate_commands: [["check"]], pause_after_plan_approved: pause,
          allow_write: expected !== "readonly" } })),
      { id: 6, method: "control_shutdown", params: {} }];
    const raw = execFileSync(resolveTrustedPythonExecutable(undefined, root),
      ["-m", "nice.desktop_workflow_worker", "--mock-mode", "--unsafe-test-db", path.join(temp, "worker.db")],
      { cwd: root, input: requests.map((r) => JSON.stringify(r)).join("\n") + "\n", encoding: "utf8", timeout: 20000 });
    const frames = raw.trim().split(/\r?\n/).map((line) => JSON.parse(line));
    for (const [i, { pause, expected }] of cases.entries()) {
      const frame = frames.find((f) => f.id === 2 + i);
      assert.equal(frame?.ok, true, JSON.stringify(frame));
      const route = frame.result.route as WorkflowRoutePreviewDto;
      const before = JSON.stringify(route);
      const lanes = compareRouteLanes(route, pause);
      assert.equal(JSON.stringify(route), before);
      assert.equal(route.template_id, expected);
      assert.equal(route.planner_calls_used, 0);
      assert.deepEqual(lanes.map((lane) => lane.id), expected === "deep" ? ["lean", "standard", "deep"] : ["lean", "standard"]);
      if (expected === "readonly") {
        assert.ok(lanes.every((lane) => !lane.selected && lane.note.includes("当前任务只读")));
        continue;
      }
      const matched = lanes.find((lane) => lane.selected)!;
      assert.equal(matched.id, expected);
      assert.equal(matched.calls, route.workflow.nodes.length);
      assert.equal(matched.calls, route.estimated_calls);
      assert.deepEqual(lanes.map((l) => l.calls), expected === "deep" ? [2, 3, 4] : [2, 3]);
      assert.ok(route.workflow.nodes.some((n) => n.execution_mode === "modify_code" && n.gate_policy === "run"));
      assert.ok(route.workflow.nodes.some((n) => n.review_target === "candidate_diff"));
      const stop = route.workflow.nodes.filter((n) => n.pause_after_complete).map((n) => n.node_id);
      if (expected === "lean") {
        assert.deepEqual(stop, []);
        assert.match(matched.pause, /无方案暂停点/);
      } else if (expected === "standard") {
        assert.deepEqual(stop, ["node_plan"]);
        assert.match(matched.pause, /规划完成后/);
        assert.match(lanes[0].note, /不适用.*暂停/);
      } else {
        assert.deepEqual(stop, ["node_plan_review"]);
        assert.match(matched.pause, /审阅通过后/);
        assert.ok(lanes.filter((l) => !l.selected).every((l) => l.note.includes("不适用")));
      }
      // If backend estimates change independently of node count, never replace the selected estimate.
      const varied = compareRouteLanes({ ...route, estimated_calls: 9 }, pause);
      assert.equal(varied.find((l) => l.selected)?.calls, 9);
    }
  } finally {
    fs.rmSync(temp, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
  }
});

test("route explanations translate known reasons without hiding unknown ones", () => {
  assert.match(routeReason("cross_module_scope(3_modules)"), /3 个模块/);
  assert.match(routeReason("fallback_to_deterministic_deep_template"), /备用路线/);
  assert.equal(routeReason("new_policy_reason"), "new_policy_reason");
});

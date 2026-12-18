import assert from "node:assert/strict";
import { test } from "node:test";
import { historyRows } from "../src/shared/missionHistory";
import type { MissionSummaryDto } from "../src/shared/types";

const now = new Date(2026, 0, 2, 1, 30);
function mission(id: string, day: number, status = "completed"): MissionSummaryDto {
  return { mission_id: id, mission_handle: "handle_" + id, workspace_handle: "w",
    target_branch: "feature/Book", goal: "添加夜间模式 " + id, current_stage: "implement",
    owner_generation: 1, pause_reason: null, status, created_at: "", updated_at: new Date(2026, 0, day, 1).toISOString() };
}

test("pinned and local calendar groups remain exclusive across the New Year and invalid timestamps", () => {
  const tasks = [mission("old", -5), mission("first", 1), mission("week", 0),
    mission("today", 2), mission("pinned", -9), { ...mission("unknown", 2), updated_at: "bad" }];
  const rows = historyRows(tasks, new Set(["pinned"]), "", "all", new Set(), now);
  assert.deepEqual(rows.map(row => row.section), ["已置顶", "今天", "昨天", "过去 7 天", "更早", "时间未知"]);
  assert.equal(rows[0].mission.mission_id, "pinned");
  assert.equal(rows.at(-1)?.stamp, "");
  assert.equal(tasks[0].mission_id, "old");
});

test("search combines terms across fields, filters include queued work and known manual decisions", () => {
  const tasks = [mission("ID_X", 2), mission("r", 1, "running"), mission("q", 1, "queued"),
    mission("err", 0, "failed"), mission("p", -1, "awaiting_approval")];
  const ids = (filter: Parameters<typeof historyRows>[3], query = "") =>
    historyRows(tasks, new Set(), query, filter, new Set(["handle_ID_X"]), now).map(row => row.mission.mission_id);
  assert.deepEqual(ids("all", "  夜间  BOOK id_x  "), ["ID_X"]);
  assert.deepEqual(ids("attention"), ["ID_X", "p"]);
  assert.deepEqual(ids("live"), ["r", "q"]);
  assert.deepEqual(ids("stopped"), ["err"]);
  assert.deepEqual(ids("done", "not-found"), []);
});

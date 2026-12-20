import type { CostTotals, MissionDetailDto, WorkflowNodeRunDto, WorkflowRunDetailDto } from "./types";

import { providerLabel } from "./types";

export function isClosedRun(status: string) {
  return status === "completed" || status === "failed" || status === "cancelled";
}

function seconds(value: number) {
  const rounded = value >= 60 ? Math.round(value) : Number(value.toFixed(3));
  return rounded >= 60 ? `${Math.floor(rounded / 60)} 分 ${rounded % 60} 秒` : `${rounded} 秒`;
}

function timing(sum: number | null, timed: number | undefined, count: number) {
  if (!count || timed === 0 || sum == null || !Number.isFinite(sum) || sum <= 0) return "未知";
  if (timed == null) return `${seconds(sum)}（覆盖范围未知）`;
  return timed < count ? `${seconds(sum)}（部分：${timed}/${count} 条有计时）` : seconds(sum);
}

export function costRow(row: CostTotals) {
  const format = (n: number | null) => n == null ? "—" : n.toLocaleString("zh-CN");
  const unknown = row.calls - row.measured - row.estimated;
  return {
    calls: row.calls ? format(row.calls) : "未记录",
    measured: format(row.measured_tokens), estimated: format(row.estimated_tokens),
    coverage: !row.calls ? "用量未知" : unknown ? unknown + " 次用量未知" : "",
    time: timing(row.duration_s, row.timed, row.calls),
  };
}

function latestFeedback(node: WorkflowNodeRunDto) {
  if (node.attempt_no < 2) return;
  // Retry counters alone also advance for quota recovery, conflicts, and manual reruns.
  return node.input_sources.findLast(s =>
    (s.kind === "gate_failure" && s.source_node_id === node.node_id) || s.kind === "review_feedback");
}

function elapsed(node: WorkflowNodeRunDto) {
  if (!node.started_at || !node.ended_at) return null;
  const ms = Date.parse(node.ended_at) - Date.parse(node.started_at);
  return Number.isFinite(ms) && ms > 0 ? ms / 1000 : null;
}

function excerpt(value: unknown) {
  if (typeof value !== "string") return "";
  const line = value.replace(/\s+/g, " ").trim();
  return line.length > 180 ? line.slice(0, 179) + "…" : line;
}

export function buildTaskBill(mission: MissionDetailDto, run: WorkflowRunDetailDto) {
  const telemetry = mission.telemetry_summary?.mission_id === run.mission_id ? mission.telemetry_summary : null;
  const rows = telemetry?.by_provider ?? [];
  const providers = [...new Set([...rows.map(r => r.provider), ...run.nodes.map(n => n.provider).filter(Boolean)])].map(id => {
    const row = rows.find(r => r.provider === id);
    const attempts = row?.call_count ?? 0;
    const observed = row?.observed_call_count ?? 0;
    const unknown = row?.unknown_call_count ?? 0;
    // Snapshots cover the provider's account windows, not this mission's quota delta.
    const quotas = (mission.provider_quotas ?? []).filter(q => q.provider === id && q.observation === "observed")
      .flatMap(q => {
        const windows = [
          [q.primary_used_percent, q.primary_window_mins, "主窗口"],
          [q.secondary_used_percent, q.secondary_window_mins, "次窗口"],
        ] as const;
        const known = windows.flatMap(([pct, mins, name]) => {
          if (pct == null || !Number.isFinite(pct) || pct < 0 || pct > 100) return [];
          const period = mins && mins > 0 ? (mins % 1440 === 0 ? `${mins / 1440} 天` :
            mins % 60 === 0 ? `${mins / 60} 小时` : `${mins} 分钟`) : name;
          return [`${period}已用 ${pct}%`];
        });
        return known.length ? [`${q.limit_id || id}：${known.join("、")}（${q.observed_at}）`] : [];
      });
    return {
      id, label: providerLabel(id),
      attempts: attempts ? `${attempts} 条尝试记录` : "未知（无尝试记录）",
      usage: attempts ? `用量实测 ${observed}、估算 ${attempts - observed - unknown}、未知 ${unknown}` : null,
      timing: timing(row?.total_duration_s ?? null, row?.timed_call_count, attempts), quotas,
    };
  });
  const candidates = run.candidates ?? [];
  const candidateById = new Map(candidates.map(c => [c.candidate_id, c]));
  const rework = run.nodes.flatMap(node => {
    const source = latestFeedback(node);
    const entry = run.rework?.entries.find(e => e.id === node.id);
    if (!source || (run.rework && !entry) || entry?.kind === "bootstrap") return [];
    const candidate = node.candidate_id ? candidateById.get(node.candidate_id) : undefined;
    const matches = candidate && candidate.mission_id === run.mission_id && candidate.node_id === node.node_id &&
      candidate.attempt_no === node.attempt_no && candidate.candidate_head_sha === node.candidate_head_sha;
    return [{
      id: node.id, title: node.title, attempt: node.attempt_no, status: node.status,
      reason: entry?.kind === "manual" ? "手动追加" : source.kind === "gate_failure" ? "门禁未通过" : "审阅要求修改",
      feedback: excerpt(entry?.reason || source.summary), summary: excerpt(node.output_json.summary),
      files: matches ? candidate.files_changed : [],
      elapsed: elapsed(node),
    }];
  });
  const timedRework = rework.flatMap(n => n.elapsed == null ? [] : [n.elapsed]);
  const allTimedCounts = rows.every(r => r.timed_call_count != null);
  const gate = telemetry?.gate_timing;
  return {
    providers, atLimit: (telemetry?.total_calls ?? 0) >= 2000,
    modelTime: timing(rows.reduce((n, r) => n + r.total_duration_s, 0),
      allTimedCounts ? rows.reduce((n, r) => n + (r.timed_call_count ?? 0), 0) : undefined,
      rows.reduce((n, r) => n + r.call_count, 0)),
    gateTime: timing(gate?.duration_s ?? null, gate?.timed_count, gate?.record_count ?? 0),
    gateCount: gate?.record_count, rework,
    reworkTime: timing(timedRework.reduce((a, b) => a + b, 0), timedRework.length, rework.length),
    failedGates: run.candidates?.flatMap(c => c.gates).filter(g => !g.passed).length,
    requestedReviews: run.candidates?.flatMap(c => c.reviews).filter(r => r.verdict === "changes_requested").length,
    requestedNodes: run.nodes.filter(n => n.review_verdict === "changes_requested").length,
  };
}

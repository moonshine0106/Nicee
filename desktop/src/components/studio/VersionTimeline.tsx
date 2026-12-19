import { useState } from "react";
import type { MissionSummaryDto, WorkflowCandidateDto, WorkflowRunDetailDto } from "../../shared/types";
import { canContinue, relatedMissions, versionName } from "../../shared/iteration";
import { comparisonMissions } from "../../shared/versionComparison";
import { VersionComparison } from "./VersionComparison";
import "./iteration.css";

const labels: Record<string,string> = {
  completed: "完成", failed: "失败", cancelled: "已停止", running: "运行中", queued: "已排队",
  paused_for_human: "已暂停", merged: "已合并", ready_to_merge: "待合并", active: "候选",
  cleaned: "已清理", superseded: "历史", awaiting_approval: "待审批",
};

export function VersionTimeline({ current, recent, run, busy, select, inspect, start, startCompared }: {
  current: MissionSummaryDto;
  recent: MissionSummaryDto[];
  run: WorkflowRunDetailDto;
  busy: boolean;
  select: (handle: string) => void;
  inspect: (candidate: WorkflowCandidateDto) => void;
  start?: (candidate: WorkflowCandidateDto) => void;
  startCompared: (candidate: WorkflowCandidateDto, summary: MissionSummaryDto, run: WorkflowRunDetailDto) => void;
}) {
  const [compare, setCompare] = useState(false);
  const tree = relatedMissions(current, recent);
  const versions = run.candidates ?? [];
  const info = run.iteration;
  const source = info?.source;
  const comparable = versions.length > 1 || comparisonMissions(current, recent).length > 1;
  if (!versions.length && !info && tree.length < 2 && !comparable) return null;
  return <details className="version-history">
    <summary>
      <strong>版本时间线</strong>
      <span>{tree.length} 个任务 · 本次 {versions.length} 个版本</span>
      {info && <span className="version-from">{info.label} · 从 {source
        ? versionName(source) + " " + source.candidate_head_sha.slice(0,8)
        : run.target_branch + " " + run.base_commit_sha.slice(0,8)} 继续</span>}
    </summary>
    {comparable && <div className="version-compare-entry">
      <button type="button" className="btn-secondary" aria-expanded={compare}
        onClick={() => setCompare(value => !value)}>{compare ? "收起版本对比" : "对比版本"}</button>
      {compare && <VersionComparison current={current} recent={recent} run={run} busy={busy} start={startCompared} />}
    </div>}
    <ol aria-label="相关任务和版本">
      {tree.map(({mission:m, depth}) => {
        const active = m.mission_id === current.mission_id;
        const origin = m.source_sha && m.source_version ? versionName({ node_id:m.source_node ?? "", version_no:m.source_version }) : "";
        return <li key={m.mission_id} style={{ marginInlineStart: Math.min(5,depth)*14 }} data-current={active}>
          <div className="version-task">
            <small>{active ? "当前任务" : labels[m.status] ?? m.status}</small>
            {active ? <strong>{m.goal}</strong> : <button type="button" className="btn-inline-link" disabled={busy}
              onClick={() => select(m.mission_handle)}>{m.goal}</button>}
            {origin && <span>来自 {origin} · <code>{m.source_sha?.slice(0,8)}</code></span>}
            {m.created_at && <time dateTime={m.created_at}>{new Date(m.created_at).toLocaleDateString("zh-CN")}</time>}
          </div>
          {active && versions.map(c => {
            const regressions = c.acceptance?.filter(a => a.regression).length ?? 0;
            const passed = c.acceptance?.filter(a => a.status === "passed" && a.policy !== "retired").length ?? 0;
            const count = c.acceptance?.filter(a => a.policy !== "retired").length ?? 0;
            const parent = versions.find(v => v.candidate_id === c.supersedes_candidate_id ||
              c.parent_candidate_ids?.includes(v.candidate_id));
            return <div className="version-link" key={c.candidate_id}>
              <b>{versionName(c)}</b>
              <code title={c.candidate_head_sha}>{c.candidate_head_sha.slice(0,8)}</code>
              <span>{labels[c.status] ?? c.status}</span>
              {parent && <span>基于版本 {parent.version_no}</span>}
              <span>{c.files_changed.length} 个文件</span>
              {count > 0 && <span>通过 {passed}/{count}</span>}
              {regressions > 0 && <strong className="text-err">退化 {regressions} 项</strong>}
              <div className="version-actions">
                <button type="button" className="btn-inline-link" disabled={busy}
                  onClick={() => inspect(c)}>查看详情</button>
                {start && canContinue(c) && <button type="button" className="btn-inline-link"
                  disabled={busy} onClick={() => start(c)}>基于此版继续</button>}
              </div>
            </div>;
          })}
        </li>;
      })}
    </ol>
    <p className="text-muted">按最近任务中的续改关系展示。点击任务查看它的版本、截图和验收记录。</p>
  </details>;
}

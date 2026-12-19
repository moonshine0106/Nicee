import { useEffect, useState } from "react";
import { versionName } from "../../shared/iteration";
import type {
  AcceptanceCriterionDto, MissionDetailDto, MissionSummaryDto, NiceDesktopApi, VersionRef,
  WorkflowCandidateDto, WorkflowRunDetailDto,
} from "../../shared/types";
import {
  canContinueComparedVersion, compareRequirements, comparisonCandidateKey, comparisonCandidates, comparisonMissions,
} from "../../shared/versionComparison";
import { useWebScreenshot, WebScreenshot } from "./WebScreenshot";
import "./versionComparison.css";

type StartVersion = (candidate: WorkflowCandidateDto, summary: MissionSummaryDto, run: WorkflowRunDetailDto) => void;

function useComparedMission(mission: MissionSummaryDto | undefined, current: MissionSummaryDto, run: WorkflowRunDetailDto) {
  const handle = mission?.mission_handle;
  const missionId = mission?.mission_id;
  const active = handle === current.mission_handle;
  const [read, setRead] = useState<{ key: string; detail?: MissionDetailDto; error?: string }>();
  const [refresh, setRefresh] = useState(0);
  const workspace = current.workspace_handle;
  const branch = current.target_branch;
  const key = JSON.stringify([handle, missionId, workspace, branch, mission?.owner_generation, mission?.updated_at, refresh]);

  useEffect(() => {
    if (!handle || active) return;
    let valid = true;
    async function load(handle: string) {
      try {
        const { ok, mission: detail } = await window.niceDesktop.getMissionDetail(handle);
        if (!valid) return;
        const summary = detail?.summary;
        if (!ok || !detail?.workflow_run || summary?.mission_handle !== handle || summary.mission_id !== missionId ||
            summary.workspace_handle !== workspace || summary.target_branch !== branch ||
            detail.workflow_run.mission_id !== missionId || detail.workflow_run.target_branch !== branch) {
          setRead({ key, error: "无法读取该任务的版本，请刷新后重试。" });
        } else {
          setRead({ key, detail });
        }
      } catch {
        if (valid) setRead({ key, error: "无法连接工作区，请重试。" });
      }
    }
    void load(handle);
    return () => { valid = false; };
  }, [active, branch, handle, key, missionId, workspace]);

  if (active) return { summary: current, run };
  const resolved = read?.key === key ? read : undefined;
  return {
    summary: resolved?.detail?.summary,
    run: resolved?.detail?.workflow_run,
    loading: !!handle && !resolved,
    error: resolved?.error,
    retry: () => setRefresh(value => value + 1),
  };
}

function versionRef(summary: MissionSummaryDto, candidate: WorkflowCandidateDto): VersionRef {
  return { mission_handle: summary.mission_handle, candidate_id: candidate.candidate_id,
    candidate_head_sha: candidate.candidate_head_sha };
}

function candidateTitle(run: WorkflowRunDetailDto | null | undefined, candidate: WorkflowCandidateDto) {
  const title = run?.snapshot.nodes.find(node => node.node_id === candidate.node_id)?.title;
  const variant = candidate.node_id === "variant_a" || candidate.node_id === "variant_b";
  return `${!variant && title ? `${title} · ` : ""}${versionName(candidate)} · ${candidate.candidate_head_sha.slice(0, 8)}`;
}

function ComparedVersion({ side, missions, selected, onMission, onCandidate, choice, candidates, candidate, info, busy, start }: {
  side: string;
  missions: MissionSummaryDto[];
  selected: string;
  onMission: (value: string) => void;
  onCandidate: (value: string) => void;
  choice: string;
  candidates: WorkflowCandidateDto[];
  candidate?: WorkflowCandidateDto;
  info: ReturnType<typeof useComparedMission>;
  busy: boolean;
  start: StartVersion;
}) {
  const shot = useWebScreenshot(selected, candidate, undefined, true);
  const { run, summary } = info;
  const eligible = summary && run && candidate && canContinueComparedVersion(run, candidate);
  return <article className="version-compare-side" aria-label={side}>
    <h4>{side}</h4>
    <label>任务
      <select className="nice-select" aria-label={`${side}任务`} value={selected} onChange={event => onMission(event.target.value)}>
        {missions.map(mission => <option key={mission.mission_handle} value={mission.mission_handle}>
          {mission.goal}{mission.created_at ? ` · ${new Date(mission.created_at).toLocaleDateString("zh-CN")}` : ""}
        </option>)}
      </select>
    </label>
    <label>版本
      <select className="nice-select" aria-label={`${side}候选版本`} value={choice} disabled={!candidates.length}
        onChange={event => onCandidate(event.target.value)}>
        {!candidate && <option value={choice}>{choice ? "版本已变化，请重新选择" : "暂无候选版本"}</option>}
        {candidates.map(version => <option value={comparisonCandidateKey(version)} key={comparisonCandidateKey(version)}>
          {candidateTitle(run, version)}
        </option>)}
      </select>
    </label>
    {info.loading && <p className="text-muted" role="status">正在读取版本…</p>}
    {info.error && <p className="text-err" role="alert">{info.error}{" "}
      <button type="button" className="btn-inline-link" onClick={info.retry}>重试</button>
    </p>}
    {candidate && <>
      <div className="version-compare-shot">
        {shot ? <WebScreenshot shot={shot} /> : <p className="text-muted">此版本没有已保存的截图</p>}
      </div>
      {eligible && <button type="button" className="btn-secondary" disabled={busy}
        onClick={() => start(candidate, summary, run)}>基于此版继续修改</button>}
    </>}
  </article>;
}

const verification = { passed: "通过", failed: "未通过", unverified: "待验证" };
const retention = { keep: "必须保留", flexible: "允许调整", retired: "已废弃" };
const requirementChange = { added: "新增", removed: "移除", modified: "修改", verification: "验收变化" };

function RequirementRecord({ item }: { item?: AcceptanceCriterionDto }) {
  if (!item) return <span className="text-muted">清单中无此项</span>;
  return <div className="version-compare-record">
    <span>{item.requirement}</span>
    <small>{retention[item.policy ?? "keep"]}{item.policy === "retired" ? "" : ` · ${verification[item.status]}`}</small>
    {item.evidence && <p className="text-muted">{item.evidence}</p>}
    {item.verification && <p className="text-muted">{item.verification}</p>}
  </div>;
}

function ComparedRequirements({ left, right, leftRun, rightRun }: {
  left: WorkflowCandidateDto; right: WorkflowCandidateDto; leftRun?: WorkflowRunDetailDto | null; rightRun?: WorkflowRunDetailDto | null;
}) {
  const changes = compareRequirements(left, right, leftRun ?? undefined, rightRun ?? undefined);
  const regressions = changes?.filter(change => change.regression).length ?? 0;
  return <section aria-label="需求变化" className="version-compare-result">
    <h4>需求变化{changes?.length ? ` · ${changes.length} 项` : ""}{regressions > 0 &&
      <strong className="text-err">退化 {regressions} 项</strong>}</h4>
    {!changes ? <p className="text-muted">至少一侧缺少验收清单，暂无法比较需求。</p> : !changes.length ?
      <p className="text-muted">两份清单的需求和验收状态一致。</p> : changes.map(change =>
        <details className="version-compare-requirement" key={change.id}>
          <summary>
            <span className={change.regression ? "text-err" : "text-muted"}>
              {change.regression ? "功能退化" : requirementChange[change.kind]}
            </span>
            <strong>{change.after?.requirement ?? change.before?.requirement}</strong>
            {change.before?.status !== change.after?.status && change.before && change.after &&
              change.before.policy !== "retired" && change.after.policy !== "retired" &&
              <span>{verification[change.before.status]} → {verification[change.after.status]}</span>}
          </summary>
          <div className="version-compare-grid">
            <div><small>基准版本</small><RequirementRecord item={change.before} /></div>
            <div><small>对比版本</small><RequirementRecord item={change.after} /></div>
          </div>
        </details>)}
  </section>;
}

type FileReply = Awaited<ReturnType<NiceDesktopApi["getVersionFileChanges"]>>;
const fileChange = { A: "新增", D: "删除", M: "修改", T: "类型变化" };

function ComparedFiles({ left, right }: { left: VersionRef; right: VersionRef }) {
  const [result, setResult] = useState<FileReply>();
  const [retry, setRetry] = useState(0);
  const signature = JSON.stringify([left, right]);
  useEffect(() => {
    let current = true;
    const [left, right] = JSON.parse(signature) as [VersionRef, VersionRef];
    void window.niceDesktop.getVersionFileChanges(left, right).then(response => {
      if (current) setResult(response);
    }).catch(() => {
      if (current) setResult({ ok: false });
    });
    return () => { current = false; };
  }, [signature, retry]);
  const files = result?.ok ? result.changes ?? [] : [];
  return <section aria-label="文件变化" className="version-compare-result">
    <h4>文件变化{files.length > 0 && ` · ${files.length}${result?.truncated ? "+" : ""} 个文件`}</h4>
    {!result ? <p className="text-muted" role="status">正在读取两个提交间的文件变化…</p> : !result.ok ?
      <p className="text-err" role="alert">{result.error?.message ?? "文件变化不可用。"}{" "}
        <button type="button" className="btn-inline-link" onClick={() => { setResult(undefined); setRetry(value => value + 1); }}>重试</button>
      </p> : files.length === 0 && <p className="text-muted">两个提交的文件内容一致。</p>}
    {result?.truncated && <p className="text-muted">文件较多，仅展示部分变化。</p>}
    {files.length > 0 && <ul aria-label="提交间变化的文件" className="version-compare-files">
      {files.map(file => <li key={file.path} data-status={file.status}>
        <span>{fileChange[file.status]}</span><code>{file.path}</code>
      </li>)}
    </ul>}
  </section>;
}

export function VersionComparison({ current, recent, run, busy, start }: {
  current: MissionSummaryDto;
  recent: MissionSummaryDto[];
  run: WorkflowRunDetailDto;
  busy: boolean;
  start: StartVersion;
}) {
  const missions = comparisonMissions(current, recent);
  const currentCandidates = comparisonCandidates(run);
  const parent = missions.find(mission => mission.mission_id === current.parent_mission_id);
  const other = parent ?? missions.find(mission => mission.mission_handle !== current.mission_handle);
  const [leftHandle, setLeftHandle] = useState(() => currentCandidates.length < 2 && other ? other.mission_handle : current.mission_handle);
  const [rightHandle, setRightHandle] = useState(current.mission_handle);
  const [leftChoice, setLeftChoice] = useState<string>();
  const [rightChoice, setRightChoice] = useState<string>();
  const leftInfo = useComparedMission(missions.find(mission => mission.mission_handle === leftHandle), current, run);
  const rightInfo = useComparedMission(missions.find(mission => mission.mission_handle === rightHandle), current, run);
  const leftVersions = comparisonCandidates(leftInfo.run);
  const rightVersions = comparisonCandidates(rightInfo.run);
  const defaultLeft = leftHandle === rightHandle ? leftVersions[1] ?? leftVersions[0] :
    (leftInfo.summary?.mission_id === parent?.mission_id && current.source_sha &&
      leftVersions.find(candidate => candidate.candidate_head_sha === current.source_sha &&
        candidate.node_id === current.source_node && candidate.version_no === current.source_version)) || leftVersions[0];
  const leftKey = leftChoice ?? (defaultLeft ? comparisonCandidateKey(defaultLeft) : "");
  const rightKey = rightChoice ?? (rightVersions[0] ? comparisonCandidateKey(rightVersions[0]) : "");
  const left = leftVersions.find(candidate => comparisonCandidateKey(candidate) === leftKey);
  const right = rightVersions.find(candidate => comparisonCandidateKey(candidate) === rightKey);
  const same = leftHandle === rightHandle && leftKey === rightKey;

  return <section className="version-compare" aria-label="版本对比">
    <div className="version-compare-grid">
      <ComparedVersion side="基准版本" missions={missions} selected={leftHandle} choice={leftKey} candidates={leftVersions}
        candidate={left} info={leftInfo} busy={busy} start={start} onCandidate={setLeftChoice}
        onMission={handle => { setLeftHandle(handle); setLeftChoice(undefined); }} />
      <ComparedVersion side="对比版本" missions={missions} selected={rightHandle} choice={rightKey} candidates={rightVersions}
        candidate={right} info={rightInfo} busy={busy} start={start} onCandidate={setRightChoice}
        onMission={handle => { setRightHandle(handle); setRightChoice(undefined); }} />
    </div>
    {left && right && leftInfo.summary && rightInfo.summary ? same ?
      <p className="text-muted">请选择两个不同的候选版本。</p> : <>
        <ComparedRequirements left={left} right={right} leftRun={leftInfo.run} rightRun={rightInfo.run} />
        <ComparedFiles key={JSON.stringify([leftHandle, leftKey, rightHandle, rightKey])}
          left={versionRef(leftInfo.summary, left)} right={versionRef(rightInfo.summary, right)} />
      </> : <p className="text-muted">选择两个候选版本后查看需求和文件变化。</p>}
  </section>;
}

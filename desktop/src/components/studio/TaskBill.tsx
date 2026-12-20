import { useEffect, useMemo, useState } from "react";
import { ChevronDown, Clock, Receipt, Refresh, ShieldCheck } from "reicon-react";
import type { CostTotals, MissionDetailDto, ProjectBill, WorkflowRunDetailDto } from "../../shared/types";
import { providerLabel } from "../../shared/types";
import { buildTaskBill, costRow } from "../../shared/taskBill";
import { NiceIcon } from "../ui/NiceIcon";
import { runNodeStatusLabel } from "../../shared/runStatus";

function UsageRow({ label, row }: { label: string; row: CostTotals & { tasks?: number; covered?: number } }) {
  const usage = costRow(row);
  return <tr>
    <th scope="row">{label}{row.tasks != null && <small>{row.covered}/{row.tasks} 个任务有记录</small>}</th>
    <td>{usage.calls}</td><td>{usage.time}</td><td>{usage.measured}</td>
    <td>{usage.estimated}</td><td>{usage.coverage || "已覆盖"}</td>
  </tr>;
}

function CumulativeBill({ handle, id, calls }: { handle: string; id: string; calls: number | null }) {
  const [bill, setBill] = useState<ProjectBill>();
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    let active = true;
    setError("");
    const failed = "累计账单暂时无法读取。";
    void (async () => {
      try {
        const result = await window.niceDesktop.getProjectBill(handle);
        if (!active) return;
        if (result.ok && result.bill?.mission_id === id) setBill(result.bill);
        else setError(result.error?.message || failed);
      } catch {
        if (active) setError(failed);
      }
    })();
    return () => { active = false; };
  }, [handle, id, calls, refresh]);
  return <section className="project-bill" aria-label="累计账单">
    <div><strong>累计账单</strong>
      <button type="button" className="btn-inline-link" onClick={() => setRefresh(r => r + 1)}>刷新账单</button>
    </div>
    {error ? <p role="status">{error}</p> : !bill ? <p role="status">正在读取本地记录…</p> :
      <>
        <div className="project-cost-scroll">
          <table className="bill-providers" aria-label="累计用量">
            <thead><tr><th>统计范围</th><th>调用记录</th><th>模型用时</th><th>实测 Token</th><th>估算 Token</th><th>用量覆盖</th></tr></thead>
            <tbody>
              <UsageRow label="本轮" row={bill.current} />
              <UsageRow label="本轮及之前各轮" row={bill.lineage} />
              <UsageRow label="整个项目" row={bill.project} />
              {bill.providers.map(row => <UsageRow key={row.provider}
                label={"项目 · " + (providerLabel(row.provider) || "未标明服务商")} row={row} />)}
            </tbody>
          </table>
        </div>
        <p className="text-muted">前两行只沿当前版本追溯。项目累计包含所有分支、其他方案及失败重试，每条记录只计一次。
          {bill.planning_calls > 0 && `含独立规划 ${bill.planning_calls} 次。`}
          缺失用量不计为零。Token 和并行回合用时无法换算成实际扣费。</p>
      </>}
  </section>;
}

export function TaskBill({ mission, run }: { mission: MissionDetailDto; run: WorkflowRunDetailDto }) {
  const [expanded, setExpanded] = useState(false);
  const bill = useMemo(() => buildTaskBill(mission, run), [mission, run]);
  const book = run.rework;
  const evidence = book?.entries.filter(e => e.evidence_head) ?? [];
  const calls = mission.telemetry_summary?.mission_id === run.mission_id ? mission.telemetry_summary.total_calls : null;
  const count = (n?: number) => n == null ? "未知" : `${n} 条`;
  return (
    <details className="run-bill" onToggle={e => setExpanded(e.currentTarget.open)}>
      <summary>
        <strong><NiceIcon icon={Receipt} />任务账单</strong>
        <span>模型回合 {bill.modelTime}</span>
        <span>L2 门禁命令 {bill.gateTime}</span>
        {book ? <span>{evidence.length ? "返工及补证" : "自动返工"} {book.total}/{book.limits.total} 次</span> : <span>返工 {bill.rework.length} 条</span>}
        <NiceIcon icon={ChevronDown} />
      </summary>
      <div className="bill-body">
        {expanded && <CumulativeBill key={run.mission_id} id={run.mission_id}
          handle={mission.summary.mission_handle} calls={calls} />}
        {book && <p>审阅返修 {book.review - evidence.length} 次 · 只读补证 {evidence.length} 次
          （合计 {book.review}/{book.limits.review} 次） · 测试修复 {book.test}/{book.limits.test} 次
          · 手动追加 {book.manual} 次 · 补测 {book.bootstrap} 次 · 超时重试 {book.timeout} 次
          · 模型调用 {calls == null ? "未知" : calls + " 次"}</p>}
        {evidence.map(e => <p key={e.id} className="text-muted">补证版本 {e.evidence_head?.slice(0, 8)}　{e.reason}</p>)}
        {run.nodes.filter(n => n.status === "awaiting_human" && n.error_message).map(n =>
          <p key={n.id}>{n.title} · {n.error_message}</p>)}
        {run.nodes.filter(n => n.kind === "review").map(n => {
          const data = n.output_json;
          const issues = Array.isArray(data.blocking_issues) ? data.blocking_issues : [];
          const resolved = Array.isArray(data.resolved_ids) ? data.resolved_ids : [];
          const unchecked = Array.isArray(data.unverified) ? data.unverified : [];
          if (!issues.length && !resolved.length && !unchecked.length) return null;
          return <details className="bill-section" key={n.id}>
            <summary>{n.title} · 第 {n.attempt_no} 轮 · 阻断 {issues.length} 项</summary>
            {issues.map((item, index) => <p key={index}>{item && typeof item === "object"
              ? [item.id, item.title, item.requirement, item.impact, item.evidence, item.verification].filter(Boolean).join(" · ")
              : String(item)}</p>)}
            {resolved.length > 0 && <p>已解决 {resolved.join("、")}</p>}
            {unchecked.length > 0 && <p>未验证 {unchecked.join("、")}</p>}
          </details>;
        })}
        <dl className="bill-metrics">
          <div><dt><NiceIcon icon={Clock} />模型回合累计</dt><dd>{bill.modelTime}</dd></div>
          <div><dt><NiceIcon icon={ShieldCheck} />L2 门禁命令 · {count(bill.gateCount)}</dt><dd>{bill.gateTime}</dd></div>
          <div><dt><NiceIcon icon={Refresh} />返工节点历时 · {count(bill.rework.length)}</dt>
            <dd>{bill.rework.length ? bill.reworkTime : "无返工记录"}</dd></div>
        </dl>
        <p className="text-muted">计时含并发和工具执行。返工与模型、门禁耗时可能重叠。模型自行运行的测试无法单独计时。</p>
        {bill.providers.length ? (
          <table className="bill-providers" aria-label="模型尝试记录">
            <thead><tr><th>服务商</th><th>调用记录</th><th>回合耗时</th><th>用量记录</th></tr></thead>
            <tbody>{bill.providers.map(p => (
              <tr key={p.id}>
                <th scope="row">{p.label}</th><td>{p.attempts}</td><td>{p.timing}</td>
                <td>{p.usage ?? "未知"}</td>
              </tr>
            ))}</tbody>
          </table>
        ) : <p>未记录可归属的模型调用，用量未知。</p>}
        <p className="text-muted">仅统计本任务的遥测记录，排队、预算预留和未记录的调用均不计入。
          {bill.atLimit && <strong className="text-warn">已达到 2,000 条展示上限，后续记录可能未计入。</strong>}</p>
        <details className="bill-section">
          <summary>返工记录 · {count(bill.rework.length)}</summary>
          <p>未通过的门禁回执 {count(bill.failedGates)} · 要求修改的节点审阅 {count(bill.requestedNodes)} · 要求修改的候选审阅 {count(bill.requestedReviews)}</p>
          <p className="text-muted">这里只展示带返工反馈的节点记录。打回后仍需核实修复结果。</p>
          {bill.rework.map(r => (
            <article key={r.id}>
              <strong>{r.title} · 第 {r.attempt} 次</strong> · {r.reason} · {runNodeStatusLabel(r.status)}
              {r.feedback && <p>反馈　{r.feedback}</p>}
              {r.summary && <p>节点自述　{r.summary}</p>}
              {r.files.length ? <p>相对基线的改动　{r.files.slice(0, 5).join("、")}
                {r.files.length > 5 && ` 等 ${r.files.length} 个文件`}</p> :
                !r.summary && <p>没有可核对的改动摘要。</p>}
            </article>
          ))}
        </details>
        <details className="bill-section">
          <summary>账户额度 · 本任务实际扣减未知</summary>
          <p className="text-muted">这里显示本地保存的账户窗口快照。展开时不会刷新额度。</p>
          {bill.providers.map(p => <p key={p.id}>{p.label}　{p.quotas.length ? p.quotas.join(" · ") : "未知"}</p>)}
        </details>
      </div>
    </details>
  );
}

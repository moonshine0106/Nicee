import { useMemo } from "react";
import type { MissionDetailDto, WorkflowRunDetailDto } from "../../shared/types";
import { buildTaskBill } from "../../shared/taskBill";
import { runNodeStatusLabel } from "./WorkflowCanvas";

export function TaskBill({ mission, run }: { mission: MissionDetailDto; run: WorkflowRunDetailDto }) {
  const bill = useMemo(() => buildTaskBill(mission, run), [mission, run]);
  return (
    <details open className="wf-run-block">
      <summary><strong>任务账单</strong></summary>
      <div className="wf-candidate-detail tabular-nums">
        <p><strong>模型回合 {bill.modelTime}</strong> · <strong>L2 门禁命令 {bill.gateTime}</strong>
          {bill.gateCount != null && `（${bill.gateCount} 条不同门禁记录）`}</p>
        <p className="text-muted">按记录累计，含并发；模型回合可能包含工具执行，不是纯等待。模型自行运行的测试无法单独计时。</p>
        <ul className="wf-source-list" aria-label="模型尝试记录">
          {bill.providers.length === 0 && <li>未记录可归属的模型调用，用量未知。</li>}
          {bill.providers.map(p => <li key={p.id}>
            <strong>{p.label}</strong>：{p.attempts} · 回合耗时 {p.timing}{p.usage && ` · ${p.usage}`}
          </li>)}
        </ul>
        <p className="text-muted">只统计本任务留下的遥测，不把排队、预算预留或未记录的调用算作实跑。
          {bill.atLimit && " 已达到 2,000 条展示上限，后续记录可能未计入。"}</p>
        <div>
          <strong>返工记录</strong>
          <p>{bill.rework.length ? `${bill.rework.length} 条带返工反馈的节点记录 · 节点历时 ${bill.reworkTime}（与模型和门禁时间可能重叠）` :
            "未找到带返工反馈的节点记录。"}</p>
          {bill.rework.length > 0 && <ol>{bill.rework.map(r => <li key={r.id}>
            {r.title} · 第 {r.attempt} 次 · {r.reason} · {runNodeStatusLabel(r.status)}
            {r.feedback && <div>反馈：{r.feedback}</div>}
            {r.summary && <div>节点自述：{r.summary}</div>}
            {r.files.length > 0 ? <div>此版相对基线的改动文件：{r.files.slice(0, 5).join("、")}
              {r.files.length > 5 && ` 等 ${r.files.length} 个`}</div> :
              !r.summary && <div>没有可核对的改动摘要。</div>}
          </li>)}</ol>}
          <p className="text-muted">未通过的门禁回执 {bill.failedGates == null ? "未知" : `${bill.failedGates} 条`} · 要求修改的节点审阅 {bill.requestedNodes} 条、候选审阅回执 {bill.requestedReviews == null ? "未知" : `${bill.requestedReviews} 条`}。打回不等于已修复。</p>
        </div>
        <details>
          <summary>额度：本任务实际扣减未知</summary>
          <p className="text-muted">以下是本地已保存的账户窗口快照，不是任务消耗，也不会刷新额度。</p>
          {bill.providers.map(p => <p key={p.id}>{p.label}：{p.quotas.length ? p.quotas.join("；") : "未知"}</p>)}
        </details>
      </div>
    </details>
  );
}

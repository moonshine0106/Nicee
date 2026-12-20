import type { WorkflowRoutePreviewDto } from "../../shared/types";
import { compareRouteLanes } from "./routeLaneGuide";
import "./route-lanes.css";

export function RouteComparison({ route, pause }: { route: WorkflowRoutePreviewDto; pause: boolean }) {
  return (
    <section className="route-comparison" aria-label="路线对比（仅供参考）">
      <ul className="route-lanes">
        {compareRouteLanes(route, pause).map((lane) => (
          <li key={lane.id} className="route-lane" data-matched={lane.selected || undefined}>
            <strong>{lane.name}</strong> · 约 {lane.calls} 次调用
            <span>{lane.steps}</span>
            <span>{lane.pause}</span>
            <small>{lane.note}</small>
          </li>
        ))}
      </ul>
      <p>写入任务交付前都要通过 L2 质量检查和 L3 独立代码终审。</p>
      <p className="text-muted">调用数按每个节点运行一遍估算，不含返工、重试或按需生成流程的调用。对比不会切换路线。</p>
      {route.requires_human_confirmation && <p>当前路线需要人工确认。</p>}
      {route.recommend_on_demand_generation && (
        <p>如需并行拆分，可另行生成 DAG；生成失败不会自动采用备用路线。</p>
      )}
    </section>
  );
}

import { useEffect, useState } from "react";
import type { MissionEventDto, WorkflowNodeRunDto } from "../../shared/types";
import { activityText, latestActivities } from "../../shared/modelActivity";

export function ModelActivity({ mission, events, nodes, running }: {
  mission: string;
  events: MissionEventDto[];
  nodes: ReadonlyMap<string, WorkflowNodeRunDto>;
  running: boolean;
}) {
  const rows = latestActivities(mission, events, nodes, running);
  const ticking = rows.some(row => !row.item.action);
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!ticking) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [ticking]);
  if (!rows.length) return null;
  return <section className="model-activity" aria-label="模型运行状态">
    {rows.map(({ item, ts }) => {
      const since = Math.max(0, (now - Date.parse(ts)) / 1000) || 0;
      return <div key={item.node_id}>
        <strong>{item.title || item.node_id}</strong>
        <span>{item.native_model}</span>
        <span>{activityText(item, since)}</span>
      </div>;
    })}
  </section>;
}

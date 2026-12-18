import { useEffect, useState } from "react";
import { Clock } from "reicon-react";
import { NiceIcon } from "../ui/NiceIcon";

export function RunDuration({ start, end, compact }: { start: string; end?: string; compact?: boolean }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (end !== undefined) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [end]);
  const seconds = Math.floor(((end === undefined ? now : Date.parse(end)) - Date.parse(start)) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0) return null;
  const time = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60];
  if (compact && !time[0]) time.shift();
  return <span className="run-duration" title={compact ? "本轮节点耗时" : "自创建起的耗时，含等待时间"}>
    {!compact && <NiceIcon icon={Clock} />}{time.map(n => String(n).padStart(2, "0")).join(":")}
  </span>;
}

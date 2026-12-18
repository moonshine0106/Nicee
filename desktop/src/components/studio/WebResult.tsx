import { useState } from "react";
import { FolderOpen, Play } from "reicon-react";
import type { WorkflowCandidateDto } from "../../shared/types";
import { NiceIcon } from "../ui/NiceIcon";
import { WebScreenshot, type ScreenshotState } from "./WebScreenshot";

export function WebResult({ candidate, mission, confirm, busy, shot, other }: {
  shot: ScreenshotState;
  other?: ScreenshotState;
  candidate: WorkflowCandidateDto;
  mission: string;
  confirm?: () => void;
  busy: boolean;
}) {
  const web = candidate.web!;
  const [error, setError] = useState("");
  const [opening, setOpening] = useState(false);

  async function open(action: "open" | "folder") {
    setError("");
    setOpening(true);
    try {
      const result = await window.niceDesktop.webResult(mission, candidate.candidate_id, action);
      if (!result.ok) setError(result.error?.message ?? "打开失败");
    } catch {
      setError("无法连接桌面程序，请重新打开任务。");
    } finally {
      setOpening(false);
    }
  }

  return (
    <section aria-label="网页成果" className="web-result">
      <WebScreenshot shot={shot} other={other} />
      <div>
        <strong>{web.status === "passed" ? "网页检查通过" : web.status === "failed" ? "网页检查未通过" : "网页待核实"}</strong>
        <span className="text-muted"> · {candidate.status === "merged" ? "已合并" : "候选版本"} {candidate.version_no}</span>
        {web.entry && <p className="text-muted">本地 HTTP 服务 · <code>{web.entry}</code></p>}
        {web.errors.map((message, i) => <p className="text-err" key={i}>{message}</p>)}
        {!!web.verified?.length && <p>已验证　{web.verified.join("、")}</p>}
        {!!web.unverified?.length && <p className="text-muted">未验证　{web.unverified.join("、")}</p>}
        <div className="wf-action-buttons">
          {web.entry && <button type="button" disabled={opening} className="btn-primary" onClick={() => void open("open")}>
            <NiceIcon icon={Play} />运行作品</button>}
          <button type="button" disabled={opening} className="btn-secondary" onClick={() => void open("folder")}>
            <NiceIcon icon={FolderOpen} />打开目录</button>
          {confirm && <button type="button" className="btn-secondary" disabled={busy} onClick={confirm}>确认合并</button>}
        </div>
        {error && <p className="text-err" role="alert">{error}</p>}
      </div>
    </section>
  );
}

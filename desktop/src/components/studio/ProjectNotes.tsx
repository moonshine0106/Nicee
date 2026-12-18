import { Clock, ChevronDown } from "reicon-react";
import { NiceIcon } from "../ui/NiceIcon";
import { useState } from "react";
import type { ProjectNotes as Notes } from "../../shared/types";

const labels = { preferences: "明确偏好", launch: "启动方式", tests: "测试命令", decisions: "关键决定" };

export function ProjectNotes({ handle }: { handle: string }) {
  const [draft, setDraft] = useState<Partial<Notes>>({});
  const [message, setMessage] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  async function sync(save: boolean) {
    if (busy) return;
    setBusy(true);
    setMessage("");
    try {
      const res = await window.niceDesktop.projectNotes(handle, save
        ? { preferences: "", launch: "", tests: "", decisions: "", ...draft } : undefined);
      if (res.ok && res.notes) {
        setDraft(res.notes);
        setLoaded(true);
        setMessage(save ? "已保存" : "");
      } else setMessage(res.error?.message ?? "项目记录不可用");
    } catch {
      setMessage("读写失败，请重新打开项目记录。");
    } finally { setBusy(false); }
  }
  return <details className="project-notes" onToggle={e => {
    if (e.currentTarget.open && !loaded) void sync(false);
  }}>
    <summary><NiceIcon icon={Clock} />项目记录<NiceIcon icon={ChevronDown} /></summary>
    <p className="text-muted">仅在本项目中保存。新要求优先，记录里的命令不会自动执行。</p>
    <div className="notes-grid">
      {(Object.keys(labels) as (keyof Notes)[]).map(key => <label key={key}>{labels[key]}
        <textarea rows={2} className="nice-input" value={draft[key] ?? ""} maxLength={2000}
          disabled={!loaded || busy} onChange={e => { setMessage(""); setDraft({ ...draft, [key]: e.target.value }); }} />
      </label>)}
    </div>
    <button className="btn-secondary" disabled={!loaded || busy} type="button" onClick={() => void sync(true)}>保存项目记录</button>
    <span role="status"> {message}</span>
  </details>;
}

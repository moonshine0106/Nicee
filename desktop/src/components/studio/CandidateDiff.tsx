import { memo, useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Code, FileText, ShieldAlert } from "reicon-react";
import type { WorkflowCandidateDto, WorkflowCandidateDiffPageDto } from "../../shared/types";
import { pageEnd } from "../../state/nodeOutput";
import { NiceIcon } from "../ui/NiceIcon";
import { StudioNotice } from "../ui/StudioNotice";

export interface DiffState {
  page?: WorkflowCandidateDiffPageDto;
  text: string;
  loading: boolean;
  error?: string;
}

export function matchesCandidate(page: WorkflowCandidateDiffPageDto | WorkflowCandidateDto, candidate: WorkflowCandidateDto) {
  return page.candidate_id === candidate.candidate_id &&
    page.target_base_commit_sha === candidate.target_base_commit_sha &&
    page.candidate_head_sha === candidate.candidate_head_sha &&
    page.diff_sha256 === candidate.diff_sha256;
}

export function useCandidateDiff(missionHandle: string) {
  const [diffByCandidateId, setDiffByCandidateId] = useState<Record<string, DiffState>>({});
  // Object identity distinguishes overlapping requests even if a revision returns.
  const pending = useRef(new Map<string, { candidate: WorkflowCandidateDto }>());
  useLayoutEffect(() => {
    const requests = pending.current;
    return () => requests.clear();
  }, [missionHandle]);
  const loadCandidateDiff = useCallback(
    async (candidate: WorkflowCandidateDto, append: boolean) => {
      const id = candidate.candidate_id;
      const existing = diffByCandidateId[id];
      const active = pending.current.get(id);
      if (active && matchesCandidate(active.candidate, candidate)) return;
      let offset = 0;
      if (append) {
        if (!existing?.page || !matchesCandidate(existing.page, candidate) ||
            !existing.page.has_more || existing.page.next_offset == null) return;
        offset = existing.page.next_offset;
      }
      const request = { candidate };
      pending.current.set(id, request);
      const update = (value: DiffState) => {
        if (pending.current.get(id) === request) setDiffByCandidateId(cur => ({ ...cur, [id]: value }));
      };
      const prefix = append ? existing.text : "";
      update({ page: append ? existing.page : undefined, text: prefix, loading: true });
      try {
        const res = await window.niceDesktop.getWorkflowCandidateDiff({
          mission_handle: missionHandle,
          candidate_id: id,
          offset_chars: offset,
          limit_chars: 60_000,
        });
        const page = res.page;
        if (!res.ok || !page || !matchesCandidate(page, candidate) || page.offset_chars !== offset ||
          pageEnd(offset, page.diff_chunk, page) === null ||
          (append && page.total_chars !== existing.page?.total_chars)) {
          update({ text: "", loading: false, error: res.error?.message ?? "Diff 已变化或不可用，请重新加载。" });
          return;
        }
        update({ page, text: prefix + page.diff_chunk, loading: false });
      } catch {
        update({ text: "", loading: false, error: "读取失败，请检查工作区连接后重试。" });
      } finally {
        if (pending.current.get(id) === request) pending.current.delete(id);
      }
    },
    [missionHandle, diffByCandidateId],
  );
  return { diffByCandidateId, loadCandidateDiff };
}

// Preserve the exact patch text, including lines split between pages. Numbers are CSS gutters.
function patchLines(text: string) {
  // Use plain text for large patches so pagination cannot create an unbounded DOM.
  const lines = text.split("\n", 6001);
  if (lines.length > 6000) return null;
  let before = 0;
  let after = 0;
  let inHunk = false;
  return lines.map((line, index) => {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    let tone = "meta";
    let oldLine, newLine;
    if (hunk) {
      before = Number(hunk[1]);
      after = Number(hunk[2]);
      inHunk = true;
      tone = "hunk";
    } else if (line.startsWith("diff --git ")) {
      inHunk = false;
      tone = "file";
    } else if (inHunk && line.startsWith("+")) {
      newLine = after++;
      tone = "added";
    } else if (inHunk && line.startsWith("-")) {
      oldLine = before++;
      tone = "removed";
    } else if (inHunk && line.startsWith(" ")) {
      oldLine = before++;
      newLine = after++;
      tone = "context";
    }
    return { tone, oldLine, newLine, content: line + (index < lines.length - 1 ? "\n" : "") };
  });
}

const Patch = memo(function Patch({ text }: { text: string }) {
  const lines = patchLines(text);
  return lines ? lines.map(({ tone, oldLine, newLine, content }, index) => content && (
    <span key={index} className={`patch-line is-${tone}`} data-before={oldLine} data-after={newLine}>
      <code>{content}</code>
    </span>
  )) : text;
});

export function CandidateDiff({ candidate, state, onLoad }: {
  candidate: WorkflowCandidateDto;
  state?: DiffState;
  onLoad: (append: boolean) => void;
}) {
  const [wrap, setWrap] = useState(false);
  const page = state?.page && matchesCandidate(state.page, candidate) ? state.page : null;
  const viewport = useRef<HTMLPreElement>(null);
  const text = page ? state?.text : undefined;
  const sections = useMemo(() => text?.split(/(?=^diff --git )/m) ?? [], [text]);
  const headers = useMemo(() => new Map(sections.map((section, i) => [section.split("\n", 1)[0], i])), [sections]);
  function jump(index: number) {
    const box = viewport.current;
    const target = box?.children[index];
    if (!box || !target) return;
    box.scrollTop += target.getBoundingClientRect().top - box.getBoundingClientRect().top - 8;
    box.scrollLeft = 0;
    box.focus({ preventScroll: true });
  }
  const files = candidate.files_changed;
  const protectedPaths = new Set(candidate.protected_paths_touched);
  const loaded = page?.next_offset ?? page?.total_chars ?? 0;
  const stale = state?.page && !page && !state.loading;
  return (
    <section className="candidate-diff" aria-label="文件变更" data-wrap={wrap}>
      <header className="wf-source-head">
        <h4><NiceIcon icon={Code} />代码变更 <span>{files.length} 个文件</span></h4>
        <div className="wf-action-buttons">
          {page && <label><input type="checkbox" checked={wrap} onChange={e => setWrap(e.target.checked)} />自动换行</label>}
          <button type="button" className="btn-secondary" disabled={state?.loading} onClick={() => onLoad(false)}>
            {page ? "重新加载" : "加载 Diff"}
          </button>
        </div>
      </header>
      <div className="patch-layout">
        <ul className="patch-files" aria-label="变更文件">
          {files.map(file => {
            const locked = protectedPaths.has(file);
            const index = headers.get(`diff --git a/${file} b/${file}`);
            const label = <span>{file}{locked && <small>受保护</small>}</span>;
            return <li key={file} className={locked ? "text-warn" : ""}>
              <NiceIcon icon={locked ? ShieldAlert : FileText} />
              {index == null ? label : (
                <button type="button" title={`定位到 ${file}`} onClick={() => jump(index)}>{label}</button>
              )}
            </li>;
          })}
          {!files.length && <li>未记录变更文件</li>}
        </ul>
        <div className="patch-body">
          {text && (
            <pre className="wf-diff-box mono" aria-label="代码差异" ref={viewport} tabIndex={0}>
              {sections.map((section, index) => (
                <span className="patch-file" key={index}><Patch text={section} /></span>
              ))}
            </pre>
          )}
          {state?.loading ? <StudioNotice kind="loading" title="正在读取代码差异…" /> :
            state?.error || stale ? (
              <StudioNotice kind="error" title="无法显示代码差异" onRetry={() => onLoad(false)}>
                {state?.error || "候选版本已变化，请重新加载。"}
              </StudioNotice>
            ) : !page ? (
              <StudioNotice kind="empty" title="尚未加载 Diff">加载后可以逐行核对基线和候选提交之间的改动。</StudioNotice>
            ) : !state?.text ? <StudioNotice kind="empty" title="这两个提交之间没有可显示的差异" /> : null}
        </div>
      </div>
      {page && <footer>
        <span role="status">{page.has_more ? "部分 Diff" : "完整 Diff"} · 已加载 {loaded.toLocaleString()} / {page.total_chars.toLocaleString()} 字符</span>
        {page.has_more && <button type="button" className="btn-inline-link" disabled={state?.loading}
          onClick={() => onLoad(true)}>加载更多 Diff</button>}
      </footer>}
    </section>
  );
}

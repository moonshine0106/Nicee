import { SpeechEntry } from "./SpeechEntry";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ChevronDown } from "reicon-react";
import { NiceIcon } from "../ui/NiceIcon";
import { StudioNotice } from "../ui/StudioNotice";
import { modelSpeechRows } from "../../shared/modelSpeech";
import { compareDecimalSeq, type ModelSpeechChunk, type WorkflowNodeRunDto } from "../../shared/types";

export function ModelSpeechFeed({ workspace, mission, generation, running, revision, nodes, selected }: {
  selected?: string;
  workspace: string; generation: number; running: boolean;
  mission: string; revision: string; nodes: WorkflowNodeRunDto[];
}) {
  const refresh = useRef<() => void>(() => {});
  const [chunks, setChunks] = useState<ModelSpeechChunk[]>([]);
  const [status, setStatus] = useState<"loading" | "ok" | "error">("loading");
  useEffect(() => {
    let active = true, busy = false, dirty = false, cursor = "0";
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function load() {
      if (!active || busy) return;
      busy = true;
      try {
        do {
          dirty = false;
          const result = await window.niceDesktop.getModelSpeech(mission, cursor, generation);
          if (!active) return;
          const page = result.page;
          if (!result.ok || !page || compareDecimalSeq(page.cursor, cursor) < 0 ||
              ((page.has_more || page.chunks.length) && page.cursor === cursor)) throw new Error();
          cursor = page.cursor;
          if (page.chunks.length) setChunks(old => [...old, ...page.chunks]);
          if (page.has_more) dirty = true;
        } while (dirty);
        setStatus("ok");
      } catch { if (active) setStatus("error"); }
      finally { busy = false; }
    }
    refresh.current = () => {
      dirty = true;
      if (!busy && timer === undefined) timer = setTimeout(() => { timer = undefined; void load(); }, 60);
    };
    const wake = refresh.current;
    const unsubscribe = window.niceDesktop.onWorkflowEvent(event => {
      if (event.type === "workflow_worker_status" && event.connected) wake();
      if (event.type === "speech_available" && event.workspace_handle === workspace &&
          event.mission_handle === mission && event.owner_generation === generation &&
          compareDecimalSeq(event.cursor, cursor) > 0) wake();
    });
    window.addEventListener("focus", wake);
    return () => {
      active = false;
      unsubscribe();
      window.removeEventListener("focus", wake);
      clearTimeout(timer);
      refresh.current = () => {};
    };
  }, [workspace, mission, generation]);
  useEffect(() => { refresh.current(); }, [workspace, mission, generation, running, revision]);
  useEffect(() => {
    if (!running) return;
    // Notifications are lossy when the desktop event queue is busy.
    const timer = window.setInterval(() => {
      if (!document.hidden) refresh.current();
    }, 15000);
    return () => window.clearInterval(timer);
  }, [running]);

  const [onlySelected, setOnlySelected] = useState(false);
  const [speaker, setSpeaker] = useState("");
  const rows = useMemo(() => modelSpeechRows(chunks, nodes), [chunks, nodes]);
  const speakers = useMemo(() => new Map(rows.map(row => [row.nodeId, row.title])), [rows]);
  const filter = selected ? (onlySelected ? selected : "") : speaker;
  const visible = useMemo(() => filter ? rows.filter(row => row.nodeId === filter) : rows, [rows, filter]);
  // Parallel turns stay in first-speaker order. The newest text can be in an earlier row.
  const latest = visible.reduce<typeof visible[number] | undefined>(
    (last, row) => !last || row.lastIndex > last.lastIndex ? row : last, undefined);
  const feed = useRef<HTMLElement>(null);
  const [readingAt, setReadingAt] = useState<number | null>(null);
  const followLatest = useRef(true);
  const autoScroll = useRef<number | null>(null);
  function readHistory() {
    followLatest.current = false;
    setReadingAt(previous => previous ?? latest?.lastIndex ?? -1);
  }
  function revealLatest() {
    const el = feed.current;
    const item = el?.querySelector<HTMLElement>('[data-latest="true"]');
    if (!el || !item) return;
    const bottom = item.offsetTop + item.offsetHeight;
    if (bottom > el.scrollTop + el.clientHeight || bottom < el.scrollTop + Math.min(item.offsetHeight, 100)) {
      const before = el.scrollTop;
      el.scrollTop = Math.max(0, bottom - el.clientHeight);
      if (before !== el.scrollTop) autoScroll.current = el.scrollTop;
    }
  }
  function jumpToLatest() {
    followLatest.current = true;
    setReadingAt(null);
    revealLatest();
  }
  useLayoutEffect(jumpToLatest, [filter, selected === undefined]);
  useLayoutEffect(() => {
    if (followLatest.current) revealLatest();
  }, [visible]);

  return <>
    <div className="activity-head">
      <h2>{selected ? "协作动态" : "模型发言"}</h2>
      {readingAt !== null && <button type="button" className="btn-inline-link" onClick={jumpToLatest}>
        <NiceIcon icon={ChevronDown} />{latest && latest.lastIndex > readingAt ? "有新发言" : "回到最新"}
      </button>}
      {selected ? <button type="button" className="speech-filter" aria-pressed={onlySelected}
        onClick={() => setOnlySelected(value => !value)}>只看此节点</button>
        : speakers.size > 1 && <select className="nice-select speech-speakers" aria-label="筛选发言节点"
          value={speaker} onChange={event => setSpeaker(event.target.value)}>
          <option value="">全部节点</option>
          {Array.from(speakers, ([id, title]) => <option key={id} value={id}>{title}</option>)}
        </select>}
    </div>
    <section className="wf-run-events" aria-label="模型发言" ref={feed} onScroll={({ currentTarget }) => {
      const { scrollHeight, scrollTop, clientHeight } = currentTarget;
      if (autoScroll.current === scrollTop) {
        autoScroll.current = null;
        return;
      }
      autoScroll.current = null;
      if (scrollHeight - scrollTop - clientHeight < 24) {
        followLatest.current = true;
        setReadingAt(null);
      } else readHistory();
    }}>
      {visible.map(row => <SpeechEntry key={row.key} row={row} overview={!!selected}
        latest={row === latest} onRead={readHistory} />)}
      {status === "error" ? (
        <StudioNotice kind="error" title="模型发言暂时无法读取" onRetry={() => {
          setStatus("loading");
          refresh.current();
        }} />
      ) : status === "loading" ? <StudioNotice kind="loading" title="正在读取发言…" /> :
        !visible.length && <StudioNotice kind="empty" title={filter ? "此节点暂无发言" : "暂无模型发言"} />}
    </section>
  </>;
}

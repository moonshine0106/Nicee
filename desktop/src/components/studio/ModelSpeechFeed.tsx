import Markdown from "markdown-to-jsx/react";
import { memo, type ReactNode, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { StudioNotice } from "../ui/StudioNotice";
import { localSpeechTime, modelSpeechRows } from "../../shared/modelSpeech";
import type { ModelSpeechChunk, WorkflowNodeRunDto } from "../../shared/types";

// Model output is a transcript. Show link labels without navigating away or fetching images.
const speechOptions = {
  forceBlock: true,
  disableParsingRawHTML: true,
  disableAutoLink: true,
  optimizeForStreaming: true,
  overrides: {
    a: ({ children, href }: { children?: ReactNode; href?: string }) => <span title={href}>{children}</span>,
    img: ({ alt }: { alt?: string }) => <span>{alt || "图片"}</span>,
  },
};

const SpeechText = memo(function SpeechText({ text }: { text: string }) {
  return <div className="wf-speech-text"><Markdown options={speechOptions}>{text}</Markdown></div>;
});

export function ModelSpeechFeed({ mission, revision, nodes }: {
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
          const result = await window.niceDesktop.getModelSpeech(mission, cursor);
          if (!active) return;
          const page = result.page;
          if (!result.ok || !page || (page.has_more && page.cursor === cursor)) throw new Error();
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
    refresh.current();
    return () => { active = false; clearTimeout(timer); refresh.current = () => {}; };
  }, [mission]);
  useEffect(() => { refresh.current(); }, [revision]);

  const rows = useMemo(() => modelSpeechRows(chunks, nodes), [chunks, nodes]);
  const feed = useRef<HTMLElement>(null);
  const followLatest = useRef(true);
  useLayoutEffect(() => {
    const el = feed.current;
    if (el && followLatest.current) el.scrollTop = el.scrollHeight;
  }, [rows]);

  return <section className="wf-run-events" aria-label="模型发言" ref={feed} onScroll={({ currentTarget }) => {
    const { scrollHeight, scrollTop, clientHeight } = currentTarget;
    followLatest.current = scrollHeight - scrollTop - clientHeight < 24;
  }}>
    {rows.map(row => <article key={row.key} className="wf-speech-row">
      <header><strong className="mono">{row.model}</strong><time dateTime={row.ts}>{localSpeechTime(row.ts)}</time></header>
      <SpeechText text={row.text} />
    </article>)}
    {status === "error" ? (
      <StudioNotice kind="error" title="模型发言暂时无法读取" onRetry={() => {
        setStatus("loading");
        refresh.current();
      }} />
    ) : status === "loading" ? <StudioNotice kind="loading" title="正在读取发言…" /> :
      !rows.length && <StudioNotice kind="empty" title="暂无模型发言" />}
  </section>;
}

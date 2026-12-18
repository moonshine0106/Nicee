import Markdown from "markdown-to-jsx/react";
import { memo, type ReactNode, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { AlertTriangle, Check, ChevronDown, Copy, Layers } from "reicon-react";
import { localSpeechTime, type SpeechRow } from "../../shared/modelSpeech";
import type { WorkflowNodeKind } from "../../shared/types";
import { NiceIcon } from "../ui/NiceIcon";
import { NODE_KIND_ICON } from "./WorkflowCanvas";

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

export const SpeechText = memo(function SpeechText({ text }: { text: string }) {
  return <div className="wf-speech-text"><Markdown options={speechOptions}>{text}</Markdown></div>;
});

const SpeechTime = memo(function SpeechTime({ ts }: { ts: string }) {
  return <time dateTime={ts} title={localSpeechTime(ts)}>{localSpeechTime(ts, new Date())}</time>;
});

const previewHeight = 192;

function CopySpeech({ body }: { body: React.RefObject<HTMLDivElement | null> }) {
  const [result, setResult] = useState("");
  useEffect(() => {
    if (!result) return;
    const timer = window.setTimeout(() => setResult(""), 1800);
    return () => window.clearTimeout(timer);
  }, [result]);

  async function copy() {
    // Copy rendered text only, including the folded part. Never copy protocol data or link targets.
    const text = body.current?.innerText.trim();
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setResult("已复制");
    } catch {
      setResult("复制失败，请手动选择正文");
    }
  }
  const label = result || "复制完整发言";
  return <button type="button" className="speech-copy" aria-label={label} title={label} onClick={copy}>
    <NiceIcon icon={!result ? Copy : result === "已复制" ? Check : AlertTriangle} />
    <span role="status">{result}</span>
  </button>;
}

interface SpeechEntryProps {
  row: SpeechRow;
  overview: boolean;
  latest: boolean;
  onRead: () => void;
}

export function SpeechEntry({ row, overview, latest, onRead }: SpeechEntryProps) {
  const id = useId();
  const body = useRef<HTMLDivElement>(null);
  const [long, setLong] = useState(false);
  // Keep a live response open when its status changes while someone is reading it.
  const [expanded, setExpanded] = useState(row.running);
  const folded = overview && !row.running && !expanded && long;
  useLayoutEffect(() => {
    const content = body.current?.firstElementChild;
    if (!content || !overview || row.running) return;
    const measure = () => setLong(content.clientHeight > previewHeight + 32);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(content);
    return () => observer.disconnect();
  }, [overview, row.running]);

  const icon = row.kind && Object.hasOwn(NODE_KIND_ICON, row.kind)
    ? NODE_KIND_ICON[row.kind as WorkflowNodeKind] : Layers;
  return <article className="wf-speech-row" data-node={row.nodeId} data-running={row.running}
    data-latest={latest} data-kind={row.kind}>
    <NiceIcon className="speech-avatar" icon={icon} />
    <header>
      <span className="speaker-node">{row.title}{row.attempt && row.attempt > 1 ? " · 第 " + row.attempt + " 轮" : ""}</span>
      <strong className="mono">{row.model}</strong>
      {row.running && <span className="speech-live" aria-label="节点运行中" role="img" title="节点运行中">
        <i /><i /><i /><i />
      </span>}
      <SpeechTime ts={row.ts} />
      <CopySpeech body={body} />
    </header>
    <div className="speech-body" id={id} ref={body} style={{ maxHeight: folded ? previewHeight : undefined }}
      data-folded={folded}>
      <SpeechText text={row.text} />
    </div>
    {overview && !row.running && long && <button type="button" className="speech-expand"
      aria-controls={id} aria-expanded={!folded} onClick={() => {
        if (folded) onRead();
        setExpanded(folded);
      }}>
      {folded ? "展开全文" : "收起"}<NiceIcon icon={ChevronDown} />
    </button>}
  </article>;
}

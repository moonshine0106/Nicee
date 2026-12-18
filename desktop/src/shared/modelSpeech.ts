import type { ModelSpeechChunk, WorkflowNodeRunDto } from "./types";

type Speaker = Pick<WorkflowNodeRunDto, "node_id" | "native_model" | "attempt_no" | "started_at" | "ended_at">
  & Partial<Pick<WorkflowNodeRunDto, "status" | "title" | "kind">>;
export interface SpeechRow {
  key: string;
  nodeId: string;
  attempt?: number;
  title: string;
  kind?: string;
  running: boolean;
  lastIndex: number;
  model: string;
  ts: string;
  text: string;
}

// Only public, model-authored display fields of Nice's structured replies. Never stringify the envelope.
function replyLabel(value: unknown): string {
  if (!value || typeof value !== "object" || Array.isArray(value)) return "";
  const row = value as Record<string, unknown>;
  for (const field of ["summary", "verdict"]) {
    const s = row[field];
    if (typeof s === "string" && s.trim() && !/^[{[]/.test(s.trim())) return s;
  }
  return "";
}

function jsonEnd(text: string, start: number): number {
  let depth = 0, quoted = false;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (quoted && ch === "\\") { i++; continue; }
    if (ch === '"') { quoted = !quoted; continue; }
    if (quoted) continue;
    if (ch === "{" || ch === "[") depth++;
    if ((ch === "}" || ch === "]") && --depth === 0) return i + 1;
  }
  return -1;
}

export function readableSpeech(text: string): string {
  // Keep surrounding prose. Incomplete JSON stays hidden while later chunks arrive.
  const start = /```json\b\s*|\{(?=\s*(?:"|\}|$))|\[(?=\s*(?:[{"\[]|\]|$))/gi;
  const parts: string[] = [];
  let pos = 0, match: RegExpExecArray | null;
  while ((match = start.exec(text))) {
    parts.push(text.slice(pos, match.index));
    const fenced = match[0].startsWith("```");
    const open = fenced ? start.lastIndex : match.index;
    if (fenced && text[open] !== "{" && text[open] !== "[") {
      const close = text.indexOf("```", open);
      if (close < 0) return parts.join("").trim();
      pos = start.lastIndex = close + 3;
      continue;
    }
    const end = jsonEnd(text, open);
    if (end < 0) return parts.join("").trim();
    try { parts.push(replyLabel(JSON.parse(text.slice(open, end)))); } catch { /* malformed envelope */ }
    pos = start.lastIndex = end;
    if (fenced) {
      const close = text.indexOf("```", end);
      if (close < 0) return parts.join("").trim();
      pos = start.lastIndex = close + 3;
    }
  }
  return (parts.join("") + text.slice(pos)).trim();
}

export function modelSpeechRows(chunks: ModelSpeechChunk[], nodes: Speaker[]): SpeechRow[] {
  const byNode = new Map<string, Speaker[]>();
  for (const n of nodes) {
    const ns = byNode.get(n.node_id) ?? [];
    ns.push(n); byNode.set(n.node_id, ns);
  }
  const turns = new Map<string, SpeechRow>();
  for (const [index, chunk] of chunks.entries()) {
    if (!chunk.node_id || typeof chunk.text !== "string") continue;
    const ns = byNode.get(chunk.node_id) ?? [];
    // Older events stored only text and node ID. Never assume a retry used the latest model.
    const at = Date.parse(chunk.ts);
    const matches = chunk.attempt_no != null ? ns.filter(n => n.attempt_no === chunk.attempt_no)
      : ns.filter(n => n.started_at && Date.parse(n.started_at) <= at && (!n.ended_at || at <= Date.parse(n.ended_at)));
    const run = matches.length === 1 ? matches[0] : ns.length === 1 && chunk.attempt_no == null ? ns[0] : undefined;
    const model = chunk.native_model || run?.native_model;
    const key = JSON.stringify([chunk.node_id, chunk.attempt_no ?? run?.attempt_no ?? chunk.seq, model]);
    const row = turns.get(key);
    if (row) {
      row.text += chunk.text;
      row.lastIndex = index;
    } else {
      const running = matches.length === 1 && run?.status === "running" && !run.ended_at
        && (!run.native_model || run.native_model === model)
        && !ns.some(n => n.attempt_no > run.attempt_no);
      turns.set(key, { key, nodeId: chunk.node_id, attempt: chunk.attempt_no ?? run?.attempt_no,
        title: run?.title || ns[0]?.title || chunk.node_id, kind: run?.kind || ns[0]?.kind,
        running, lastIndex: index, model: model || "未知模型", ts: chunk.ts, text: chunk.text });
    }
  }
  return Array.from(turns.values(), row => ({ ...row, text: readableSpeech(row.text) })).filter(row => row.text);
}

export function localSpeechTime(ts: string, today?: Date): string {
  const date = new Date(ts);
  if (Number.isNaN(date.valueOf())) return "时间未知";
  const clock = { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" } as const;
  return date.toDateString() === today?.toDateString() ? date.toLocaleTimeString(undefined, clock)
    : date.toLocaleString(undefined, { year: "numeric", month: "2-digit", day: "2-digit", ...clock });
}

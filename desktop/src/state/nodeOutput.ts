import type { NiceDesktopApi, WorkflowNodeRunDto } from "../shared/types";

type NodeAttempt = Pick<WorkflowNodeRunDto, "mission_id" | "node_id" | "attempt_no">;

export function nodeOutputKey(run: NodeAttempt): string {
  return JSON.stringify([run.mission_id, run.node_id, run.attempt_no]);
}

// Offsets are Go rune counts. Iterate by code point without allocating an array.
export function pageEnd(offset: number, text: string, page: { total_chars: number; next_offset: number | null; has_more: boolean }) {
  const { total_chars: total, has_more: more, next_offset: next } = page;
  if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(total) ||
      offset > total || typeof text !== "string") return null;
  let end = offset;
  for (const _ of text) end++;
  if (end > total || more !== (end < total) ||
      (more ? end === offset || next !== end : next !== null)) return null;
  return end;
}

export async function readNodeOutput(
  getPage: NiceDesktopApi["getWorkflowNodeOutput"],
  missionHandle: string,
  run: NodeAttempt,
): Promise<string> {
  const chunks: string[] = [];
  let offset = 0;
  let total: number | undefined;
  for (let page = 0; page < 256; page++) {
    const { ok, chunk, error } = await getPage({
      mission_handle: missionHandle,
      node_id: run.node_id,
      attempt_no: run.attempt_no,
      offset,
      limit: 120_000,
    });
    if (!ok || !chunk) throw new Error(error?.message ?? "加载完整输出失败");
    const end = pageEnd(offset, chunk.output_text, chunk);
    total ??= chunk.total_chars;
    if (chunk.mission_id !== run.mission_id || chunk.node_id !== run.node_id ||
        chunk.attempt_no !== run.attempt_no || chunk.offset !== offset ||
        chunk.total_chars !== total || end === null) {
      throw new Error("节点输出与当前执行记录或分页位置不符，请重试。");
    }
    chunks.push(chunk.output_text);
    if (!chunk.has_more) return chunks.join("");
    offset = end;
  }
  throw new Error("节点输出超过分页上限，无法加载完整正文。");
}

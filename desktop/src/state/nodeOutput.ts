import type { NiceDesktopApi, WorkflowNodeRunDto } from "../shared/types";

type NodeAttempt = Pick<WorkflowNodeRunDto, "mission_id" | "node_id" | "attempt_no">;

export function nodeOutputKey(run: NodeAttempt): string {
  return JSON.stringify([run.mission_id, run.node_id, run.attempt_no]);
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
    // Python slices by Unicode code point, not UTF-16 code unit.
    const end = offset + Array.from(chunk.output_text).length;
    total ??= chunk.total_chars;
    if (chunk.mission_id !== run.mission_id || chunk.node_id !== run.node_id ||
        chunk.attempt_no !== run.attempt_no || chunk.offset !== offset ||
        !Number.isSafeInteger(total) || chunk.total_chars !== total || end > total ||
        chunk.has_more !== (end < total) || chunk.next_offset !== (chunk.has_more ? end : null) ||
        (chunk.has_more && end === offset)) {
      throw new Error("节点输出与当前执行记录或分页位置不符，请重试。");
    }
    chunks.push(chunk.output_text);
    if (!chunk.has_more) return chunks.join("");
    offset = end;
  }
  throw new Error("节点输出超过分页上限，无法加载完整正文。");
}

import { useLayoutEffect, useRef, useState } from "react";
import type {
  IterationChoice, MissionDetailDto, MissionSummaryDto, WorkflowCandidateDto, WorkflowRunDetailDto,
} from "../../shared/types";
import { canContinueComparedVersion } from "../../shared/versionComparison";

type History = { summary: MissionSummaryDto; run: WorkflowRunDetailDto };
type Source = { candidate: WorkflowCandidateDto; history?: History };

// MissionStudio keys this hook's view by workspace, mission handle and generation.
export function useRunIteration(
  summary: MissionSummaryDto, run: WorkflowRunDetailDto, effectiveBusy: boolean, hasInflightMerge: boolean,
  onDetail?: (detail: MissionDetailDto, continueFromView?: string) => void,
) {
  const [source, setSource] = useState<Source | null>(null);
  const [wish, setText] = useState("");
  const [target, setTarget] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);
  const pending = useRef(false);
  const mounted = useRef(false);
  useLayoutEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  const busy = effectiveBusy || sending;
  const history = source?.history;
  const candidate = source?.candidate ?? null;
  const targets = run.change_targets ?? [];
  const selectedTarget = targets.includes(target) ? target : targets[0];
  const completed = run.status === "completed";
  const allowed = (completed || run.status === "paused_for_human") && !hasInflightMerge;

  function setWish(text: string) {
    setText(text);
    setError("");
  }

  function choose(next: WorkflowCandidateDto | null, origin?: History) {
    if (busy || pending.current) return;
    setSource(next ? { candidate: next, history: origin } : null);
    setError("");
    requestAnimationFrame(() => {
      inputRef.current?.focus({ preventScroll: true });
      inputRef.current?.closest("form")?.scrollIntoView({ block: "center" });
    });
  }

  function startCompared(next: WorkflowCandidateDto, parent: MissionSummaryDto, parentRun: WorkflowRunDetailDto) {
    if (!canContinueComparedVersion(parentRun, next)) return;
    choose(next, parent.mission_id === summary.mission_id ? undefined : { summary: parent, run: parentRun });
  }

  async function send(kind: "queue" | "wish", choice?: IterationChoice) {
    const queue = kind === "queue";
    const text = wish.trim();
    if (busy || pending.current || (!queue && !text)) return;
    // Guard both buttons before React has committed their disabled state.
    pending.current = true;
    setSending(true);
    setError("");
    try {
      const parent = choice && history ? history.summary : summary;
      const result = queue ? await window.niceDesktop.advanceQueue(summary.mission_handle)
        : await window.niceDesktop.submitWish(parent.mission_handle, parent.owner_generation, text,
          choice ? null : selectedTarget, choice);
      if (!mounted.current) return;
      if (!result.ok || !result.mission) {
        setError(result.error?.message || (queue ? "队列状态有变化，请刷新任务。" : "提交失败，请刷新后重试。"));
        return;
      }
      if (!queue) setText("");
      const fromHistory = parent !== summary && result.mission.workflow_run?.parent_mission_id === parent.mission_id;
      onDetail?.(result.mission, fromHistory ? summary.mission_handle : undefined);
    } catch {
      if (mounted.current) setError(queue ? "无法连接队列，请刷新任务。" : "工作区连接中断，请刷新后核对任务。");
    } finally {
      pending.current = false;
      if (mounted.current) setSending(false);
    }
  }

  const submit = (choice?: IterationChoice) => send("wish", choice);
  const form = { wish, setWish, inputRef, error, busy, submit };
  return {
    ...form, sending, targets, selectedTarget, setTarget, advanceQueue: () => send("queue"),
    history, cancelHistory: () => choose(null), startCompared,
    start: allowed ? (next: WorkflowCandidateDto | null) => choose(next) : undefined,
    panelKey: JSON.stringify([history?.summary.mission_handle, candidate?.candidate_id, candidate?.candidate_head_sha]),
    panel: history || (allowed && (completed || candidate)) ? {
      ...form, summary: history?.summary ?? summary, run: history?.run ?? run, source: candidate,
      onSource: (next: WorkflowCandidateDto | null) => choose(next, history),
    } : null,
  };
}

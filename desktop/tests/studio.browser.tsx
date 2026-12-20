import { ModelSpeechFeed } from "../src/components/studio/ModelSpeechFeed";
import { useRunIteration } from "../src/components/studio/useRunIteration";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import { TopBar } from "../src/components/TopBar";
import { useWorkflowActions } from "../src/components/studio/useWorkflowActions";
import { createInitialMissionState } from "../src/state/missionState";
import requests from "./requests.json";

function check(ok: unknown, name: string) {
  if (!ok) throw new Error(name);
}
const root = createRoot(document.getElementById("root")!);
const render = element => flushSync(() => root.render(element));
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
const workspace = { workspace_handle: "sample", repo_label: "repo", target_branch: "main" };
let policy = "signed";
const merges = [];
const request = requests.confirmWorkflowCandidateMerge;
window.mygo.call = async (channel, method, args) => {
  check(channel === "Host.Call", "wrong host");
  if (method === "selectWorkspaceDialog") return { workspace };
  if (method === "getProjectPolicy") return { ok: true, policy: { policy_id: policy, gate_kind: "web" } };
  if (method === "confirmWorkflowCandidateMerge") {
    merges.push(args[0]);
    return { ok: true, cancelled: true };
  }
  throw new Error(method);
};

let actions, applied = false;
function Screen({ studio }) {
  actions = useWorkflowActions(request, false, [], () => { applied = true; });
  return <TopBar studio={studio} onBindWorkspace={() => {}} onOpenModels={() => {}} />;
}

async function run() {
  const studio = createInitialMissionState();
  render(<Screen studio={studio} />);
  await tick();
  const button = document.querySelector<HTMLButtonElement>("header .nice-project-button");
  check(button?.hidden, "missing project control before binding");
  await window.niceDesktop.selectWorkspaceDialog();
  render(<Screen studio={{ ...studio, workspace }} />);
  await tick();
  check(!button.hidden && !button.disabled && button.isConnected, "project control after binding");
  check(document.querySelectorAll("header .nice-project-button").length === 1, "duplicate control");
  policy = "replaced";
  const reply = await window.niceDesktop.launchMission({ workspace_handle: "sample", gate_kind: "web" });
  check(reply.error?.code === "PROJECT_POLICY_CHANGED", "changed policy must block launch");

  const candidate = { candidate_id: request.candidate_id, pending_merge_confirmation: {
    ...request, human_confirmed_native_dialog: true, unexpected: "exclude",
  } };
  const first = actions.handleConfirmCandidateMerge(candidate);
  const second = actions.handleConfirmCandidateMerge(candidate);
  check(!(await first) && !(await second), "cancelled merge");
  check(!applied, "cancelled merge applied");
  check(merges.length === 1, "double click");
  const ordered = value => JSON.stringify(value, Object.keys(value).sort());
  check(ordered(merges[0]) === ordered(request), "unexpected merge payload");
  render(null);
  await checkIteration();
  await checkSpeech();
}

async function checkIteration() {
  const current = { mission_id: "current", mission_handle: "here", owner_generation: 3 };
  const parent = { mission_id: "parent", mission_handle: "then", owner_generation: 8 };
  const candidate = { candidate_id: "one", candidate_head_sha: "sha", status: "active", merge_authorizations: [] };
  const other = { ...candidate, candidate_id: "two" };
  const history = { status: "completed", candidates: [candidate, other] };
  const choice = { source: { candidate_id: "two", candidate_head_sha: "sha" }, token: "preview", route: "auto", policies: {} };
  const calls = [], details = [];
  let pending, iteration;
  window.mygo.call = async (channel, method, args) => {
    check(channel === "Host.Call", "wrong iteration channel");
    calls.push([method, ...args]);
    return pending.promise;
  };
  function View({ run, locked = false }) {
    iteration = useRunIteration(current, run, false, locked, (...args) => details.push(args));
    return <input ref={iteration.inputRef} />;
  }
  async function settle(reply) {
    pending.resolve(reply);
    await tick();
    for (let n = 0; n < 10 && iteration.sending; n++) await tick();
    check(!iteration.sending, "request did not finish");
  }
  render(<View run={history} locked />);
  check(!iteration.start && !iteration.panel, "merge in progress allows local iteration");
  const locked = { ...history, candidates: [{ ...candidate, merge_authorizations: [{ status: "ref_landed" }] }] };
  flushSync(() => iteration.startCompared(candidate, parent, locked));
  check(!iteration.history, "merge in progress allows history iteration");
  render(<View run={history} />);
  flushSync(() => iteration.startCompared(candidate, parent, history));
  flushSync(() => iteration.panel.onSource(other));
  check(iteration.panel.summary === parent && iteration.panel.source === other, "history selection lost");
  flushSync(() => iteration.setWish("  refine  "));
  pending = Promise.withResolvers();
  flushSync(() => { void iteration.submit(choice); void iteration.submit(choice); });
  check(iteration.busy && calls.length === 1, "duplicate submission");
  check(JSON.stringify(calls[0]) === JSON.stringify(["submitWish", "then", 8, "refine", null, choice]), "history request");
  await settle({ ok: false, error: { message: "retry" } });
  check(iteration.error === "retry" && iteration.wish === "  refine  " && !details.length, "failed input lost");
  pending = Promise.withResolvers();
  flushSync(() => { void iteration.submit(choice); });
  await settle({ ok: true, mission: { workflow_run: { parent_mission_id: "parent" } } });
  check(!iteration.wish && !iteration.error && details[0]?.[1] === "here", "history follow");
  flushSync(() => iteration.cancelHistory());
  check(!iteration.history && iteration.panel.summary === current && !iteration.panel.source, "cancel history");

  const run = { status: "running", change_targets: ["a", "b"] };
  render(<View run={run} />);
  flushSync(() => { iteration.setTarget("b"); iteration.setWish("update"); });
  check(iteration.selectedTarget === "b", "target selection");
  render(<View run={{ ...run, change_targets: ["a"] }} />);
  pending = Promise.withResolvers();
  flushSync(() => { void iteration.submit(); });
  check(JSON.stringify(calls.at(-1)) === JSON.stringify(["submitWish", "here", 3, "update", "a"]), "target fallback");
  await settle({ ok: true, mission: {} });
  check(!iteration.wish && details.length === 2 && !details[1][1], "local update");

  render(<View run={{ status: "queued" }} />);
  pending = Promise.withResolvers();
  flushSync(() => { void iteration.advanceQueue(); void iteration.advanceQueue(); });
  check(calls.length === 4 && calls.at(-1)[0] === "advanceQueue" && calls.at(-1)[1] === "here", "duplicate queue advance");
  render(null);
  pending.resolve({ ok: true, mission: {} });
  await tick();
  check(details.length === 2, "late reply crossed views");
}

async function checkSpeech() {
  let dispatch, end = 200;
  const pages = [];
  const wait = () => new Promise(resolve => setTimeout(resolve, 130));
  window.mygo.on = (_, handler) => { dispatch = handler; };
  window.mygo.call = async (channel, method, [mission, cursor, generation]) => {
    check(channel === "Host.Call" && method === "getModelSpeech" && mission === "m" && generation === 3, "speech scope");
    pages.push(cursor);
    const next = Math.min(Number(cursor) + 32, end);
    const chunks = Array.from({ length: next - Number(cursor) }, (_, i) => {
      const seq = String(Number(cursor) + 1 + i);
      return { node_id: "n", attempt_no: 1, native_model: "mock", seq, ts: "2026-12-20T10:00:00Z", text: "part" + seq + " " };
    });
    return { ok: true, page: { cursor: String(next), chunks, has_more: next < end } };
  };
  const feed = running => <ModelSpeechFeed workspace="ws" mission="m" generation={3} running={running}
    revision="unchanged" nodes={[{ node_id: "n", kind: "plan", status: "running", attempt_no: 1 }]} />;
  render(feed(true));
  await wait();
  check(pages.length === 7 && pages.at(-1) === "192", "speech did not read 200");
  const hint = { type: "speech_available", workspace_handle: "ws", mission_handle: "m", owner_generation: 3, cursor: "201" };
  end = 201;
  for (const change of [{ workspace_handle: "other" }, { owner_generation: 2 }, { mission_handle: "other" }, { cursor: "1" }]) {
    dispatch({ ...hint, ...change });
  }
  await wait();
  check(pages.length === 7, "stale speech hint");
  dispatch(hint);
  dispatch(hint);
  await wait();
  check(pages.length === 8 && pages.at(-1) === "200", "uncoalesced speech hints");
  check(document.querySelector(".wf-speech-text")?.textContent.split("part201").length === 2, "missing or duplicate part 201");
  end = 202;
  window.dispatchEvent(new Event("focus"));
  await wait();
  check(pages.at(-1) === "201", "focus did not recover a dropped hint");
  end = 203;
  dispatch({ type: "workflow_worker_status", connected: true });
  await wait();
  check(pages.at(-1) === "202", "worker reconnect did not catch up");
  end = 204;
  render(feed(false));
  await wait();
  check(pages.at(-1) === "203" && document.querySelector(".wf-speech-text")?.textContent.includes("part204"), "final speech lost");
  render(null);
  const count = pages.length;
  dispatch({ ...hint, cursor: "205" });
  await wait();
  check(pages.length === count, "speech listener leaked after unmount");
}

document.addEventListener("DOMContentLoaded", () => {
  run().then(() => { document.body.textContent = "studio-ok"; })
    .catch(error => { document.body.textContent = String(error); });
});

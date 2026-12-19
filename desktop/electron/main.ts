import { app, BrowserWindow, dialog, ipcMain, nativeTheme, Notification, protocol, shell } from "electron";
import fs from "node:fs";
import { missionNotice } from "./missionNotice";
import { checkWebPreview, openWebPreview, type WebAccess } from "./webPreview";
import path from "node:path";
import type {
  AppMeta,
  ThemePreference,
  AuthorizeCandidateProtectedPathsRequest,
  BoundWorkspaceInfo,
  ConfirmCandidateMergeRequest,
  ConfirmWorkflowCheckpointRequest,
  GenerateWorkflowDagResult,
  LaunchMissionRequest,
  IterationPreview,
  FileChanges,
  ProjectBill,
  VersionRef,
  MissionActionResult,
  MissionDetailDto,
  MissionPreset,
  MissionRecoveryRequest,
  MissionSummaryDto,
  ModelSpeechPage,
  ModelDiscoveryDto,
  PreviewWorkflowRouteRequest,
  PreviewWorkflowRouteResult,
  ProjectPolicyDto,
  ProjectPolicyResult,
  RecoverWorkflowWriteNodeRequest,
  ResolveApprovalRequest,
  ResumeWorkflowQuotaNodeRequest,
  RevokeProjectPolicyRequest,
  SavePresetRequest,
  SelectWorkspaceOutcome,
  SignProjectPolicyRequest,
  WorkflowCandidateDiffPageDto,
  WorkflowEvent,
  WorkflowNodeOutputChunkDto,
  WorkflowNodeOutputResult,
  WorkflowRoutePreviewDto,
} from "../src/shared/types";
import { isValidOpaqueHandle, isValidSafeInt } from "../src/shared/types";
import { WORKFLOW_NODE_ID_RE } from "../src/shared/workflowGraph";
import { validIteration } from "../src/shared/iteration";
import {
  APP_ORIGIN,
  APP_SCHEME,
  buildDevCsp,
  executeNativeProjectPolicySignGate,
  executeTwoStageApprovalGate,
  isTrustedNavigationUrl,
  MissionPresetStore,
  PRODUCTION_CSP,
  resolveSafeDistFile,
  validateIpcSender,
  validateLaunchMissionRequest,
  validateRevokeProjectPolicyRequest,
  validateRoutePreviewRequest,
  WorkflowStateRegistry,
} from "./security";
import {
  resolveTrustedPythonExecutable,
  StdioWorkflowClient,
  WorkflowEventBatcher,
  type WorkflowClientLike,
  type WorkflowRpcResponse,
} from "./workflowClient";

protocol.registerSchemesAsPrivileged([
  {
    scheme: APP_SCHEME,
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: false,
      corsEnabled: false,
    },
  },
]);

const DESKTOP_ROOT = path.resolve(__dirname, "..", "..");
const REPO_ROOT = app.isPackaged ? path.join(process.resourcesPath, "backend") : path.resolve(DESKTOP_ROOT, "..");
const DIST_DIR = path.join(DESKTOP_ROOT, "dist");
const PRELOAD_PATH = path.join(__dirname, "preload.js");
const JOB_LAUNCHER_PATH = path.join(REPO_ROOT, "nice", "runtime", "job_launcher.py");

function resolveAppIconPath(preferPng = false): string | undefined {
  const candidates =
    process.platform === "win32" && !preferPng
      ? [
          path.join(DESKTOP_ROOT, "build", "icon.ico"),
          path.join(DESKTOP_ROOT, "build", "icon.png"),
          path.join(DIST_DIR, "icon.png"),
        ]
      : [
          path.join(DESKTOP_ROOT, "build", "icon.png"),
          path.join(DIST_DIR, "icon.png"),
          path.join(DESKTOP_ROOT, "build", "icon.ico"),
        ];
  return candidates.find((candidate) => fs.existsSync(candidate));
}

function parseUnsafeTestDbArg(argv: string[]): string | null {
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--unsafe-test-db" && i + 1 < argv.length) {
      return argv[i + 1];
    }
    if (arg.startsWith("--unsafe-test-db=")) {
      return arg.slice("--unsafe-test-db=".length);
    }
  }
  return process.env.NICE_DESKTOP_UNSAFE_TEST_DB || null;
}

function resolveExplicitDevUrl(): string | null {
  const raw = process.env.NICE_DESKTOP_DEV_URL;
  if (!raw) {
    return null;
  }
  const explicitDevMode =
    !app.isPackaged &&
    (process.env.NICE_DESKTOP_MODE === "dev" || process.argv.includes("--dev"));
  if (!explicitDevMode) {
    return null;
  }
  try {
    const parsed = new URL(raw);
    const isLoopback =
      parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost" || parsed.hostname === "[::1]";
    if (parsed.protocol !== "http:" || !isLoopback || parsed.username || parsed.password) {
      throw new Error("Untrusted dev URL");
    }
    return `${parsed.origin}/`;
  } catch {
    throw new Error("Invalid NICE_DESKTOP_DEV_URL: only http loopback URLs in explicit dev mode are allowed.");
  }
}

const devUrl = resolveExplicitDevUrl();
const trustedOrigin = devUrl ?? APP_ORIGIN;

let mainWindow: BrowserWindow | null = null;
let trustedPythonExe: string | null = null;
let presetStore: MissionPresetStore | null = null;
const workflowRegistry = new WorkflowStateRegistry();
let workflowClient: WorkflowClientLike | null = null;

function requireAuthorizedSender(event: Electron.IpcMainInvokeEvent): void {
  const ok = validateIpcSender(
    event,
    mainWindow,
    (sender) => BrowserWindow.fromWebContents(sender as Electron.WebContents),
    trustedOrigin,
  );
  if (!ok) {
    throw new Error("UNAUTHORIZED_IPC");
  }
}

const lastNotice = new Map<string, string>();
function notifyMission(detail: MissionDetailDto) {
  const id = detail.summary.mission_handle;
  const notice = missionNotice(detail);
  if (!notice) { lastNotice.delete(id); return; }
  if (lastNotice.get(id) === notice.key) return;
  lastNotice.set(id, notice.key);
  if (!mainWindow || mainWindow.isDestroyed() || mainWindow.isFocused() ||
      process.env.NICE_DESKTOP_SMOKE_TEST === "1" || !Notification.isSupported()) return;
  const notification = new Notification({ title: "Nice Studio · " + notice.title,
    body: detail.summary.goal.split("\n")[0].slice(0, 80) });
  notification.on("click", () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
    mainWindow.webContents.send("nice:notice-open", detail.summary.workspace_handle, id);
  });
  notification.show();
}

function sendWorkflowEventToRenderer(ev: WorkflowEvent): void {
  let normalized: WorkflowEvent = ev;
  if (ev.type === "mission_state_changed") {
    const detail = workflowRegistry.registerMissionDetail(ev.detail);
    if (!detail) return;
    normalized = { type: "mission_state_changed", detail };
    notifyMission(detail);
  } else if (ev.type === "approval_requested") {
    const approval = workflowRegistry.registerApprovalPrompt(ev.approval);
    if (!approval) return;
    normalized = { type: "approval_requested", approval };
  } else if (ev.type === "mission_events_batch") {
    const resolvedHandle = workflowRegistry.resolveMissionHandleById(ev.mission_handle) ?? ev.mission_handle;
    normalized = {
      type: "mission_events_batch",
      mission_handle: resolvedHandle,
      events: ev.events.map((item) => ({ ...item, mission_handle: resolvedHandle })),
    };
  }
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  mainWindow.webContents.send("nice:workflow-event", normalized);
}

function createSmokeFallbackWorkflowClient(emit: (ev: WorkflowEvent) => void): WorkflowClientLike {
  let closed = false;
  let seqCounter = 0;
  let missionCounter = 0;
  const missions = new Map<string, MissionDetailDto>();
  const batcher = new WorkflowEventBatcher(emit, 50);

  return {
    get isClosed() {
      return closed;
    },
    async request<T>(method: string, params: Record<string, unknown>): Promise<WorkflowRpcResponse<T>> {
      if (closed) {
        return { id: 0, ok: false, error: { code: "BRIDGE_CLOSED", message: "Smoke workflow client closed." } };
      }
      if (method === "bind_workspace") {
        const repoPath = String(params.repo_path || "");
        const label = path.basename(repoPath) || "smoke-repo";
        const info: Omit<BoundWorkspaceInfo, "workspace_handle"> = {
          repo_label: label,
          repo_common_dir_sha256: "a".repeat(64),
          target_branch: "main",
          head_sha: "1".repeat(40),
          working_tree_clean: true,
          git_isolation_ok: true,
          warnings: [],
          models_catalog: [
            { provider: "antigravity", native_model: "gemini-4-neon", supported_reasoning_levels: ["medium", "high", "xhigh"], available: true },
            { provider: "antigravity", native_model: "gemini-4-hydrogen", supported_reasoning_levels: ["low", "medium", "high"], available: true },
            { provider: "codex", native_model: "gpt-6.2-sol", supported_reasoning_levels: ["medium", "high"], available: true },
          ],
        };
        return { id: 1, ok: true, result: info as unknown as T };
      }
      if (method === "start_mission") {
        const mid = `msn_smoke_${++missionCounter}`;
        const stageModels = params.stage_models as LaunchMissionRequest["stage_models"];
        const now = new Date().toISOString();
        const detail: MissionDetailDto = {
          summary: {
            mission_handle: "",
            mission_id: mid,
            workspace_handle: "w_1",
            goal: String(params.goal || ""),
            status: "paused_for_human",
            current_stage: "plan_review",
            owner_generation: 1,
            pause_reason: "PLAN_CHECKPOINT_AWAITING_HUMAN",
            target_branch: "main",
            created_at: now,
            updated_at: now,
            workflow_is_dag: true,
          },
          events: [
            {
              seq: String(++seqCounter),
              mission_handle: mid,
              stage_id: "plan",
              provider: stageModels.plan.provider,
              native_model: stageModels.plan.native_model,
              kind: "workflow_node_completed",
              summary: "Plan finalized",
              ts: now,
            },
          ],
          pending_approval: null,
          workflow_run: null,
        };
        missions.set(mid, detail);
        return { id: 1, ok: true, result: detail as unknown as T };
      }
      if (method === "list_missions") {
        return { id: 1, ok: true, result: { missions: Array.from(missions.values()).map((d) => d.summary) } as unknown as T };
      }
      if (method === "get_mission_detail") {
        const mid = String(params.mission_id || "");
        const detail = missions.get(mid);
        return detail
          ? { id: 1, ok: true, result: detail as unknown as T }
          : { id: 1, ok: false, error: { code: "UNKNOWN_HANDLE", message: "Mission not found." } };
      }
      return { id: 1, ok: true, result: {} as T };
    },
    async shutdown() {
      closed = true;
      batcher.dispose();
      return { clean: true, exitCode: 0 };
    },
  };
}

function ensureWorkflowClient(): WorkflowClientLike | null {
  if (workflowClient && !workflowClient.isClosed) {
    return workflowClient;
  }
  const unsafeTestDb = parseUnsafeTestDbArg(process.argv.slice(1));
  const smokeMode = process.env.NICE_DESKTOP_SMOKE_TEST === "1";
  const smokeMockMode = !app.isPackaged && smokeMode && process.env.NICE_DESKTOP_SMOKE_M2 === "1";

  if (fs.existsSync(JOB_LAUNCHER_PATH) && trustedPythonExe) {
    workflowClient = new StdioWorkflowClient({
      pythonExecutable: trustedPythonExe,
      launcherScriptPath: JOB_LAUNCHER_PATH,
      repoRoot: REPO_ROOT,
      isPackaged: app.isPackaged,
      unsafeTestDb,
      smokeMode,
      smokeMockMode,
      argv: process.argv.slice(1),
      onWorkflowEvent: sendWorkflowEventToRenderer,
      checkWeb: checkWebPreview,
    });
    return workflowClient;
  }

  if (!app.isPackaged && smokeMode) {
    workflowClient = createSmokeFallbackWorkflowClient(sendWorkflowEventToRenderer);
    return workflowClient;
  }
  return null;
}

async function confirmNativeDialogMessageBox(opts: {
  title: string;
  message: string;
  detail: string;
  confirmLabel: string;
  cancelLabel: string;
}): Promise<boolean> {
  if (!app.isPackaged && process.env.NICE_DESKTOP_SMOKE_TEST === "1" && process.env.NICE_DESKTOP_SMOKE_HEADLESS === "1") {
    return process.env.NICE_DESKTOP_SMOKE_AUTO_CONFIRM === "1";
  }
  if (!mainWindow || mainWindow.isDestroyed()) {
    return false;
  }
  const res = await dialog.showMessageBox(mainWindow, {
    type: "warning",
    title: opts.title,
    message: opts.message,
    detail: opts.detail,
    buttons: [opts.cancelLabel, opts.confirmLabel],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
  });
  return res.response === 1;
}

function registerAppProtocol(): void {
  protocol.handle(APP_SCHEME, async (request) => {
    const resolved = resolveSafeDistFile(DIST_DIR, request.url);
    if (!resolved.ok) {
      return new Response("Forbidden or Not Found", {
        status: resolved.status,
        headers: {
          "Content-Security-Policy": PRODUCTION_CSP,
          "X-Content-Type-Options": "nosniff",
        },
      });
    }
    const body = await fs.promises.readFile(resolved.filePath);
    return new Response(body, {
      status: 200,
      headers: {
        "Content-Type": resolved.mimeType,
        "Content-Security-Policy": PRODUCTION_CSP,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
      },
    });
  });
}

function isThemePreference(value: unknown): value is ThemePreference {
  return value === "system" || value === "light" || value === "dark";
}

function windowColors() {
  return nativeTheme.shouldUseDarkColors
    ? { color: "#19191B", symbolColor: "#F3F3F5" }
    : { color: "#FFFFFF", symbolColor: "#181818" };
}

function registerIpcHandlers(themeFile: string): void {
  ipcMain.handle("nice:set-theme", (event, value: unknown) => {
    requireAuthorizedSender(event);
    if (!isThemePreference(value)) throw new Error("Invalid theme preference");
    nativeTheme.themeSource = value;
    try {
      fs.writeFileSync(themeFile, value, "utf8");
      return true;
    } catch {
      return false;
    }
  });
  ipcMain.handle("nice:get-app-meta", async (event): Promise<AppMeta> => {
    requireAuthorizedSender(event);
    return {
      appName: "Nice Studio",
      theme: nativeTheme.themeSource,
      version: app.getVersion(),
    };
  });

  ipcMain.handle("nice:window-minimize", async (event) => {
    requireAuthorizedSender(event);
    mainWindow?.minimize();
  });

  ipcMain.handle("nice:window-toggle-max", async (event) => {
    requireAuthorizedSender(event);
    if (!mainWindow) return;
    if (mainWindow.isMaximized()) mainWindow.unmaximize();
    else mainWindow.maximize();
  });

  ipcMain.handle("nice:window-close", async (event) => {
    requireAuthorizedSender(event);
    mainWindow?.close();
  });

  /* ========================= M2 Mission Studio IPC ========================= */

  ipcMain.handle("nice:select-workspace-dialog", async (event, mode: unknown): Promise<SelectWorkspaceOutcome> => {
    requireAuthorizedSender(event);
    if (!mainWindow || mainWindow.isDestroyed()) {
      return { cancelled: true };
    }
    const createProject = mode === "create";
    let chosenPath: string | null = null;
    if (
      !app.isPackaged &&
      process.env.NICE_DESKTOP_SMOKE_TEST === "1" &&
      process.env.NICE_DESKTOP_SMOKE_WORKSPACE
    ) {
      chosenPath = path.resolve(process.env.NICE_DESKTOP_SMOKE_WORKSPACE);
    } else {
      const picked = await dialog.showOpenDialog(mainWindow, {
        title: createProject ? "选择或新建一个空文件夹" : "选择 Git 工作区仓库",
        buttonLabel: createProject ? "在此创建项目" : undefined,
        properties: ["openDirectory"],
      });
      if (picked.canceled || picked.filePaths.length === 0) {
        return { cancelled: true };
      }
      chosenPath = path.resolve(picked.filePaths[0]);
    }

    const client = ensureWorkflowClient();
    if (!client) {
      return {
        cancelled: false,
        error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable (missing nice/runtime/job_launcher.py)." },
      };
    }

    const rpc = await client.request<Omit<BoundWorkspaceInfo, "workspace_handle">>("bind_workspace", {
      repo_path: chosenPath,
      create_project: createProject,
      defer_discovery: true,
      workspace_handle: workflowRegistry.reserveWorkspaceHandle(chosenPath),
    });
    if (!rpc.ok || !rpc.result) {
      return {
        cancelled: false,
        error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to bind Git workspace." },
      };
    }
    const workspace = workflowRegistry.registerWorkspace(chosenPath, rpc.result);
    return { cancelled: false, workspace };
  });

  ipcMain.handle("nice:project-notes", async (event, handle: unknown, notes: unknown) => {
    requireAuthorizedSender(event);
    const root = workflowRegistry.getWorkspaceRoot(handle);
    const client = ensureWorkflowClient();
    if (!root || !client) return { ok: false };
    const rpc = await client.request("project_notes", { repo_path: root, workspace_handle: handle, notes });
    return rpc.ok ? { ok: true, ...(rpc.result as object) } : { ok: false, error: rpc.error };
  });
  ipcMain.handle("nice:advance-queue", async (event, handle: unknown) => {
    requireAuthorizedSender(event);
    const mission = workflowRegistry.getMissionByHandle(handle);
    const client = ensureWorkflowClient();
    if (!mission || !client || mission.detail?.workflow_run?.status !== "queued") return { ok: false };
    const rpc = await client.request<MissionDetailDto>("advance_queue", {
      workspace_handle: mission.workspaceHandle, mission_id: mission.missionId,
    });
    return rpc.ok && rpc.result ? { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) }
      : { ok: false, error: rpc.error };
  });
  ipcMain.handle("nice:preview-iteration", async (event, handle: unknown, generation: unknown, request: unknown,
                                                  input: unknown) => {
    requireAuthorizedSender(event);
    const mission = workflowRegistry.getMissionByHandle(handle);
    const root = mission && workflowRegistry.getWorkspaceRoot(mission.workspaceHandle);
    const client = ensureWorkflowClient();
    if (!root || !mission || !client || mission.ownerGeneration !== generation ||
        typeof request !== "string" || !request.trim() || request.length > 2000 ||
        !validIteration(mission.detail?.workflow_run, input, false)) {
      return { ok: false, error: { code: "INVALID_WISH", message: "无法预览，请重新打开任务并选择版本。" } };
    }
    const rpc = await client.request<IterationPreview>("preview_iteration", {
      repo_path: root, workspace_handle: mission.workspaceHandle, mission_id: mission.missionId,
      owner_generation: generation, request, iteration: input,
    });
    return rpc.ok ? { ok: true, preview: rpc.result } : { ok: false, error: rpc.error };
  });
  ipcMain.handle("nice:submit-wish", async (event, handle: unknown, generation: unknown, request: unknown,
                                             node: unknown, iteration?: unknown): Promise<MissionActionResult> => {
    requireAuthorizedSender(event);
    const mission = workflowRegistry.getMissionByHandle(handle);
    const run = mission?.detail?.workflow_run;
    const root = mission && workflowRegistry.getWorkspaceRoot(mission.workspaceHandle);
    const validTarget = iteration !== undefined ? node === null && validIteration(run, iteration, true)
      : node === null ? run?.status === "completed"
      : typeof node === "string" && run?.status === "running" && run.change_targets?.includes(node);
    if (!root || !mission || mission.ownerGeneration !== generation || !validTarget ||
        typeof request !== "string" || !request.trim() || request.length > 2000) {
      return { ok: false, error: { code: "INVALID_WISH", message: "任务状态已变化，请刷新后重新提交。" } };
    }
    const client = ensureWorkflowClient();
    if (!client) return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "无法连接工作区。" } };
    const rpc = await client.request<MissionDetailDto>(node === null ? "continue_wish" : "add_requirement", {
      repo_path: root, mission_id: mission.missionId, owner_generation: generation, request, node_id: node,
      workspace_handle: mission.workspaceHandle, ...(iteration === undefined ? {} : { iteration }),
    });
    if (!rpc.ok || !rpc.result) return { ok: false, error: rpc.error };
    return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
  });

  ipcMain.handle("nice:project-bill", async (event, handle: unknown) => {
    requireAuthorizedSender(event);
    const mission = workflowRegistry.getMissionByHandle(handle);
    const client = mission && ensureWorkflowClient();
    if (!mission || !client) return { ok: false };
    const rpc = await client.request<ProjectBill>("project_bill", {
      mission_id: mission.missionId, workspace_handle: mission.workspaceHandle,
    });
    return rpc.ok && rpc.result && rpc.result.mission_id === mission.missionId
      ? { ok: true, bill: rpc.result } : { ok: false, error: rpc.error };
  });

  ipcMain.handle("nice:version-file-changes", async (event, left: VersionRef, right: VersionRef) => {
    requireAuthorizedSender(event);
    const resolveVersion = (ref: VersionRef) => {
      const mission = workflowRegistry.getMissionByHandle(ref?.mission_handle);
      const candidate = mission?.detail?.workflow_run?.candidates?.find(c => c.candidate_id === ref.candidate_id);
      if (!mission || !candidate || candidate.mission_id !== mission.missionId ||
          candidate.candidate_head_sha !== ref.candidate_head_sha) return;
      return { mission_id: mission.missionId, workspace_handle: mission.workspaceHandle,
        candidate_id: candidate.candidate_id, candidate_head_sha: candidate.candidate_head_sha };
    };
    const a = resolveVersion(left), b = resolveVersion(right);
    const client = a && b && a.workspace_handle === b.workspace_handle && ensureWorkflowClient();
    if (!client || !a || !b) return { ok: false, error: { code: "STALE_VERSION", message: "版本已变化，请重新选择。" } };
    const result = await client.request<FileChanges>("version_file_changes", {
      workspace_handle: a.workspace_handle, left: a, right: b,
    });
    return result.ok && result.result ? { ok: true, ...result.result } : { ok: false, error: result.error };
  });

  ipcMain.handle("nice:web-result", async (event, handle: unknown, id: unknown, action: unknown, expectedHead?: unknown) => {
    requireAuthorizedSender(event);
    const mission = workflowRegistry.getMissionByHandle(handle);
    const candidate = mission?.detail?.workflow_run?.candidates?.find(c => c.candidate_id === id);
    const unavailable = { ok: false, error: { code: "WEB_PREVIEW_UNAVAILABLE", message: "无法打开该版本，请刷新任务后重试。" } };
    if (!mission || !candidate || candidate.mission_id !== mission.missionId) return unavailable;
    if (expectedHead !== undefined && expectedHead !== candidate.candidate_head_sha) return unavailable;
    try {
      if (action === "folder") {
        const root = candidate.status === "merged" ? workflowRegistry.getWorkspaceRoot(mission.workspaceHandle)
          : candidate.worktree_path;
        if (!root || !path.isAbsolute(root) || !(await fs.promises.stat(root)).isDirectory()) return unavailable;
        return (await shell.openPath(root)) ? unavailable : { ok: true };
      }
      const client = ensureWorkflowClient();
      if (!client || !candidate.web) return unavailable;
      const params = { mission_id: mission.missionId, candidate_id: candidate.candidate_id };
      if (action === "image") {
        const rpc = await client.request<{ image: string }>("web_screenshot", {
          ...params, candidate_head_sha: candidate.candidate_head_sha,
        });
        return rpc.ok && rpc.result ? { ok: true, image: rpc.result.image } : unavailable;
      }
      if (action !== "open") return unavailable;
      const rpc = await client.request<WebAccess>("open_web_preview", params);
      const access = rpc.result;
      if (!rpc.ok || !access) return unavailable;
      await openWebPreview(access, () => { void client.request("close_web_preview", { token: access.token }); });
      return { ok: true };
    } catch {
      return unavailable;
    }
  });

  ipcMain.handle("nice:open-workspace", async (event, handle: unknown) => {
    requireAuthorizedSender(event);
    const root = workflowRegistry.getWorkspaceRoot(handle);
    if (!root) return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "请重新选择项目目录。" } };
    try {
      if ((await fs.promises.stat(root)).isDirectory() && !(await shell.openPath(root))) return { ok: true };
    } catch {
      // The project may have moved since the task was saved.
    }
    return { ok: false, error: { code: "OPEN_WORKSPACE_FAILED", message: "无法打开工作目录，请检查项目是否已移动。" } };
  });
  ipcMain.handle("nice:discover-models", async (event, handle: unknown, background: unknown) => {
    requireAuthorizedSender(event);
    const preview = handle === null && background === true;
    const repo = preview ? null : workflowRegistry.getWorkspaceRoot(handle);
    if (!preview && !repo) return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Workspace is not bound." } };
    const client = ensureWorkflowClient();
    if (!client) return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Worker unavailable." } };
    const rpc = await client.request<ModelDiscoveryDto>("discover_models", {
      repo_path: repo, preview, background: background === true,
    });
    return rpc.ok && rpc.result ? { ok: true, discovery: rpc.result } : { ok: false, error: rpc.error };
  });
  ipcMain.handle("nice:list-presets", async (event): Promise<MissionPreset[]> => {
    requireAuthorizedSender(event);
    return presetStore ? presetStore.list() : [];
  });

  ipcMain.handle("nice:save-preset", async (event, req: SavePresetRequest) => {
    requireAuthorizedSender(event);
    if (!presetStore) {
      return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Preset store not initialized." } };
    }
    return presetStore.save(req);
  });

  ipcMain.handle("nice:delete-preset", async (event, presetId: unknown) => {
    requireAuthorizedSender(event);
    if (!presetStore || typeof presetId !== "string") {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid preset_id." } };
    }
    return presetStore.remove(presetId);
  });

  ipcMain.handle("nice:launch-mission", async (event, req: unknown): Promise<MissionActionResult> => {
    requireAuthorizedSender(event);
    const validated = validateLaunchMissionRequest(req, workflowRegistry);
    if (!validated.ok) {
      return { ok: false, error: validated.error };
    }
    const client = ensureWorkflowClient();
    if (!client) {
      return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
    }
    const smokeMockExtras =
      !app.isPackaged && process.env.NICE_DESKTOP_SMOKE_TEST === "1"
        ? {
            ...(typeof (req as Record<string, unknown>)?.mock_mode === "boolean"
              ? { mock_mode: (req as Record<string, unknown>).mock_mode }
              : {}),
            ...(typeof (req as Record<string, unknown>)?.mock_scenario === "string"
              ? { mock_scenario: (req as Record<string, unknown>).mock_scenario }
              : {}),
          }
        : {};
    const rpc = await client.request<MissionDetailDto>("start_mission", {
      repo_path: validated.repoRoot,
      workspace_handle: (req as LaunchMissionRequest).workspace_handle,
      goal: validated.goal,
      attachments: validated.attachments,
      stage_models: validated.stage_models,
      pause_after_plan_approved: validated.pause_after_plan_approved,
      gate_mode: validated.gate_mode,
      ...(validated.gate_source !== undefined ? { gate_source: validated.gate_source } : {}),
      ...(validated.review_mode ? { review_mode: validated.review_mode } : {}),
      ...(validated.auto_route_mode !== undefined ? { auto_route_mode: validated.auto_route_mode } : {}),
      gate_commands: validated.gate_commands,
      ...(validated.workflow ? { workflow: validated.workflow } : {}),
      ...(validated.max_concurrency !== undefined ? { max_concurrency: validated.max_concurrency } : {}),
      ...(validated.workflow_source !== undefined ? { workflow_source: validated.workflow_source } : {}),
      ...(validated.enforce_generated_policy !== undefined
        ? { enforce_generated_policy: validated.enforce_generated_policy }
        : {}),
      ...(validated.declared_protected_paths !== undefined
        ? { declared_protected_paths: validated.declared_protected_paths }
        : {}),
      ...(validated.project_policy_id !== undefined
        ? { project_policy_id: validated.project_policy_id }
        : {}),
      ...smokeMockExtras,
    });
    if (!rpc.ok || !rpc.result) {
      return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to launch mission." } };
    }
    const mission = workflowRegistry.registerRpcMissionDetail(rpc.result);
    return { ok: true, mission };
  });

  ipcMain.handle(
    "nice:preview-workflow-route",
    async (event, req: unknown): Promise<PreviewWorkflowRouteResult> => {
      requireAuthorizedSender(event);
      const validated = validateRoutePreviewRequest(req, workflowRegistry);
      if (!validated.ok) {
        return { ok: false, error: validated.error };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<{ auto_route_enabled: boolean; route: WorkflowRoutePreviewDto }>(
        "preview_workflow_route",
        {
          repo_path: validated.repoRoot,
          goal: validated.goal,
          allow_write: validated.allow_write,
          pause_after_plan_approved: validated.pause_after_plan_approved,
          gate_commands: validated.gate_commands,
          gate_source: validated.gate_commands.length === 0 ? "auto" : "manual",
        },
      );
      if (!rpc.ok || !rpc.result?.route) {
        return {
          ok: false,
          error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to preview workflow route." },
        };
      }
      return {
        ok: true,
        auto_route_enabled: Boolean(rpc.result.auto_route_enabled),
        route: rpc.result.route,
      };
    },
  );

  ipcMain.handle(
    "nice:generate-workflow-dag",
    async (event, req: unknown): Promise<GenerateWorkflowDagResult> => {
      requireAuthorizedSender(event);
      const validated = validateRoutePreviewRequest(req, workflowRegistry);
      if (!validated.ok) {
        return { ok: false, error: validated.error };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<{
        ok: boolean;
        decision?: WorkflowRoutePreviewDto | null;
        fallback_decision?: WorkflowRoutePreviewDto | null;
        calls_used?: number;
        max_calls?: number;
        error_code?: string;
        error_message?: string;
        requires_human?: boolean;
      }>("generate_workflow_dag", {
        repo_path: validated.repoRoot,
        goal: validated.goal,
        allow_write: validated.allow_write,
        pause_after_plan_approved: validated.pause_after_plan_approved,
        gate_commands: validated.gate_commands,
        gate_source: validated.gate_commands.length === 0 ? "auto" : "manual",
      });
      if (!rpc.ok || !rpc.result) {
        return {
          ok: false,
          error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to generate workflow DAG." },
        };
      }
      if (!rpc.result.ok || !rpc.result.decision) {
        return {
          ok: false,
          fallback_decision: rpc.result.fallback_decision ?? null,
          calls_used: rpc.result.calls_used,
          max_calls: rpc.result.max_calls,
          requires_human: rpc.result.requires_human,
          error: {
            code: rpc.result.error_code || "PLANNER_GENERATION_FAILED",
            message: rpc.result.error_message || "按需生成工作流失败。",
          },
        };
      }
      return {
        ok: true,
        decision: rpc.result.decision,
        fallback_decision: rpc.result.fallback_decision ?? null,
        calls_used: rpc.result.calls_used,
        max_calls: rpc.result.max_calls,
        requires_human: rpc.result.requires_human,
      };
    },
  );

  ipcMain.handle(
    "nice:list-missions",
    async (
      event,
      workspaceHandle?: unknown,
    ): Promise<{ ok: boolean; missions: MissionSummaryDto[]; error?: { code: string; message: string } }> => {
      requireAuthorizedSender(event);
      let repoPath: string | undefined;
      if (workspaceHandle !== undefined) {
        const root = workflowRegistry.getWorkspaceRoot(workspaceHandle);
        if (!root) {
          return { ok: false, missions: [], error: { code: "UNKNOWN_HANDLE", message: "Unknown workspace handle." } };
        }
        repoPath = root;
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: true, missions: [] };
      }
      const rpc = await client.request<{ missions: MissionSummaryDto[] }>("list_missions", repoPath ? { repo_path: repoPath } : {});
      if (!rpc.ok || !rpc.result) {
        return { ok: false, missions: [], error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to list missions." } };
      }
      const missions = (rpc.result.missions ?? [])
        .map((m) => workflowRegistry.registerMissionSummary(m))
        .filter((m): m is MissionSummaryDto => m !== undefined);
      return { ok: true, missions };
    },
  );

  ipcMain.handle("nice:get-mission-detail", async (event, missionHandle: unknown): Promise<MissionActionResult> => {
    requireAuthorizedSender(event);
    const missionId = workflowRegistry.resolveMissionId(missionHandle);
    if (!missionId) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
    }
    const client = ensureWorkflowClient();
    if (!client) {
      return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
    }
    const beforeRead = workflowRegistry.getMissionByHandle(missionHandle)?.detail;
    const rpc = await client.request<MissionDetailDto>("get_mission_detail", { mission_id: missionId });
    if (!rpc.ok || !rpc.result) {
      return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to load mission detail." } };
    }
    const detail = workflowRegistry.registerReadMissionDetail(rpc.result, beforeRead);
    return detail
      ? { ok: true, mission: detail }
      : { ok: false, error: { code: "STALE_GENERATION", message: "Mission detail changed while loading; refresh again." } };
  });

  ipcMain.handle("nice:get-model-speech", async (event, handle: unknown, cursor: unknown) => {
    requireAuthorizedSender(event);
    const mission = workflowRegistry.getMissionByHandle(handle);
    if (!mission) return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
    if (typeof cursor !== "string" || !/^[0-9]{1,19}$/.test(cursor)) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid model speech cursor." } };
    }
    const client = ensureWorkflowClient();
    if (!client) return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Worker is unavailable." } };
    const rpc = await client.request<ModelSpeechPage>("get_model_speech", {
      mission_id: mission.missionId, workspace_handle: mission.workspaceHandle, owner_generation: mission.ownerGeneration, cursor,
    });
    return { ok: rpc.ok, page: rpc.result, error: rpc.error };
  });

  ipcMain.handle(
    "nice:get-workflow-node-output",
    async (event, req: unknown): Promise<WorkflowNodeOutputResult> => {
      requireAuthorizedSender(event);
      if (!req || typeof req !== "object") {
        return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid node output request." } };
      }
      const obj = req as { mission_handle?: unknown; node_id?: unknown; attempt_no?: unknown; offset?: unknown; limit?: unknown };
      const missionId = workflowRegistry.resolveMissionId(obj.mission_handle);
      if (!missionId) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
      }
      if (typeof obj.node_id !== "string" || !WORKFLOW_NODE_ID_RE.test(obj.node_id)) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid workflow node_id." } };
      }
      if (!isValidSafeInt(obj.attempt_no, 1)) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid node output attempt_no." } };
      }
      const offset = obj.offset === undefined ? 0 : obj.offset;
      const limit = obj.limit === undefined ? 120_000 : obj.limit;
      if (!isValidSafeInt(offset, 0) || !isValidSafeInt(limit, 1, 180_000)) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid node output offset or limit." } };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<WorkflowNodeOutputChunkDto>("get_workflow_node_output", {
        mission_id: missionId,
        node_id: obj.node_id,
        attempt_no: obj.attempt_no,
        offset,
        limit,
      });
      if (!rpc.ok || !rpc.result) {
        return {
          ok: false,
          error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to load node output." },
        };
      }
      return { ok: true, chunk: rpc.result };
    },
  );

  ipcMain.handle("nice:recover-mission", async (event, req: MissionRecoveryRequest): Promise<MissionActionResult> => {
    requireAuthorizedSender(event);
    const verified = workflowRegistry.verifyRecoveryInput(req);
    if (!verified.ok) {
      return { ok: false, error: verified.error };
    }
    let humanConfirmedNativeDialog = false;

    if (req.action === "force_takeover") {
      const confirmed = await confirmNativeDialogMessageBox({
        title: "Nice Mission Studio — 强制接管 Mission 授权",
        message: "警告：强制接管前请确认原工作树进程树已完全终止！是否继续强制接管？",
        detail: `任务: ${verified.mission.missionId} (gen=${verified.mission.ownerGeneration})\n暂停原因: ${verified.mission.summary.pause_reason ?? ""}`,
        confirmLabel: "确认执行",
        cancelLabel: "取消",
      });
      if (!confirmed) {
        return {
          ok: false,
          error: { code: "NATIVE_AUTH_DECLINED", message: "Native confirmation dialog declined." },
        };
      }
      const reVerified = workflowRegistry.verifyRecoveryInput(req);
      if (!reVerified.ok) {
        return { ok: false, error: reVerified.error };
      }
      humanConfirmedNativeDialog = true;
    }

    const client = ensureWorkflowClient();
    if (!client) {
      return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
    }
    const rpc = await client.request<MissionDetailDto>("recover_mission", {
      mission_id: verified.mission.missionId,
      owner_generation: verified.mission.ownerGeneration,
      action: req.action,
      ...(req.action === "force_takeover" && humanConfirmedNativeDialog
        ? { confirm_takeover: true, human_confirmed_native_dialog: true }
        : {}),
    });
    if (!rpc.ok || !rpc.result) {
      return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to recover mission." } };
    }
    return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
  });

  ipcMain.handle(
    "nice:confirm-workflow-checkpoint",
    async (event, req: ConfirmWorkflowCheckpointRequest): Promise<MissionActionResult> => {
      requireAuthorizedSender(event);
      const verified = workflowRegistry.verifyCheckpointInput(req);
      if (!verified.ok) {
        return { ok: false, error: verified.error };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("confirm_workflow_checkpoint", {
        mission_id: verified.mission.missionId,
        node_id: req.node_id,
        attempt_no: req.attempt_no,
        owner_generation: verified.mission.ownerGeneration,
        action: req.action,
        ...(req.comment ? { comment: req.comment } : {}),
      });
      if (!rpc.ok || !rpc.result) {
        return {
          ok: false,
          error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to confirm workflow checkpoint." },
        };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  ipcMain.handle(
    "nice:resume-workflow-quota-node",
    async (event, req: ResumeWorkflowQuotaNodeRequest): Promise<MissionActionResult> => {
      requireAuthorizedSender(event);
      const verified = workflowRegistry.verifyQuotaResumeInput(req);
      if (!verified.ok) {
        return { ok: false, error: verified.error };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("resume_workflow_quota_node", {
        mission_id: verified.mission.missionId,
        node_id: req.node_id,
        attempt_no: req.attempt_no,
        owner_generation: verified.mission.ownerGeneration,
        clear_cooldown: req.clear_cooldown === true,
      });
      if (!rpc.ok || !rpc.result) {
        return {
          ok: false,
          error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to resume quota-paused workflow node." },
        };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  ipcMain.handle("nice:resolve-approval", async (event, req: ResolveApprovalRequest) => {
    requireAuthorizedSender(event);
    const client = ensureWorkflowClient();
    if (!client) {
      return {
        ok: false,
        approved: false,
        error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." },
      };
    }
    const result = await executeTwoStageApprovalGate<MissionDetailDto>({
      req,
      registry: workflowRegistry,
      confirmNativeDialog: (prompt) =>
        confirmNativeDialogMessageBox({
          title: "Nice Mission Studio — 高危操作授权",
          message: prompt.node_id
            ? `确认授权节点「${prompt.node_title || prompt.node_id} (${prompt.node_kind || prompt.stage_id})」的 ${prompt.operation_kind} 操作？`
            : `确认授权阶段 [${prompt.stage_id}] 的 ${prompt.operation_kind} 操作？`,
          detail: [
            `任务: ${prompt.mission_id} (gen=${prompt.owner_generation})`,
            prompt.node_id
              ? `节点: ${prompt.node_title || prompt.node_id} [${prompt.node_id}] (${prompt.node_kind || prompt.stage_id})`
              : `阶段: ${prompt.stage_id}`,
            `模型: ${prompt.provider} / ${prompt.native_model}`,
            `摘要: ${prompt.operation_summary}`,
            `摘要哈希: ${prompt.operation_summary_sha256}`,
            prompt.command_preview ? `命令预览: ${prompt.command_preview}` : null,
            prompt.target_paths && prompt.target_paths.length > 0
              ? `受影响路径: ${prompt.target_paths.join(", ")}`
              : null,
          ]
            .filter(Boolean)
            .join("\n"),
          confirmLabel: "确认授权",
          cancelLabel: "拒绝",
        }),
      dispatchToWorker: async (payload) => {
        const rpc = await client.request<MissionDetailDto>("resolve_approval", payload as unknown as Record<string, unknown>);
        if (!rpc.ok || !rpc.result) {
          return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Approval RPC failed." } };
        }
        // This RPC acknowledges a submitted answer before the broker commits it.
        // Its projection can still contain A, or arrive after the push for B.
        workflowRegistry.clearAnsweredApproval(req);
        return { ok: true };
      },
    });
    return {
      ok: result.ok,
      approved: result.approved,
      cancelled: result.cancelled,
      mission: result.detail,
      error: result.error,
    };
  });

  // ---- Phase 3C: Candidate Diff, Protected Path Authorization, Gates, Review, Rebase, Recovery, Conflict, CAS Merge ----

  ipcMain.handle(
    "nice:get-workflow-candidate-diff",
    async (
      event,
      req: { mission_handle: string; candidate_id: string; offset_chars?: number; limit_chars?: number },
    ) => {
      requireAuthorizedSender(event);
      const mission = workflowRegistry.getMissionByHandle(req?.mission_handle);
      if (!mission) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
      }
      if (typeof req?.candidate_id !== "string" || !req.candidate_id.trim()) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "candidate_id is required." } };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<WorkflowCandidateDiffPageDto>("get_workflow_candidate_diff", {
        mission_id: mission.missionId,
        candidate_id: req.candidate_id.trim(),
        offset_chars: typeof req.offset_chars === "number" ? req.offset_chars : 0,
        limit_chars: typeof req.limit_chars === "number" ? req.limit_chars : 60_000,
      });
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to load candidate diff." } };
      }
      return { ok: true, page: rpc.result };
    },
  );

  ipcMain.handle(
    "nice:authorize-workflow-candidate-protected-paths",
    async (event, req: AuthorizeCandidateProtectedPathsRequest) => {
      requireAuthorizedSender(event);
      const verified = workflowRegistry.verifyAuthorizeProtectedPathsInput(req);
      if (!verified.ok) {
        return { ok: false, error: verified.error };
      }
      if (req.approved) {
        const confirmed = await confirmNativeDialogMessageBox({
          title: "Nice Mission Studio — 受保护路径修改确认",
          message: `确认授权候选 ${verified.candidate.candidate_id} 修改以下受保护路径？`,
          detail: [
            `任务: ${verified.mission.missionId} (gen=${verified.mission.ownerGeneration})`,
            `目标基线 SHA: ${verified.candidate.target_base_commit_sha}`,
            `候选提交 SHA: ${verified.candidate.candidate_head_sha}`,
            `受保护路径 (${verified.candidate.protected_paths_touched.length}):`,
            ...verified.candidate.protected_paths_touched.map((p) => `- ${p}`),
          ].join("\n"),
          confirmLabel: "确认授权继续",
          cancelLabel: "拒绝",
        });
        if (!confirmed) {
          return {
            ok: true,
            cancelled: true,
            error: { code: "NATIVE_AUTH_DECLINED", message: "Native protected-path confirmation declined." },
          };
        }
        const reVerified = workflowRegistry.verifyAuthorizeProtectedPathsInput(req);
        if (!reVerified.ok) {
          return { ok: false, error: reVerified.error };
        }
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("authorize_workflow_candidate_protected_paths", {
        mission_id: verified.mission.missionId,
        candidate_id: verified.candidate.candidate_id,
        owner_generation: verified.mission.ownerGeneration,
        approved: req.approved,
        expected_candidate_head_sha: verified.candidate.candidate_head_sha,
        expected_target_base_sha: verified.candidate.target_base_commit_sha,
        ...(req.comment ? { comment: req.comment } : {}),
        ...(req.approved ? { human_confirmed_native_dialog: true } : {}),
      });
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Protected path authorization failed." } };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  ipcMain.handle(
    "nice:configure-workflow-gates",
    async (event, req: { mission_handle: string; gate_commands: string[][] }): Promise<MissionActionResult> => {
      requireAuthorizedSender(event);
      const mission = workflowRegistry.getMissionByHandle(req?.mission_handle);
      if (!mission) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
      }
      if (!Array.isArray(req?.gate_commands) || req.gate_commands.length > 20) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "gate_commands must be an array (max 20)." } };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("configure_workflow_gates", {
        mission_id: mission.missionId,
        gate_commands: req.gate_commands,
      });
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to configure gates." } };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  ipcMain.handle(
    "nice:run-workflow-candidate-gates",
    async (event, req: { mission_handle: string; candidate_id: string }): Promise<MissionActionResult> => {
      requireAuthorizedSender(event);
      const mission = workflowRegistry.getMissionByHandle(req?.mission_handle);
      if (!mission) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
      }
      if (typeof req?.candidate_id !== "string" || !req.candidate_id.trim()) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "candidate_id is required." } };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("run_workflow_candidate_gates", {
        mission_id: mission.missionId,
        candidate_id: req.candidate_id.trim(),
      });
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Candidate gates execution failed." } };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  ipcMain.handle(
    "nice:run-workflow-candidate-review",
    async (
      event,
      req: { mission_handle: string; candidate_id: string; reviewer_provider: string; reviewer_model: string; reasoning_level?: string },
    ): Promise<MissionActionResult> => {
      requireAuthorizedSender(event);
      const mission = workflowRegistry.getMissionByHandle(req?.mission_handle);
      if (!mission) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("run_workflow_candidate_review", {
        mission_id: mission.missionId,
        candidate_id: String(req.candidate_id || "").trim(),
        reviewer_provider: String(req.reviewer_provider || "").trim(),
        reviewer_model: String(req.reviewer_model || "").trim(),
        reasoning_level: String(req.reasoning_level || "high").trim(),
      });
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Candidate review failed." } };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  ipcMain.handle(
    "nice:rebase-workflow-candidate",
    async (event, req: { mission_handle: string; candidate_id: string }): Promise<MissionActionResult> => {
      requireAuthorizedSender(event);
      const mission = workflowRegistry.getMissionByHandle(req?.mission_handle);
      if (!mission) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("rebase_workflow_candidate", {
        mission_id: mission.missionId,
        candidate_id: String(req.candidate_id || "").trim(),
      });
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Candidate rebase failed." } };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  ipcMain.handle("nice:confirm-workflow-candidate-merge", async (event, req: ConfirmCandidateMergeRequest) => {
    requireAuthorizedSender(event);
    const verified = workflowRegistry.verifyConfirmCandidateMergeInput(req);
    if (!verified.ok) {
      return { ok: false, merged: false, error: verified.error };
    }
    const snap = verified.snapshot;
    const confirmed = await confirmNativeDialogMessageBox({
      title: "确认合并",
      message: `将「${verified.mission.summary.goal.slice(0, 72)}」合并到 ${snap.target_ref.replace(/^refs\/heads\//, "")}？`,
      detail: [
        `候选分支 ${snap.candidate_ref.replace(/^refs\/heads\//, "")}`,
        `提交 ${snap.old_target_sha.slice(0, 10)} → ${snap.reviewed_candidate_sha.slice(0, 10)}`,
        ...(snap.same_provider_review ? ["写入与审阅来自同一提供商。"] : []),
        ...(snap.diff_truncated ? ["仅审阅了部分改动，请先核对完整差异。"] : []),
      ].join("\n"),
      confirmLabel: "批准并原子合并",
      cancelLabel: "取消",
    });
    if (!confirmed) {
      return {
        ok: true,
        merged: false,
        cancelled: true,
        error: { code: "NATIVE_AUTH_DECLINED", message: "Native candidate merge confirmation declined." },
      };
    }
    const reVerified = workflowRegistry.verifyConfirmCandidateMergeInput(req);
    if (!reVerified.ok) {
      return { ok: false, merged: false, error: reVerified.error };
    }
    const client = ensureWorkflowClient();
    if (!client) {
      return { ok: false, merged: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
    }
    const rpc = await client.request<MissionDetailDto>("confirm_workflow_candidate_merge", {
      mission_id: reVerified.snapshot.mission_id,
      candidate_id: reVerified.snapshot.candidate_id,
      owner_generation: reVerified.snapshot.owner_generation,
      receipt_id: reVerified.snapshot.receipt_id,
      binding_snapshot_sha256: reVerified.snapshot.binding_snapshot_sha256,
      target_base_commit_sha: reVerified.snapshot.target_base_commit_sha,
      candidate_ref: reVerified.snapshot.candidate_ref,
      reviewed_candidate_sha: reVerified.snapshot.reviewed_candidate_sha,
      target_ref: reVerified.snapshot.target_ref,
      old_target_sha: reVerified.snapshot.old_target_sha,
      diff_sha256: reVerified.snapshot.diff_sha256,
      gate_receipt_ids_sha256: reVerified.snapshot.gate_receipt_ids_sha256,
      human_confirmed_native_dialog: true,
    });
    if (!rpc.ok || !rpc.result) {
      return { ok: false, merged: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Candidate merge failed." } };
    }
    return { ok: true, merged: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
  });

  ipcMain.handle(
    "nice:recover-workflow-write-node",
    async (
      event,
      req: RecoverWorkflowWriteNodeRequest,
    ): Promise<MissionActionResult & { cancelled?: boolean }> => {
      requireAuthorizedSender(event);
      const verified = workflowRegistry.verifyRecoverWriteNodeInput(req);
      if (!verified.ok) {
        return { ok: false, error: verified.error };
      }
      const probeInfo = (verified.nodeRun.conflict_info ?? {}) as Record<string, unknown>;
      const actionLabels: Record<string, string> = {
        adopt_committed_candidate: "采纳工作树已提交的候选",
        commit_and_continue: "在工作树补交未提交修改并继续",
        retry_clean: "清理中断工作树并干净重跑该节点",
        abort: "销毁中断现场并中止该写入节点",
      };
      const confirmed = await confirmNativeDialogMessageBox({
        title: "Nice Mission Studio — 写入节点中断恢复授权",
        message: `确认对写入节点 ${req.node_id} 执行「${actionLabels[req.action] ?? req.action}」？`,
        detail: [
          `任务: ${verified.mission.missionId} (gen=${req.owner_generation})`,
          `节点: ${req.node_id} (attempt=${req.attempt_no})`,
          `恢复动作: ${req.action}`,
          `探测状态: ${String(probeInfo.probe_state ?? "unknown")}`,
          ...(probeInfo.head_sha ? [`当前提交: ${String(probeInfo.head_sha)}`] : []),
          ...(probeInfo.worktree_path ? [`工作树: ${String(probeInfo.worktree_path)}`] : []),
        ].join("\n"),
        confirmLabel: "确认恢复操作",
        cancelLabel: "取消",
      });
      if (!confirmed) {
        return {
          ok: true,
          cancelled: true,
          error: { code: "NATIVE_AUTH_DECLINED", message: "Native write-node recovery confirmation declined." },
        };
      }
      const reVerified = workflowRegistry.verifyRecoverWriteNodeInput(req);
      if (!reVerified.ok) {
        return { ok: false, error: reVerified.error };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("recover_workflow_write_node", {
        mission_id: reVerified.mission.missionId,
        owner_generation: req.owner_generation,
        node_id: reVerified.nodeRun.node_id,
        attempt_no: reVerified.nodeRun.attempt_no,
        action: req.action,
        human_confirmed_native_dialog: true,
      });
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Recover write node failed." } };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  ipcMain.handle(
    "nice:resolve-workflow-conflict",
    async (
      event,
      req: { mission_handle: string; node_id: string; action: "pick_candidate" | "abort_node"; candidate_id?: string },
    ): Promise<MissionActionResult> => {
      requireAuthorizedSender(event);
      const mission = workflowRegistry.getMissionByHandle(req?.mission_handle);
      if (!mission) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
      }
      if (!WORKFLOW_NODE_ID_RE.test(String(req?.node_id || ""))) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid node_id." } };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<MissionDetailDto>("resolve_workflow_conflict", {
        mission_id: mission.missionId,
        node_id: req.node_id,
        action: req.action,
        ...(req.candidate_id ? { candidate_id: req.candidate_id } : {}),
      });
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Resolve workflow conflict failed." } };
      }
      return { ok: true, mission: workflowRegistry.registerRpcMissionDetail(rpc.result) };
    },
  );

  // ---- Phase 4E.1: Human-Signed Project Pre-Authorization Policies ----

  ipcMain.handle(
    "nice:get-project-policy",
    async (event, workspaceHandle: unknown): Promise<ProjectPolicyResult> => {
      requireAuthorizedSender(event);
      if (!isValidOpaqueHandle(workspaceHandle, "w")) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Invalid workspace handle." } };
      }
      const repoRoot = workflowRegistry.getWorkspaceRoot(workspaceHandle);
      if (!repoRoot) {
        return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Workspace handle is not bound." } };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<{ policy: ProjectPolicyDto | null; policies: ProjectPolicyDto[] }>(
        "get_project_policy",
        { repo_path: repoRoot },
      );
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to load project policy." } };
      }
      return { ok: true, policy: rpc.result.policy, policies: rpc.result.policies };
    },
  );

  ipcMain.handle(
    "nice:sign-project-policy",
    async (event, req: SignProjectPolicyRequest): Promise<ProjectPolicyResult> => {
      requireAuthorizedSender(event);
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const gateRes = await executeNativeProjectPolicySignGate<ProjectPolicyDto>({
        req,
        registry: workflowRegistry,
        // The Worker owns the single native consent dialog and displays the canonical record it will persist.
        dispatchToWorker: async (payload) => {
          const rpc = await client.request<{ policy: ProjectPolicyDto }>("sign_project_policy", payload);
          if (!rpc.ok || !rpc.result) {
            return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to sign project policy." } };
          }
          return { ok: true, policy: rpc.result.policy };
        },
      });
      return {
        ok: gateRes.ok,
        cancelled: gateRes.cancelled,
        policy: gateRes.policy ?? null,
        error: gateRes.error,
      };
    },
  );

  ipcMain.handle(
    "nice:revoke-project-policy",
    async (event, req: RevokeProjectPolicyRequest): Promise<ProjectPolicyResult> => {
      requireAuthorizedSender(event);
      const verified = validateRevokeProjectPolicyRequest(req, workflowRegistry);
      if (!verified.ok) {
        return { ok: false, error: verified.error };
      }
      const client = ensureWorkflowClient();
      if (!client) {
        return { ok: false, error: { code: "WORKER_UNAVAILABLE", message: "Workflow worker is unavailable." } };
      }
      const rpc = await client.request<{ revoked: boolean; policy: ProjectPolicyDto | null }>(
        "revoke_project_policy",
        {
          repo_path: verified.repoRoot,
          policy_id: verified.policy_id,
          reason: verified.reason,
        },
      );
      if (!rpc.ok || !rpc.result) {
        return { ok: false, error: rpc.error ?? { code: "WORKER_UNAVAILABLE", message: "Failed to revoke project policy." } };
      }
      return { ok: true, revoked: rpc.result.revoked, policy: rpc.result.policy };
    },
  );
}

function createMainWindow(): BrowserWindow {
  const appIconPath = resolveAppIconPath();
  const win = new BrowserWindow({
    width: 1360,
    height: 860,
    minWidth: 960,
    minHeight: 620,
    show: false,
    icon: appIconPath,
    backgroundColor: windowColors().color,
    titleBarStyle: "hidden",
    titleBarOverlay: {
      ...windowColors(),
      height: 56,
    },
    webPreferences: {
      preload: PRELOAD_PATH,
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      webSecurity: true,
      allowRunningInsecureContent: false,
      webviewTag: false,
    },
  });

  const syncWindowColors = () => {
    const colors = windowColors();
    win.setBackgroundColor(colors.color);
    if (process.platform !== "darwin") win.setTitleBarOverlay(colors);
  };
  nativeTheme.on("updated", syncWindowColors);
  win.once("closed", () => nativeTheme.off("updated", syncWindowColors));

  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  win.webContents.on("will-navigate", (event, targetUrl) => {
    if (!isTrustedNavigationUrl(targetUrl, trustedOrigin)) {
      event.preventDefault();
    }
  });

  if (devUrl) {
    win.webContents.session.webRequest.onHeadersReceived((details, callback) => {
      if (!isTrustedNavigationUrl(details.url, trustedOrigin)) {
        callback({ responseHeaders: details.responseHeaders });
        return;
      }
      callback({
        responseHeaders: {
          ...details.responseHeaders,
          "Content-Security-Policy": [buildDevCsp(new URL(devUrl).origin)],
        },
      });
    });
  }

  win.once("ready-to-show", () => {
    if (process.env.NICE_DESKTOP_SMOKE_HEADLESS !== "1") {
      win.show();
    }
  });

  win.on("closed", () => {
    mainWindow = null;
  });

  win.webContents.on("render-process-gone", () => {
    void Promise.allSettled([workflowClient?.shutdown()]);
  });

  return win;
}

app.whenReady().then(async () => {
  if (process.platform === "win32") app.setAppUserModelId("Nice.Studio");
  // Hard reject --unsafe-test-db in packaged builds!
  const hasUnsafeArg = process.argv.some(
    (a) => a === "--unsafe-test-db" || a.startsWith("--unsafe-test-db="),
  );
  if (app.isPackaged && (hasUnsafeArg || process.env.NICE_DESKTOP_UNSAFE_TEST_DB)) {
    process.stderr.write("UNSAFE_FLAG_REJECTED: --unsafe-test-db is forbidden in packaged builds.\n");
    app.exit(2);
    return;
  }

  const smokePresetDir = !app.isPackaged && process.env.NICE_DESKTOP_SMOKE_TEST === "1"
    ? process.env.NICE_DESKTOP_SMOKE_PRESET_DIR
    : undefined;
  presetStore = new MissionPresetStore(smokePresetDir ?? app.getPath("userData"));
  try {
    const bundledPython = app.isPackaged ? path.join(REPO_ROOT, "python", "python.exe") : undefined;
    trustedPythonExe = resolveTrustedPythonExecutable(bundledPython, REPO_ROOT);
  } catch (error) {
    if (!app.isPackaged) throw error;
    dialog.showErrorBox("Nice 无法启动", "找不到随包附带的 Python。请解压完整的 Nice 压缩包，再双击 Nice.exe。");
    app.exit(1);
    return;
  }

  if (!devUrl) {
    registerAppProtocol();
  }
  const themeFile = path.join(smokePresetDir ?? app.getPath("userData"), "studio-theme");
  try {
    const saved = fs.readFileSync(themeFile, "utf8").trim();
    if (isThemePreference(saved)) nativeTheme.themeSource = saved;
  } catch {
    // First launch or unavailable preference file. Keep the system theme.
  }
  registerIpcHandlers(themeFile);

  mainWindow = createMainWindow();
  if (devUrl) {
    await mainWindow.loadURL(devUrl);
  } else {
    await mainWindow.loadURL(`${APP_ORIGIN}index.html`);
  }

  // Optional automated production-bundle smoke test hook (disabled unless explicitly triggered).
  if (process.env.NICE_DESKTOP_SMOKE_TEST === "1" && mainWindow && !mainWindow.isDestroyed()) {
    await runEmbeddedSmokeCheck(mainWindow);
  }
});

async function runEmbeddedSmokeCheck(win: BrowserWindow): Promise<void> {
  try {
    const smokeReport = await win.webContents.executeJavaScript(`
      (async () => {
        const hasBridge = Boolean(window.niceDesktop && typeof window.niceDesktop.launchMission === "function");
        let fetchBlockedByCspOrProtocol = false;
        try {
          await fetch("https://example.com");
        } catch {
          fetchBlockedByCspOrProtocol = true;
        }
        let iframeRejected = false;
        const ifr = document.createElement("iframe");
        ifr.src = "about:blank";
        document.body.appendChild(ifr);
        try {
          iframeRejected = !Boolean(ifr.contentWindow && ifr.contentWindow.niceDesktop);
        } finally {
          ifr.remove();
        }
        const meta = await window.niceDesktop.getAppMeta();
        const presets = await window.niceDesktop.listPresets();
        const hasShortcutChrome = Boolean(document.querySelector(
          '.kbd, .rail-legend, .statusbar, [aria-label="Keyboard shortcuts"]',
        ));
        const workbenchFillsWindow = Math.abs(document.querySelector(".workbench").getBoundingClientRect().bottom
          - window.innerHeight) < 1;
        const studioRendered = Boolean(document.querySelector(".studio-workspace"));
        return {
          hasBridge,
          fetchBlockedByCspOrProtocol,
          iframeRejected,
          studioRendered,
          presetsCount: presets.length,
          hasShortcutChrome,
          workbenchFillsWindow,
          origin: window.location.origin,
          meta,
        };
      })();
    `);

    const reply = await ensureWorkflowClient()?.request<{ pong: boolean; protocol_version: number }>("ping", {});
    if (!reply?.ok || reply.result?.pong !== true || reply.result.protocol_version !== 2) {
      throw new Error("The Mission Studio worker did not respond to ping.");
    }

    process.stdout.write(
      `SMOKE_RESULT:${JSON.stringify({ ...smokeReport, workerPong: true, workerProtocol: reply.result.protocol_version })}\n`,
    );

    if (process.env.NICE_DESKTOP_SMOKE_M2 === "1") {
      const smokeRepoLabel = path.basename(process.env.NICE_DESKTOP_SMOKE_WORKSPACE ?? "");
      const m2Report = await win.webContents.executeJavaScript(`
        (async () => {
          const presets = await window.niceDesktop.listPresets();
          const waitFor = async (read, label) => {
            const deadline = Date.now() + 2500;
            while (Date.now() < deadline) {
              const value = read();
              if (value) return value;
              await new Promise((resolve) => setTimeout(resolve, 30));
            }
            throw new Error("Timed out waiting for " + label);
          };
          const closeModels = async () => {
            document.querySelector('.model-center .mc-header form button').click();
            await waitFor(() => !document.querySelector('.model-center'), "model center dismissal");
          };
          if (${JSON.stringify(!app.isPackaged && Boolean(process.env.NICE_DESKTOP_SMOKE_PRESET_DIR))}) {
            const openPlan = async () => {
              document.querySelector('.draft-stage').click();
              return waitFor(() => document.querySelector('.model-center:modal [data-stage="plan"] select:last-of-type:enabled'),
                "editable planning model");
            };
            const reasoning = await openPlan();
            const presetSelect = document.querySelector('.studio-preset-group select');
            const newPreset = [...document.querySelectorAll('.studio-preset-group button')]
              .find((button) => button.textContent.trim() === "新建预设");
            if (!reasoning || !presetSelect || !newPreset) throw new Error("Preset editor is missing.");
            const choose = (element, value) => {
              element.value = value;
              element.dispatchEvent(new Event("change", { bubbles: true }));
            };
            choose(reasoning, "medium");
            const apply = await waitFor(() => document.querySelector('.mc-footer .btn-primary-pill:enabled'), "model edits");
            apply.click();
            await waitFor(() => !document.querySelector('.model-center'), "models applied");
            newPreset.click();
            const name = await waitFor(() => document.querySelector('.preset-inline-form input'), "preset name input");
            if (document.activeElement !== name) throw new Error("Preset name input did not receive focus.");
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "新建预设冒烟测试");
            name.dispatchEvent(new Event("input", { bubbles: true }));
            const save = await waitFor(() => name.form?.querySelector('button[type="submit"]:enabled'), "preset save button");
            save.click();
            const savedId = await waitFor(() => presetSelect.selectedOptions[0]?.textContent === "新建预设冒烟测试"
              && presetSelect.value, "new selection");
            choose(presetSelect, presets[0].preset_id);
            const original = await openPlan();
            await waitFor(() => original.value === presets[0].stage_models.plan.reasoning_level, "default reasoning");
            await closeModels();
            choose(presetSelect, savedId);
            const restored = await openPlan();
            await waitFor(() => restored.value === "medium", "saved reasoning");
            await closeModels();
          }
          const createButton = document.querySelector('[data-workspace-action="create"]');
          if (!createButton) throw new Error("The New Project button is missing.");
          createButton.click();
          const bindDeadline = Date.now() + 5000;
          while (document.querySelector(".repo-name")?.textContent !== ${JSON.stringify(smokeRepoLabel)}) {
            const banner = document.querySelector(".studio-launch-bar [role=alert]");
            if (banner || Date.now() > bindDeadline) {
              throw new Error("New Project did not bind the empty folder: " + (banner?.textContent ?? "timed out"));
            }
            await new Promise((resolve) => setTimeout(resolve, 40));
          }
          document.querySelector(".model-center-trigger").click();
          const cliPanel = await waitFor(() => document.querySelector(".model-center:modal"), "provider browser");
          if (!["DeepSeek Harness", "OpenCode", "Claude Code"].every(p => cliPanel.textContent.includes(p)))
            throw new Error("Provider status panel does not render all additional providers.");
          if (!cliPanel.querySelector(".mc-rescan")?.textContent.includes("扫描"))
            throw new Error("Provider status controls unavailable.");
          await closeModels();
          let speechRendered = false;
          if (${JSON.stringify(!app.isPackaged && process.env.NICE_DESKTOP_SMOKE_MODEL_SPEECH === "1")}) {
            const wait = async read => {
              const end = Date.now() + 5000;
              for (;;) {
                const value = read();
                if (value) return value;
                if (Date.now() > end) throw new Error("Model speech fixture did not render: " + document.body.innerText);
                await new Promise(resolve => setTimeout(resolve, 30));
              }
            };
            const tab = await wait(() => document.querySelector('[role="tab"][id$="-wf-tab-events"]'));
            tab.click();
            const row = await wait(() => document.querySelector(".wf-speech-row"));
            const time = row.querySelector("time");
            const expected = new Date("2026-12-10T23:59:01.123Z").toLocaleString(undefined, {
              year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
            });
            speechRendered = row.querySelector("strong")?.textContent === "fixture-model"
              && row.querySelector("p")?.textContent === "真实发言：已检查。"
              && time?.title === expected && !!time.textContent && expected.includes(time.textContent)
              && document.querySelectorAll(".wf-speech-row").length === 1;
          }
          const repeated = await window.niceDesktop.selectWorkspaceDialog("create");
          const ws = await window.niceDesktop.selectWorkspaceDialog();
          if (!ws.workspace) throw new Error("Failed to bind smoke workspace: " + JSON.stringify(ws.error));
          const launch = await window.niceDesktop.launchMission({
            workspace_handle: ws.workspace.workspace_handle,
            goal: "Verify unified DAG smoke mission pipeline",
            stage_models: presets[0].stage_models,
            workflow: presets[0].workflow,
            pause_after_plan_approved: true,
            gate_commands: [["python", "-c", "print('smoke gate ok')"]],
            mock_mode: true,
            mock_scenario: "plan_rework_once",
          });
          if (!launch.ok || !launch.mission) throw new Error("Launch failed: " + JSON.stringify(launch.error));
          const missionHandle = launch.mission.summary.mission_handle;

          const pollUntil = async (pred, label, timeoutMs = 15000) => {
            const deadline = Date.now() + timeoutMs;
            while (Date.now() < deadline) {
              const res = await window.niceDesktop.getMissionDetail(missionHandle);
              if (res.ok && res.mission && pred(res.mission)) {
                return res.mission;
              }
              await new Promise((r) => setTimeout(r, 60));
            }
            const last = await window.niceDesktop.getMissionDetail(missionHandle);
            throw new Error("Timed out waiting for " + label + "; last=" + JSON.stringify(last));
          };

          const pausedAtPlan = await pollUntil(
            (d) =>
              Boolean(
                d.workflow_run?.nodes?.some(
                  (n) => n.node_id === "node_plan_review" && n.status === "awaiting_human" && n.attempt_no >= 2,
                ),
              ),
            "plan_checkpoint_after_rework",
          );
          const staleAttempt = await window.niceDesktop.confirmWorkflowCheckpoint({
            mission_handle: missionHandle,
            node_id: "node_plan_review",
            attempt_no: 2,
            owner_generation: pausedAtPlan.summary.owner_generation + 99,
            action: "continue",
          });
          const continued = await window.niceDesktop.confirmWorkflowCheckpoint({
            mission_handle: missionHandle,
            node_id: "node_plan_review",
            attempt_no: 2,
            owner_generation: pausedAtPlan.summary.owner_generation,
            action: "continue",
          });
          if (!continued.ok) {
            throw new Error("confirmWorkflowCheckpoint failed: " + JSON.stringify(continued));
          }
          const readyMerge = await pollUntil(
            (d) => Boolean(d.workflow_run?.candidates?.some((c) => c.ready_to_merge && c.pending_merge_confirmation)),
            "candidate_ready_to_merge",
          );
          const cand = readyMerge.workflow_run.candidates.find((c) => c.ready_to_merge && c.pending_merge_confirmation);
          const snap = cand.pending_merge_confirmation;
          const tamperedReceiptAttempt = await window.niceDesktop.confirmWorkflowCandidateMerge({
            mission_handle: missionHandle,
            mission_id: snap.mission_id,
            candidate_id: snap.candidate_id,
            owner_generation: snap.owner_generation,
            receipt_id: "rev_tampered",
            binding_snapshot_sha256: snap.binding_snapshot_sha256,
            target_base_commit_sha: snap.target_base_commit_sha,
            candidate_ref: snap.candidate_ref,
            reviewed_candidate_sha: snap.reviewed_candidate_sha,
            target_ref: snap.target_ref,
            old_target_sha: snap.old_target_sha,
            diff_sha256: snap.diff_sha256,
            gate_receipt_ids_sha256: snap.gate_receipt_ids_sha256,
          });
          const merged = await window.niceDesktop.confirmWorkflowCandidateMerge({
            mission_handle: missionHandle,
            mission_id: snap.mission_id,
            candidate_id: snap.candidate_id,
            owner_generation: snap.owner_generation,
            receipt_id: snap.receipt_id,
            binding_snapshot_sha256: snap.binding_snapshot_sha256,
            target_base_commit_sha: snap.target_base_commit_sha,
            candidate_ref: snap.candidate_ref,
            reviewed_candidate_sha: snap.reviewed_candidate_sha,
            target_ref: snap.target_ref,
            old_target_sha: snap.old_target_sha,
            diff_sha256: snap.diff_sha256,
            gate_receipt_ids_sha256: snap.gate_receipt_ids_sha256,
          });
          return {
            presetsCount: presets.length,
            createAgainError: repeated.error?.code ?? null,
            workspaceHandle: ws.workspace.workspace_handle,
            speechRendered,
            launchOk: launch.ok,
            approvalOk: Boolean(continued.ok),
            staleRejectedCode: staleAttempt.error?.code ?? null,
            tamperedReceiptRejectedCode: tamperedReceiptAttempt.error?.code ?? null,
            mergeOk: Boolean(merged?.ok && merged?.merged),
            finalStatus: merged?.mission?.summary?.status ?? null,
          };
        })();
      `);
      process.stdout.write(`SMOKE_M2_RESULT:${JSON.stringify(m2Report)}\n`);
    }
  } catch (err) {
    process.stderr.write(`SMOKE_ERROR:${String(err)}\n`);
    await Promise.allSettled([workflowClient?.shutdown()]);
    app.exit(1);
    return;
  }
  await Promise.allSettled([workflowClient?.shutdown()]);
  app.exit(0);
}

let shutdownStarted = false;
app.on("before-quit", (event) => {
  if (shutdownStarted || !workflowClient) {
    return;
  }
  event.preventDefault();
  shutdownStarted = true;
  void Promise.allSettled([workflowClient?.shutdown()]).finally(() => {
    app.quit();
  });
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") {
    app.quit();
  }
});

import { ACTIVE_PROVIDERS } from "../src/shared/types";
import { approvalChangedDuringRead } from "../src/shared/types";
import fs from "node:fs";
import path from "node:path";
import type {
  ApprovalPromptDto,
  AuthorizeCandidateProtectedPathsRequest,
  BoundWorkspaceInfo,
  BridgeErrorPayload,
  ConfirmCandidateMergeRequest,
  ConfirmWorkflowCheckpointRequest,
  LaunchMissionRequest,
  MissionDetailDto,
  MissionPreset,
  MissionRecoveryAction,
  MissionRecoveryRequest,
  MissionSummaryDto,
  RecoverWorkflowWriteNodeRequest,
  ResolveApprovalRequest,
  ResumeWorkflowQuotaNodeRequest,
  RevokeProjectPolicyRequest,
  SavePresetRequest,
  SignProjectPolicyRequest,
  StageId,
  StageModelSelection,
  WorkflowCandidateDto,
  WorkflowCandidateMergeSnapshotDto,
  WorkflowCheckpointAction,
  WorkflowGraphDto,
} from "../src/shared/types";
import {
  isValidGitShaHex,
  isValidModelId,
  isValidOpaqueHandle,
  isValidSafeInt,
  isValidSha256Hex,
} from "../src/shared/types";
import {
  deriveStageModelsFromWorkflow,
  hasConflictingStageModels,
  isStandardFourStageGraph,
  parseWorkflowGraphDetailed,
  stageModelsToWorkflowGraph,
  WORKFLOW_NODE_ID_RE,
} from "../src/shared/workflowGraph";

export const APP_SCHEME = "nice-app";
export const APP_HOST = "app";
export const APP_ORIGIN = `${APP_SCHEME}://${APP_HOST}/`;

export const PRODUCTION_CSP = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self'",
  "img-src 'self' data:",
  "font-src 'self'",
  "connect-src 'none'",
  "object-src 'none'",
  "frame-ancestors 'none'",
  "base-uri 'none'",
  "form-action 'none'",
].join("; ");

export function buildDevCsp(devOrigin: string): string {
  const wsOrigin = devOrigin.replace(/^http/i, "ws");
  return [
    "default-src 'self'",
    `script-src 'self' 'unsafe-inline' ${devOrigin}`,
    `style-src 'self' 'unsafe-inline' ${devOrigin}`,
    `img-src 'self' data: ${devOrigin}`,
    `font-src 'self' ${devOrigin}`,
    `connect-src ${devOrigin} ${wsOrigin}`,
    "object-src 'none'",
    "frame-ancestors 'none'",
    "base-uri 'none'",
    "form-action 'none'",
  ].join("; ");
}

const MIME_BY_EXT: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".woff2": "font/woff2",
  ".json": "application/json; charset=utf-8",
};

export function resolveSafeDistFile(
  distRoot: string,
  requestUrl: string,
): { ok: true; filePath: string; mimeType: string } | { ok: false; status: number } {
  let parsed: URL;
  try {
    parsed = new URL(requestUrl);
  } catch {
    return { ok: false, status: 400 };
  }
  if (parsed.protocol !== `${APP_SCHEME}:` || parsed.hostname !== APP_HOST) {
    return { ok: false, status: 403 };
  }
  let decodedPath: string;
  try {
    decodedPath = decodeURIComponent(parsed.pathname);
  } catch {
    return { ok: false, status: 400 };
  }
  if (decodedPath.includes("\0")) {
    return { ok: false, status: 403 };
  }
  const normalizedRel = decodedPath.replace(/^\/+/, "") || "index.html";
  const segments = normalizedRel.split("/");
  if (segments.some((seg) => seg === "" || seg === "." || seg === "..")) {
    return { ok: false, status: 403 };
  }

  let canonicalRoot: string;
  try {
    canonicalRoot = fs.realpathSync(path.resolve(distRoot));
  } catch {
    return { ok: false, status: 404 };
  }
  const candidate = path.resolve(canonicalRoot, ...segments);
  const relCheck = path.relative(canonicalRoot, candidate);
  if (relCheck.startsWith("..") || path.isAbsolute(relCheck)) {
    return { ok: false, status: 403 };
  }

  let canonicalTarget: string;
  try {
    canonicalTarget = fs.realpathSync(candidate);
    const stat = fs.statSync(canonicalTarget);
    if (!stat.isFile()) {
      return { ok: false, status: 403 };
    }
  } catch {
    return { ok: false, status: 404 };
  }

  const realRel = path.relative(canonicalRoot, canonicalTarget);
  if (realRel.startsWith("..") || path.isAbsolute(realRel)) {
    return { ok: false, status: 403 };
  }
  const ext = path.extname(canonicalTarget).toLowerCase();
  const mimeType = MIME_BY_EXT[ext];
  if (!mimeType) {
    return { ok: false, status: 403 };
  }
  return { ok: true, filePath: canonicalTarget, mimeType };
}

export function isTrustedNavigationUrl(targetUrl: string, trustedPrefix: string): boolean {
  try {
    const parsed = new URL(targetUrl);
    const base = new URL(trustedPrefix);
    if (!base.protocol || !base.hostname) {
      return false;
    }
    if (parsed.protocol !== base.protocol) {
      return false;
    }
    if (parsed.hostname.toLowerCase() !== base.hostname.toLowerCase()) {
      return false;
    }
    if (parsed.port !== base.port) {
      return false;
    }
    return true;
  } catch {
    return false;
  }
}

export interface IpcEventLike {
  sender: unknown;
  senderFrame: { url?: string } | null;
}

export interface WindowOwnerLike<W> {
  isDestroyed: () => boolean;
  webContents: {
    mainFrame: unknown;
  };
  fromWebContents: (sender: unknown) => W | null;
}

export function validateIpcSender<W extends { isDestroyed: () => boolean; webContents: { mainFrame: unknown } }>(
  event: IpcEventLike,
  mainWindow: W | null,
  fromWebContents: (sender: unknown) => W | null,
  trustedPrefix: string,
): boolean {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return false;
  }
  if (fromWebContents(event.sender) !== mainWindow) {
    return false;
  }
  if (!event.senderFrame || event.senderFrame !== mainWindow.webContents.mainFrame) {
    return false;
  }
  const frameUrl = event.senderFrame.url;
  if (typeof frameUrl !== "string" || !isTrustedNavigationUrl(frameUrl, trustedPrefix)) {
    return false;
  }
  return true;
}

/* ========================= Mission Presets & Workflow Security ========================= */

export const STAGE_IDS: readonly StageId[] = ["plan", "plan_review", "implement", "code_review"];
const VALID_PROVIDERS = new Set<string>(ACTIVE_PROVIDERS);
const VALID_REASONING = new Set(["off", "low", "medium", "high", "xhigh", "max", "ultra"]);
const VALID_RECOVERY_ACTIONS = new Set<MissionRecoveryAction>(["resume", "force_takeover", "abort"]);
const VALID_CHECKPOINT_ACTIONS = new Set<WorkflowCheckpointAction>(["continue", "rework", "abort"]);
const PRESET_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

const DEFAULT_STAGE_MODELS_PRESET: Record<StageId, StageModelSelection> = {
  plan: { provider: "antigravity", native_model: "gemini-4-neon", reasoning_level: "high" },
  plan_review: { provider: "codex", native_model: "gpt-6.2-sol", reasoning_level: "high" },
  implement: { provider: "antigravity", native_model: "gemini-4-hydrogen", reasoning_level: "medium" },
  code_review: { provider: "codex", native_model: "gpt-6.2-sol", reasoning_level: "high" },
};

export const DEFAULT_BUILT_IN_PRESET: MissionPreset = {
  preset_id: "default-three-model-loop",
  name: "默认四阶段协作 (Neon → Sol → Hydrogen → Sol)",
  stage_models: DEFAULT_STAGE_MODELS_PRESET,
  workflow_version: 2,
  workflow: stageModelsToWorkflowGraph(DEFAULT_STAGE_MODELS_PRESET),
  created_at: "2026-12-04T00:00:00Z",
  updated_at: "2026-12-04T00:00:00Z",
};

export function validateStageModelSelection(value: unknown): StageModelSelection | null {
  if (!value || typeof value !== "object") {
    return null;
  }
  const obj = value as Record<string, unknown>;
  if (typeof obj.provider !== "string" || !VALID_PROVIDERS.has(obj.provider)) {
    return null;
  }
  if (!isValidModelId(obj.native_model)) {
    return null;
  }
  if (typeof obj.reasoning_level !== "string" || !VALID_REASONING.has(obj.reasoning_level)) {
    return null;
  }
  return {
    provider: obj.provider as StageModelSelection["provider"],
    native_model: obj.native_model,
    reasoning_level: obj.reasoning_level,
    ...(typeof obj.is_custom === "boolean" ? { is_custom: obj.is_custom } : {}),
  };
}

export function validateStageModelsMap(value: unknown): Record<StageId, StageModelSelection> | null {
  if (!value || typeof value !== "object") {
    return null;
  }
  const raw = value as Record<string, unknown>;
  const out: Partial<Record<StageId, StageModelSelection>> = {};
  for (const stage of STAGE_IDS) {
    const valid = validateStageModelSelection(raw[stage]);
    if (!valid) {
      return null;
    }
    out[stage] = valid;
  }
  return out as Record<StageId, StageModelSelection>;
}

export function validatePresetRecord(value: unknown): MissionPreset | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const obj = value as Record<string, unknown>;
  if (typeof obj.preset_id !== "string" || !PRESET_ID_RE.test(obj.preset_id)) {
    return null;
  }
  if (typeof obj.name !== "string") {
    return null;
  }
  const name = obj.name.trim();
  if (name.length === 0 || name.length > 80) {
    return null;
  }
  const stage_models = validateStageModelsMap(obj.stage_models);
  if (!stage_models) {
    return null;
  }

  const declaredVersion = obj.workflow_version;
  if (declaredVersion !== undefined && declaredVersion !== 1 && declaredVersion !== 2) {
    return null;
  }

  let workflow: MissionPreset["workflow"];
  let workflow_version: 1 | 2;

  if (declaredVersion === 2 || obj.workflow !== undefined) {
    // Explicit v2 records (or any record carrying a workflow payload) MUST validate strictly — never silently coerce to v1.
    const parsed = parseWorkflowGraphDetailed(obj.workflow);
    if (!parsed.ok) {
      return null;
    }
    if (hasConflictingStageModels(parsed.graph, stage_models)) {
      return null;
    }
    workflow = parsed.graph;
    workflow_version = 2;
  } else {
    // Explicit v1 record (workflow_version is undefined or 1, and no workflow payload): deterministic linear template map.
    workflow = stageModelsToWorkflowGraph(stage_models);
    workflow_version = 1;
  }

  const normalizedStageModels =
    workflow_version === 2 ? deriveStageModelsFromWorkflow(workflow, stage_models) : stage_models;

  const created_at = typeof obj.created_at === "string" ? obj.created_at : new Date().toISOString();
  const updated_at = typeof obj.updated_at === "string" ? obj.updated_at : created_at;
  return {
    preset_id: obj.preset_id,
    name,
    stage_models: normalizedStageModels,
    workflow_version,
    workflow,
    created_at,
    updated_at,
  };
}

export class MissionPresetStore {
  private readonly filePath: string;

  constructor(userDataDir: string, fileName = "mission-presets.json") {
    this.filePath = path.join(path.resolve(userDataDir), fileName);
  }

  public getFilePath(): string {
    return this.filePath;
  }

  private readStoreFile(): { ok: true; presets: MissionPreset[] } | { ok: false; error: BridgeErrorPayload } {
    let raw: string;
    try {
      raw = fs.readFileSync(this.filePath, "utf8");
    } catch (err) {
      const code = (err as NodeJS.ErrnoException)?.code;
      if (code === "ENOENT") {
        return { ok: true, presets: [structuredClone(DEFAULT_BUILT_IN_PRESET)] };
      }
      return { ok: false, error: { code: "PRESET_READ_FAILED", message: "Unable to read preset store file." } };
    }

    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return { ok: false, error: { code: "PRESET_CORRUPT", message: "Preset store JSON is malformed; refusing to overwrite." } };
    }

    let items: unknown[] = [];
    if (Array.isArray(parsed)) {
      items = parsed;
    } else if (parsed && typeof parsed === "object") {
      const container = parsed as { schema_version?: unknown; presets?: unknown };
      const sv = container.schema_version;
      // Only accept explicit v1/v2 store schemas (or legacy objects without schema_version).
      if (sv !== undefined && sv !== 1 && sv !== 2) {
        return {
          ok: false,
          error: {
            code: "UNSUPPORTED_SCHEMA_VERSION",
            message: `Unsupported preset store schema_version (${String(sv)}); refusing to overwrite.`,
          },
        };
      }
      if (Array.isArray(container.presets)) {
        items = container.presets;
      }
    } else {
      return { ok: false, error: { code: "PRESET_CORRUPT", message: "Preset store structure is invalid." } };
    }

    const valid: MissionPreset[] = [];
    const seen = new Set<string>();
    for (const item of items) {
      const checked = validatePresetRecord(item);
      if (checked && !seen.has(checked.preset_id)) {
        seen.add(checked.preset_id);
        valid.push(checked);
      }
    }
    if (!seen.has(DEFAULT_BUILT_IN_PRESET.preset_id)) {
      valid.unshift(structuredClone(DEFAULT_BUILT_IN_PRESET));
    }
    return { ok: true, presets: valid };
  }

  public list(): MissionPreset[] {
    const res = this.readStoreFile();
    return res.ok ? res.presets : [structuredClone(DEFAULT_BUILT_IN_PRESET)];
  }

  public save(req: SavePresetRequest): { ok: true; preset: MissionPreset } | { ok: false; error: BridgeErrorPayload } {
    if (!req || typeof req !== "object") {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid preset payload." } };
    }
    const name = typeof req.name === "string" ? req.name.trim() : "";
    if (name.length === 0 || name.length > 80) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Preset name must be 1 to 80 characters." } };
    }
    let workflow = null as MissionPreset["workflow"] | null;
    let stageModels = validateStageModelsMap(req.stage_models);

    if (req.workflow_version !== undefined && req.workflow_version !== 1 && req.workflow_version !== 2) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Unsupported workflow_version." } };
    }

    if (req.workflow_version === 2 || req.workflow !== undefined) {
      const parsedWorkflow = parseWorkflowGraphDetailed(req.workflow);
      if (!parsedWorkflow.ok) {
        return {
          ok: false,
          error: { code: parsedWorkflow.code, message: parsedWorkflow.message },
        };
      }
      if (stageModels && hasConflictingStageModels(parsedWorkflow.graph, stageModels)) {
        return {
          ok: false,
          error: {
            code: "INVALID_ARGS",
            message: "工作流节点模型与 stage_models 冲突，请保持一致后再保存。",
          },
        };
      }
      workflow = parsedWorkflow.graph;
      stageModels = deriveStageModelsFromWorkflow(
        parsedWorkflow.graph,
        stageModels ?? DEFAULT_BUILT_IN_PRESET.stage_models,
      );
    } else {
      if (!stageModels) {
        return {
          ok: false,
          error: { code: "INVALID_ARGS", message: "All 4 stage model selections must be valid." },
        };
      }
      workflow = stageModelsToWorkflowGraph(stageModels);
    }

    const existingRead = this.readStoreFile();
    if (!existingRead.ok) {
      return { ok: false, error: existingRead.error };
    }
    const existing = existingRead.presets;
    const now = new Date().toISOString();
    let presetId = typeof req.preset_id === "string" ? req.preset_id.trim() : "";
    if (presetId.length > 0) {
      if (!PRESET_ID_RE.test(presetId)) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid preset_id format." } };
      }
      if (presetId === DEFAULT_BUILT_IN_PRESET.preset_id) {
        presetId = `custom-${Date.now()}`;
      }
    } else {
      presetId = `preset-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    }

    const idx = existing.findIndex((p) => p.preset_id === presetId);
    const saved: MissionPreset = {
      preset_id: presetId,
      name,
      stage_models: stageModels,
      workflow_version: 2,
      workflow,
      created_at: idx >= 0 ? existing[idx].created_at : now,
      updated_at: now,
    };

    const nextList = idx >= 0 ? existing.map((p, i) => (i === idx ? saved : p)) : [...existing, saved];
    this.atomicWrite(nextList);
    return { ok: true, preset: saved };
  }

  public remove(presetId: string): { ok: true } | { ok: false; error: BridgeErrorPayload } {
    if (!PRESET_ID_RE.test(presetId)) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid preset_id." } };
    }
    if (presetId === DEFAULT_BUILT_IN_PRESET.preset_id) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Built-in default preset cannot be deleted." } };
    }
    const existingRead = this.readStoreFile();
    if (!existingRead.ok) {
      return { ok: false, error: existingRead.error };
    }
    const next = existingRead.presets.filter((p) => p.preset_id !== presetId);
    this.atomicWrite(next);
    return { ok: true };
  }

  private atomicWrite(presets: MissionPreset[]): void {
    const dir = path.dirname(this.filePath);
    fs.mkdirSync(dir, { recursive: true });
    const tmpPath = `${this.filePath}.tmp.${process.pid}.${Date.now()}`;
    const payload = JSON.stringify({ schema_version: 2, presets }, null, 2);
    let fd: number | null = null;
    try {
      fd = fs.openSync(tmpPath, "w", 0o600);
      fs.writeFileSync(fd, payload, "utf8");
      fs.fsyncSync(fd);
      fs.closeSync(fd);
      fd = null;
      fs.renameSync(tmpPath, this.filePath);
    } catch (err) {
      if (fd !== null) {
        try {
          fs.closeSync(fd);
        } catch {
          // ignore
        }
      }
      try {
        if (fs.existsSync(tmpPath)) {
          fs.unlinkSync(tmpPath);
        }
      } catch {
        // ignore
      }
      throw err;
    }
  }
}

export interface RegisteredWorkspace {
  workspaceHandle: string;
  repoRoot: string;
  info: BoundWorkspaceInfo;
}

export interface RegisteredMission {
  missionHandle: string;
  missionId: string;
  workspaceHandle: string;
  ownerGeneration: number;
  summary: MissionSummaryDto;
  detail: MissionDetailDto | null;
}

export interface RegisteredApproval {
  approvalHandle: string;
  approvalId: string;
  missionHandle: string;
  missionId: string;
  ownerGeneration: number;
  operationSummarySha256: string;
  prompt: ApprovalPromptDto;
}

export class WorkflowStateRegistry {
  private workspaceSeq = 0;
  private missionSeq = 0;
  private approvalSeq = 0;

  private readonly workspacesByHandle = new Map<string, RegisteredWorkspace>();
  private readonly workspaceHandleByRoot = new Map<string, string>();
  private readonly missionsByHandle = new Map<string, RegisteredMission>();
  private readonly missionHandleById = new Map<string, string>();
  private readonly approvalsByHandle = new Map<string, RegisteredApproval>();
  private readonly approvalHandleById = new Map<string, string>();

  // A reservation labels Worker responses but cannot authorize IPC before bind succeeds.
  public reserveWorkspaceHandle(repoRoot: string): string {
    const resolvedRoot = path.resolve(repoRoot);
    const existing = this.workspaceHandleByRoot.get(resolvedRoot);
    if (existing) return existing;
    const handle = `w_${++this.workspaceSeq}`;
    this.workspaceHandleByRoot.set(resolvedRoot, handle);
    return handle;
  }

  public registerWorkspace(repoRoot: string, rawInfo: Omit<BoundWorkspaceInfo, "workspace_handle">): BoundWorkspaceInfo {
    const resolvedRoot = path.resolve(repoRoot);
    const workspaceHandle = this.reserveWorkspaceHandle(resolvedRoot);
    const info: BoundWorkspaceInfo = {
      ...rawInfo,
      workspace_handle: workspaceHandle,
    };
    this.workspacesByHandle.set(workspaceHandle, {
      workspaceHandle,
      repoRoot: resolvedRoot,
      info,
    });
    return info;
  }

  public getWorkspaceRoot(workspaceHandle: unknown): string | null {
    if (!isValidOpaqueHandle(workspaceHandle, "w")) {
      return null;
    }
    return this.workspacesByHandle.get(workspaceHandle)?.repoRoot ?? null;
  }

  public getWorkspace(workspaceHandle: unknown): RegisteredWorkspace | null {
    if (!isValidOpaqueHandle(workspaceHandle, "w")) {
      return null;
    }
    return this.workspacesByHandle.get(workspaceHandle) ?? null;
  }

  public registerMissionSummary(summary: Omit<MissionSummaryDto, "mission_handle"> & { mission_handle?: string }): MissionSummaryDto | undefined {
    let missionHandle = this.missionHandleById.get(summary.mission_id);
    if (!missionHandle) {
      missionHandle =
        summary.mission_handle && isValidOpaqueHandle(summary.mission_handle, "m")
          ? summary.mission_handle
          : `m_${++this.missionSeq}`;
      this.missionHandleById.set(summary.mission_id, missionHandle);
    }
    const prev = this.missionsByHandle.get(missionHandle);
    if (prev && summary.owner_generation < prev.ownerGeneration) {
      // A newer standalone approval can fence this summary before its own snapshot arrives.
      return prev.summary.owner_generation === prev.ownerGeneration ? prev.summary : undefined;
    }
    const sameGeneration = prev?.summary.owner_generation === summary.owner_generation;
    const isDag =
      summary.workflow_is_dag ??
      prev?.summary.workflow_is_dag ??
      Boolean(prev?.detail?.workflow_run);
    const normalized: MissionSummaryDto = {
      ...summary,
      mission_handle: missionHandle,
      ...(isDag ? { workflow_is_dag: true } : {}),
      ...(summary.plan_summary !== undefined
        ? {}
        : sameGeneration && prev?.summary.plan_summary !== undefined
          ? { plan_summary: prev.summary.plan_summary }
          : {}),
    };
    this.missionsByHandle.set(missionHandle, {
      missionHandle,
      missionId: summary.mission_id,
      workspaceHandle: summary.workspace_handle,
      ownerGeneration: summary.owner_generation,
      summary: normalized,
      detail: sameGeneration && prev?.detail ? { ...prev.detail, summary: normalized } : null,
    });
    return normalized;
  }

  public registerMissionDetail(detail: MissionDetailDto): MissionDetailDto | undefined {
    const handle = this.missionHandleById.get(detail.summary.mission_id);
    const prev = handle ? this.missionsByHandle.get(handle) : undefined;
    // Reject before normalizing the summary, indexing approvals, or emitting the detail.
    if (prev && detail.summary.owner_generation < prev.ownerGeneration) return undefined;
    const summaryInput =
      detail.workflow_run && detail.summary.workflow_is_dag === undefined
        ? { ...detail.summary, workflow_is_dag: true }
        : detail.summary;
    const summary = this.registerMissionSummary(summaryInput);
    if (!summary) return undefined;
    const missionHandle = summary.mission_handle;
    const events = detail.events.map((ev) => ({ ...ev, mission_handle: missionHandle }));
    const incomingApproval = detail.pending_approval?.owner_generation === summary.owner_generation
      ? detail.pending_approval : null;
    for (const [h, aRec] of Array.from(this.approvalsByHandle.entries())) {
      if (
        aRec.missionId === summary.mission_id &&
        (!incomingApproval || incomingApproval.approval_id !== aRec.approvalId)
      ) {
        this.approvalsByHandle.delete(h);
      }
    }
    const pendingApproval = incomingApproval ? this.registerApprovalPrompt(incomingApproval, missionHandle) ?? null : null;

    const normalized: MissionDetailDto = {
      ...detail,
      summary,
      events,
      pending_approval: pendingApproval,
    };
    const rec = this.missionsByHandle.get(missionHandle)!;
    rec.detail = normalized;
    return normalized;
  }

  public registerReadMissionDetail(detail: MissionDetailDto, before: MissionDetailDto | null | undefined): MissionDetailDto | undefined {
    const handle = this.missionHandleById.get(detail.summary.mission_id);
    const current = handle ? this.missionsByHandle.get(handle)?.detail : null;
    if (handle && current && approvalChangedDuringRead(before, current, {
      ...detail, summary: { ...detail.summary, mission_handle: handle },
    })) return current;
    return this.registerRpcMissionDetail(detail);
  }

  // Successful actions remain successful even when their reply carries an obsolete projection.
  public registerRpcMissionDetail(detail: MissionDetailDto): MissionDetailDto | undefined {
    const incoming = this.registerMissionDetail(detail);
    if (incoming) return incoming;
    const handle = this.missionHandleById.get(detail.summary.mission_id);
    return handle ? this.missionsByHandle.get(handle)?.detail ?? undefined : undefined;
  }

  public registerApprovalPrompt(prompt: ApprovalPromptDto, forcedMissionHandle?: string): ApprovalPromptDto | undefined {
    const missionHandle = forcedMissionHandle ?? this.missionHandleById.get(prompt.mission_id) ?? prompt.mission_handle;
    const missionRec = this.missionsByHandle.get(missionHandle);
    if (missionRec && prompt.owner_generation < missionRec.ownerGeneration) return undefined;
    let approvalHandle = this.approvalHandleById.get(prompt.approval_id);
    if (!approvalHandle) {
      approvalHandle =
        prompt.approval_handle && isValidOpaqueHandle(prompt.approval_handle, "a")
          ? prompt.approval_handle
          : `a_${++this.approvalSeq}`;
      this.approvalHandleById.set(prompt.approval_id, approvalHandle);
    }
    const normalized: ApprovalPromptDto = {
      ...prompt,
      approval_handle: approvalHandle,
      mission_handle: missionHandle,
    };
    this.approvalsByHandle.set(approvalHandle, {
      approvalHandle,
      approvalId: prompt.approval_id,
      missionHandle,
      missionId: prompt.mission_id,
      ownerGeneration: prompt.owner_generation,
      operationSummarySha256: prompt.operation_summary_sha256,
      prompt: normalized,
    });
    if (missionRec) {
      if (prompt.owner_generation > missionRec.ownerGeneration) missionRec.detail = null;
      missionRec.ownerGeneration = prompt.owner_generation;
      if (missionRec.detail) {
        missionRec.detail = { ...missionRec.detail, pending_approval: normalized };
      }
    }
    return normalized;
  }

  public resolveMissionId(missionHandle: unknown): string | null {
    if (!isValidOpaqueHandle(missionHandle, "m")) {
      return null;
    }
    return this.missionsByHandle.get(missionHandle)?.missionId ?? null;
  }

  public resolveMissionHandleById(missionId: string): string | null {
    return this.missionHandleById.get(missionId) ?? null;
  }

  public clearAnsweredApproval(req: ResolveApprovalRequest): void {
    this.approvalsByHandle.delete(req.approval_handle);
    const mission = this.missionsByHandle.get(req.mission_handle);
    if (mission?.detail?.pending_approval?.approval_handle === req.approval_handle) {
      mission.detail = { ...mission.detail, pending_approval: null };
    }
  }

  public verifyApprovalGateInput(
    req: ResolveApprovalRequest,
  ): { ok: true; record: RegisteredApproval } | { ok: false; error: BridgeErrorPayload } {
    if (
      !req ||
      typeof req !== "object" ||
      !isValidOpaqueHandle(req.approval_handle, "a") ||
      !isValidOpaqueHandle(req.mission_handle, "m") ||
      !isValidSafeInt(req.owner_generation, 1) ||
      !isValidSha256Hex(req.operation_summary_sha256) ||
      (req.decision !== "approve" && req.decision !== "deny")
    ) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid approval authorization payload." } };
    }
    const approval = this.approvalsByHandle.get(req.approval_handle);
    const mission = this.missionsByHandle.get(req.mission_handle);
    if (!approval || !mission) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Approval or mission handle is unknown." } };
    }
    if (approval.missionHandle !== req.mission_handle || approval.missionId !== req.mission_id || mission.missionId !== req.mission_id) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Approval handle does not match mission." } };
    }
    if (req.owner_generation !== mission.ownerGeneration || req.owner_generation !== approval.ownerGeneration) {
      return {
        ok: false,
        error: {
          code: "STALE_GENERATION",
          message: `Stale owner_generation (${req.owner_generation} vs ${mission.ownerGeneration}).`,
        },
      };
    }
    if (req.operation_summary_sha256.toLowerCase() !== approval.operationSummarySha256.toLowerCase()) {
      return {
        ok: false,
        error: { code: "HASH_MISMATCH", message: "operation_summary_sha256 does not match pending approval." },
      };
    }
    const activePending = mission.detail?.pending_approval ?? null;
    if (
      !activePending ||
      activePending.approval_id !== approval.approvalId ||
      activePending.approval_handle !== req.approval_handle ||
      activePending.owner_generation !== approval.ownerGeneration ||
      activePending.operation_summary_sha256.toLowerCase() !== req.operation_summary_sha256.toLowerCase()
    ) {
      return {
        ok: false,
        error: {
          code: "APPROVAL_NOT_ACTIVE",
          message: "Approval is expired, superseded, or no longer the active pending approval for this mission.",
        },
      };
    }
    return { ok: true, record: approval };
  }

  public verifyCheckpointInput(
    req: ConfirmWorkflowCheckpointRequest,
  ): { ok: true; mission: RegisteredMission } | { ok: false; error: BridgeErrorPayload } {
    if (
      !req ||
      typeof req !== "object" ||
      !isValidOpaqueHandle(req.mission_handle, "m") ||
      !isValidSafeInt(req.owner_generation, 1) ||
      !isValidSafeInt(req.attempt_no, 1) ||
      typeof req.node_id !== "string" ||
      !WORKFLOW_NODE_ID_RE.test(req.node_id) ||
      !VALID_CHECKPOINT_ACTIONS.has(req.action)
    ) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid workflow checkpoint request." } };
    }
    if (req.comment !== undefined && (typeof req.comment !== "string" || req.comment.length > 2000)) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Checkpoint comment must be <= 2000 chars." } };
    }
    const mission = this.missionsByHandle.get(req.mission_handle);
    if (!mission) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
    }
    if (req.owner_generation !== mission.ownerGeneration) {
      return {
        ok: false,
        error: {
          code: "STALE_GENERATION",
          message: `Stale owner_generation (${req.owner_generation} vs ${mission.ownerGeneration}).`,
        },
      };
    }
    return { ok: true, mission };
  }

  public verifyQuotaResumeInput(
    req: ResumeWorkflowQuotaNodeRequest,
  ): { ok: true; mission: RegisteredMission } | { ok: false; error: BridgeErrorPayload } {
    if (
      !req ||
      typeof req !== "object" ||
      !isValidOpaqueHandle(req.mission_handle, "m") ||
      !isValidSafeInt(req.owner_generation, 1) ||
      !isValidSafeInt(req.attempt_no, 1) ||
      typeof req.node_id !== "string" ||
      !WORKFLOW_NODE_ID_RE.test(req.node_id)
    ) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid quota resume request." } };
    }
    if (req.clear_cooldown !== undefined && typeof req.clear_cooldown !== "boolean") {
      return { ok: false, error: { code: "INVALID_ARGS", message: "`clear_cooldown` must be a boolean." } };
    }
    const mission = this.missionsByHandle.get(req.mission_handle);
    if (!mission) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
    }
    if (req.owner_generation !== mission.ownerGeneration) {
      return {
        ok: false,
        error: {
          code: "STALE_GENERATION",
          message: `Stale owner_generation (${req.owner_generation} vs ${mission.ownerGeneration}).`,
        },
      };
    }
    return { ok: true, mission };
  }

  public verifyRecoveryInput(
    req: MissionRecoveryRequest,
  ): { ok: true; mission: RegisteredMission } | { ok: false; error: BridgeErrorPayload } {
    if (
      !req ||
      typeof req !== "object" ||
      !isValidOpaqueHandle(req.mission_handle, "m") ||
      !isValidSafeInt(req.owner_generation, 1) ||
      !VALID_RECOVERY_ACTIONS.has(req.action)
    ) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid mission recovery request." } };
    }
    if (req.action !== "force_takeover" && req.confirm_takeover === true) {
      return {
        ok: false,
        error: { code: "INVALID_ARGS", message: "`confirm_takeover` is only allowed with `force_takeover`." },
      };
    }
    const mission = this.missionsByHandle.get(req.mission_handle);
    if (!mission) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
    }
    if (req.owner_generation !== mission.ownerGeneration) {
      return {
        ok: false,
        error: {
          code: "STALE_GENERATION",
          message: `Stale owner_generation (${req.owner_generation} vs ${mission.ownerGeneration}).`,
        },
      };
    }
    const pauseReason = mission.summary.pause_reason ?? null;
    if (req.action === "force_takeover" && pauseReason !== "OWNER_TREE_EXIT_UNPROVEN") {
      return {
        ok: false,
        error: {
          code: "INVALID_RECOVERY_STATE",
          message: `Force takeover requires pause_reason OWNER_TREE_EXIT_UNPROVEN (current ${pauseReason ?? "none"}).`,
        },
      };
    }
    return { ok: true, mission };
  }

  public getMissionByHandle(missionHandle: unknown): RegisteredMission | null {
    if (!isValidOpaqueHandle(missionHandle, "m")) {
      return null;
    }
    return this.missionsByHandle.get(missionHandle) ?? null;
  }

  public verifyAuthorizeProtectedPathsInput(
    req: AuthorizeCandidateProtectedPathsRequest,
  ): { ok: true; mission: RegisteredMission; candidate: WorkflowCandidateDto } | { ok: false; error: BridgeErrorPayload } {
    if (
      !req ||
      typeof req !== "object" ||
      !isValidOpaqueHandle(req.mission_handle, "m") ||
      typeof req.candidate_id !== "string" ||
      !req.candidate_id.trim() ||
      !isValidSafeInt(req.owner_generation, 1) ||
      typeof req.approved !== "boolean"
    ) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid protected-path authorization payload." } };
    }
    const mission = this.missionsByHandle.get(req.mission_handle);
    if (!mission) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
    }
    if (req.mission_id !== mission.missionId) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "mission_id mismatch." } };
    }
    if (req.owner_generation !== mission.ownerGeneration) {
      return {
        ok: false,
        error: { code: "STALE_GENERATION", message: `Stale owner_generation (${req.owner_generation} vs ${mission.ownerGeneration}).` },
      };
    }
    const allCands = mission.detail?.workflow_run?.candidates ?? [];
    const hasUnresolvedMerge = allCands.some(
      (item) =>
        Boolean(item.has_inflight_merge) ||
        item.merge_authorizations.some((a) => a.status === "executing_git" || a.status === "ref_landed"),
    );
    if (hasUnresolvedMerge) {
      return {
        ok: false,
        error: {
          code: "UNRESOLVED_MERGE_AUTHORIZATION",
          message: "Mission has an unresolved merge authorization (executing_git/ref_landed); reconcile it before merging another candidate.",
        },
      };
    }
    const cand = allCands.find((c) => c.candidate_id === req.candidate_id);
    if (!cand) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: `Candidate "${req.candidate_id}" not found.` } };
    }
    if (req.expected_candidate_head_sha && cand.candidate_head_sha !== req.expected_candidate_head_sha) {
      return { ok: false, error: { code: "HASH_MISMATCH", message: "Candidate HEAD SHA changed." } };
    }
    if (req.expected_target_base_sha && cand.target_base_commit_sha !== req.expected_target_base_sha) {
      return { ok: false, error: { code: "HASH_MISMATCH", message: "Candidate target base SHA changed." } };
    }
    return { ok: true, mission, candidate: cand };
  }

  public verifyConfirmCandidateMergeInput(
    req: ConfirmCandidateMergeRequest,
  ): { ok: true; mission: RegisteredMission; snapshot: WorkflowCandidateMergeSnapshotDto } | { ok: false; error: BridgeErrorPayload } {
    if (
      !req ||
      typeof req !== "object" ||
      !isValidOpaqueHandle(req.mission_handle, "m") ||
      typeof req.candidate_id !== "string" ||
      !req.candidate_id.trim() ||
      !isValidSafeInt(req.owner_generation, 1) ||
      typeof req.receipt_id !== "string" ||
      !req.receipt_id.trim() ||
      !isValidSha256Hex(req.binding_snapshot_sha256) ||
      !isValidGitShaHex(req.target_base_commit_sha) ||
      !isValidGitShaHex(req.reviewed_candidate_sha) ||
      !isValidGitShaHex(req.old_target_sha) ||
      !isValidSha256Hex(req.diff_sha256) ||
      !isValidSha256Hex(req.gate_receipt_ids_sha256) ||
      typeof req.candidate_ref !== "string" ||
      !req.candidate_ref.trim() ||
      typeof req.target_ref !== "string" ||
      !req.target_ref.trim()
    ) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid dual-SHA candidate merge payload." } };
    }
    const mission = this.missionsByHandle.get(req.mission_handle);
    if (!mission) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
    }
    if (req.mission_id !== mission.missionId) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "mission_id mismatch for candidate merge." } };
    }
    if (req.owner_generation !== mission.ownerGeneration) {
      return {
        ok: false,
        error: { code: "STALE_GENERATION", message: `Stale owner_generation (${req.owner_generation} vs ${mission.ownerGeneration}).` },
      };
    }
    const allCands = mission.detail?.workflow_run?.candidates ?? [];
    const hasUnresolvedMerge = allCands.some(
      (item) =>
        Boolean(item.has_inflight_merge) ||
        item.merge_authorizations.some((a) => a.status === "executing_git" || a.status === "ref_landed"),
    );
    if (hasUnresolvedMerge) {
      return {
        ok: false,
        error: {
          code: "UNRESOLVED_MERGE_AUTHORIZATION",
          message: "Mission has an unresolved merge authorization (executing_git/ref_landed); reconcile it before merging another candidate.",
        },
      };
    }
    const cand = allCands.find((c) => c.candidate_id === req.candidate_id);
    const snap = cand?.pending_merge_confirmation ?? null;
    if (!cand || !snap) {
      return { ok: false, error: { code: "MERGE_NOT_READY", message: "Candidate is not ready for merge confirmation." } };
    }
    if (
      req.receipt_id !== snap.receipt_id ||
      req.binding_snapshot_sha256.toLowerCase() !== snap.binding_snapshot_sha256.toLowerCase() ||
      req.target_base_commit_sha.toLowerCase() !== snap.target_base_commit_sha.toLowerCase() ||
      req.candidate_ref !== snap.candidate_ref ||
      req.reviewed_candidate_sha.toLowerCase() !== snap.reviewed_candidate_sha.toLowerCase() ||
      req.target_ref !== snap.target_ref ||
      req.old_target_sha.toLowerCase() !== snap.old_target_sha.toLowerCase() ||
      req.diff_sha256.toLowerCase() !== snap.diff_sha256.toLowerCase() ||
      req.gate_receipt_ids_sha256.toLowerCase() !== snap.gate_receipt_ids_sha256.toLowerCase()
    ) {
      return {
        ok: false,
        error: {
          code: "HASH_MISMATCH",
          message: "Candidate merge snapshot (receipt, binding, SHAs, diff, or gates) no longer matches pending review evidence.",
        },
      };
    }
    return { ok: true, mission, snapshot: snap };
  }

  public verifyRecoverWriteNodeInput(
    req: RecoverWorkflowWriteNodeRequest,
  ):
    | { ok: true; mission: RegisteredMission; nodeRun: NonNullable<NonNullable<MissionDetailDto["workflow_run"]>["nodes"]>[number] }
    | { ok: false; error: BridgeErrorPayload } {
    const validActions = new Set(["adopt_committed_candidate", "commit_and_continue", "retry_clean", "abort"]);
    if (
      !req ||
      typeof req !== "object" ||
      !isValidOpaqueHandle(req.mission_handle, "m") ||
      typeof req.mission_id !== "string" ||
      !req.mission_id.trim() ||
      !isValidSafeInt(req.owner_generation, 1) ||
      typeof req.node_id !== "string" ||
      !WORKFLOW_NODE_ID_RE.test(req.node_id) ||
      !isValidSafeInt(req.attempt_no, 1) ||
      !validActions.has(req.action)
    ) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid write-node recovery payload." } };
    }
    const mission = this.missionsByHandle.get(req.mission_handle);
    if (!mission) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown mission handle." } };
    }
    if (req.mission_id !== mission.missionId) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "mission_id mismatch." } };
    }
    if (req.owner_generation !== mission.ownerGeneration) {
      return {
        ok: false,
        error: {
          code: "STALE_GENERATION",
          message: `Stale owner_generation (${req.owner_generation} vs ${mission.ownerGeneration}).`,
        },
      };
    }
    const nodeRun = mission.detail?.workflow_run?.nodes?.find((n) => n.node_id === req.node_id);
    if (!nodeRun) {
      return { ok: false, error: { code: "UNKNOWN_HANDLE", message: `Node "${req.node_id}" not found.` } };
    }
    if (nodeRun.status !== "paused_unknown") {
      return {
        ok: false,
        error: { code: "INVALID_RECOVERY_STATE", message: `Node "${req.node_id}" is "${nodeRun.status}", expected "paused_unknown".` },
      };
    }
    if (nodeRun.attempt_no !== req.attempt_no) {
      return {
        ok: false,
        error: { code: "STALE_NODE_ATTEMPT", message: `Stale attempt_no (${req.attempt_no} vs ${nodeRun.attempt_no}).` },
      };
    }
    const avail = (nodeRun.conflict_info as { available_actions?: unknown } | undefined)?.available_actions;
    if (Array.isArray(avail) && avail.length > 0 && !avail.includes(req.action)) {
      return {
        ok: false,
        error: { code: "INVALID_RECOVERY_STATE", message: `Action "${req.action}" is not allowed for probe state.` },
      };
    }
    return { ok: true, mission, nodeRun };
  }
}

export function validateLaunchMissionRequest(
  req: unknown,
  registry: WorkflowStateRegistry,
):
  | {
      ok: true;
      repoRoot: string;
      goal: string;
      attachments?: LaunchMissionRequest["attachments"];
      stage_models: Record<StageId, StageModelSelection>;
      pause_after_plan_approved: boolean;
      gate_commands: string[][];
      gate_mode: NonNullable<LaunchMissionRequest["gate_mode"]>;
      gate_source?: "auto" | "manual";
      review_mode?: "light" | "standard" | "strict";
      auto_route_mode?: "off" | "template";
      workflow?: WorkflowGraphDto;
      max_concurrency?: number;
      workflow_source?: "manual" | "auto_route" | "generated";
      enforce_generated_policy?: boolean;
      declared_protected_paths?: string[];
      project_policy_id?: string;
    }
  | { ok: false; error: BridgeErrorPayload } {
  if (!req || typeof req !== "object") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid mission launch payload." } };
  }
  const obj = req as Partial<LaunchMissionRequest>;
  const repoRoot = registry.getWorkspaceRoot(obj.workspace_handle);
  if (!repoRoot) {
    return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown or unbound workspace handle." } };
  }
  const goal = typeof obj.goal === "string" ? obj.goal.trim() : "";
  if (goal.length === 0 || goal.length > 16000) {
    return { ok: false, error: { code: "INVALID_ARGS", message: "Mission goal must be between 1 and 16000 chars." } };
  }
  const files = obj.attachments;
  if (files !== undefined && (!Array.isArray(files) || files.length > 4 ||
      files.some(file => !file || typeof file.name !== "string" || !file.name || file.name.length > 180 ||
        /[\\/\r\n\0]/.test(file.name) || !["image/jpeg", "image/png", "text/plain"].includes(file.mime) ||
        typeof file.data !== "string" || !file.data || file.data.length > 640000 ||
        !/^[A-Za-z0-9+/]+={0,2}$/.test(file.data)) ||
      files.reduce((size, file) => size + file.data.length, 0) > 640000)) {
    return { ok: false, error: { code: "INVALID_ATTACHMENT", message: "附件格式无效或超出限制，请重新添加。" } };
  }
  const stageModels = validateStageModelsMap(obj.stage_models);
  if (!stageModels) {
    return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid stage model selection." } };
  }
  if (obj.gate_mode !== undefined && obj.gate_mode !== "local" && obj.gate_mode !== "strict_offline") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "无效的质量门禁模式。" } };
  }
  if (obj.gate_source !== undefined && obj.gate_source !== "auto" && obj.gate_source !== "manual") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "无效的门禁来源设置。" } };
  }
  const mode = obj.review_mode;
  if (mode !== undefined && mode !== "light" && mode !== "standard" && mode !== "strict") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "验收模式无效。" } };
  }
  if (obj.auto_route_mode !== undefined && obj.auto_route_mode !== "off" && obj.auto_route_mode !== "template") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "无效的自动路由模式。" } };
  }
  if (!Array.isArray(obj.gate_commands) || obj.gate_commands.length > 20) {
    return { ok: false, error: { code: "INVALID_ARGS", message: "gate_commands must be an array (max 20 rows)." } };
  }
  const gateCommands: string[][] = [];
  for (const row of obj.gate_commands) {
    if (!Array.isArray(row) || row.length === 0 || row.length > 64) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Each gate command row must be a non-empty argv array." } };
    }
    if (!row.every((arg) => typeof arg === "string")) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "All gate command arguments must be strings." } };
    }
    if (row[0].trim().length === 0) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Gate executable argv[0] cannot be empty." } };
    }
    // Preserve exact argv strings including explicit empty string arguments at argv[1..].
    gateCommands.push([...row]);
  }

  let validatedWorkflow: WorkflowGraphDto | undefined;
  if (obj.workflow !== undefined) {
    const parsedWorkflow = parseWorkflowGraphDetailed(obj.workflow);
    if (!parsedWorkflow.ok) {
      return {
        ok: false,
        error: { code: parsedWorkflow.code, message: parsedWorkflow.message },
      };
    }
    if (parsedWorkflow.graph.nodes.length < 1) {
      return {
        ok: false,
        error: { code: "INVALID_ARGS", message: "工作流至少需要包含 1 个节点才能启动。" },
      };
    }
    if (isStandardFourStageGraph(parsedWorkflow.graph) && hasConflictingStageModels(parsedWorkflow.graph, stageModels)) {
      return {
        ok: false,
        error: {
          code: "INVALID_ARGS",
          message: "工作流节点模型与 stage_models 冲突，请保持一致后再启动。",
        },
      };
    }
    validatedWorkflow = parsedWorkflow.graph;
  }

  let maxConcurrency: number | undefined;
  if (obj.max_concurrency !== undefined) {
    if (!isValidSafeInt(obj.max_concurrency, 1, 4)) {
      return {
        ok: false,
        error: { code: "INVALID_ARGS", message: "max_concurrency must be an integer between 1 and 4." },
      };
    }
    maxConcurrency = obj.max_concurrency;
  }

  let workflowSource: "manual" | "auto_route" | "generated" | undefined;
  if (obj.workflow_source !== undefined) {
    if (obj.workflow_source !== "manual" && obj.workflow_source !== "auto_route" && obj.workflow_source !== "generated") {
      return {
        ok: false,
        error: { code: "INVALID_ARGS", message: "workflow_source must be manual, auto_route, or generated." },
      };
    }
    workflowSource = obj.workflow_source;
  }

  let enforceGeneratedPolicy: boolean | undefined;
  if (obj.enforce_generated_policy !== undefined) {
    if (typeof obj.enforce_generated_policy !== "boolean") {
      return {
        ok: false,
        error: { code: "INVALID_ARGS", message: "enforce_generated_policy must be a boolean." },
      };
    }
    enforceGeneratedPolicy = obj.enforce_generated_policy;
  }

  let declaredProtectedPaths: string[] | undefined;
  if (obj.declared_protected_paths !== undefined) {
    if (
      !Array.isArray(obj.declared_protected_paths) ||
      obj.declared_protected_paths.length > 200 ||
      !obj.declared_protected_paths.every((p) => typeof p === "string" && p.trim().length > 0 && p.length <= 512)
    ) {
      return {
        ok: false,
        error: { code: "INVALID_ARGS", message: "declared_protected_paths must be an array of non-empty path strings." },
      };
    }
    declaredProtectedPaths = obj.declared_protected_paths.map((p) => p.trim());
  }

  let projectPolicyId: string | undefined;
  if (obj.project_policy_id !== undefined) {
    if (typeof obj.project_policy_id !== "string" || !POLICY_ID_RE.test(obj.project_policy_id.trim())) {
      return {
        ok: false,
        error: { code: "INVALID_ARGS", message: "project_policy_id must be a valid policy handle (pol_...)." },
      };
    }
    projectPolicyId = obj.project_policy_id.trim();
  }

  return {
    ok: true,
    repoRoot,
    goal,
    ...(files?.length ? { attachments: files.map(({ name, mime, data }) => ({ name, mime, data })) } : {}),
    stage_models: stageModels,
    gate_mode: obj.gate_mode ?? "local",
    ...(obj.gate_source !== undefined ? { gate_source: obj.gate_source } : {}),
    ...(mode ? { review_mode: mode } : {}),
    ...(obj.auto_route_mode !== undefined ? { auto_route_mode: obj.auto_route_mode } : {}),
    pause_after_plan_approved: Boolean(obj.pause_after_plan_approved),
    gate_commands: gateCommands,
    ...(validatedWorkflow ? { workflow: validatedWorkflow } : {}),
    ...(maxConcurrency !== undefined ? { max_concurrency: maxConcurrency } : {}),
    ...(workflowSource !== undefined ? { workflow_source: workflowSource } : {}),
    ...(enforceGeneratedPolicy !== undefined ? { enforce_generated_policy: enforceGeneratedPolicy } : {}),
    ...(declaredProtectedPaths !== undefined ? { declared_protected_paths: declaredProtectedPaths } : {}),
    ...(projectPolicyId !== undefined ? { project_policy_id: projectPolicyId } : {}),
  };
}

export function validateRoutePreviewRequest(
  req: unknown,
  registry: WorkflowStateRegistry,
):
  | {
      ok: true;
      repoRoot: string;
      goal: string;
      allow_write: boolean;
      pause_after_plan_approved: boolean;
      gate_commands: string[][];
    }
  | { ok: false; error: BridgeErrorPayload } {
  if (!req || typeof req !== "object") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid route preview request." } };
  }
  const obj = req as {
    workspace_handle?: unknown;
    goal?: unknown;
    allow_write?: unknown;
    pause_after_plan_approved?: unknown;
    gate_commands?: unknown;
  };
  const repoRoot = registry.getWorkspaceRoot(obj.workspace_handle);
  if (!repoRoot) {
    return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Unknown workspace handle." } };
  }
  const goal = typeof obj.goal === "string" ? obj.goal.trim() : "";
  if (goal.length === 0 || goal.length > 16_000) {
    return { ok: false, error: { code: "INVALID_ARGS", message: "Goal must be 1–16000 characters." } };
  }
  if (obj.allow_write !== undefined && typeof obj.allow_write !== "boolean") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "allow_write must be a boolean." } };
  }
  if (obj.pause_after_plan_approved !== undefined && typeof obj.pause_after_plan_approved !== "boolean") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "pause_after_plan_approved must be a boolean." } };
  }
  const gateCommands: string[][] = [];
  if (obj.gate_commands !== undefined) {
    if (!Array.isArray(obj.gate_commands) || obj.gate_commands.length > 20) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "gate_commands must be an array (max 20 rows)." } };
    }
    for (const row of obj.gate_commands) {
      if (!Array.isArray(row) || row.length === 0 || row.length > 64) {
        return {
          ok: false,
          error: { code: "INVALID_ARGS", message: "Each gate command row must be a non-empty argv array (max 64 args)." },
        };
      }
      if (!row.every((arg) => typeof arg === "string") || row[0].trim().length === 0) {
        return {
          ok: false,
          error: { code: "INVALID_ARGS", message: "Gate command arguments must be strings with non-empty argv[0]." },
        };
      }
      gateCommands.push([...row]);
    }
  }
  return {
    ok: true,
    repoRoot,
    goal,
    allow_write: obj.allow_write !== undefined ? obj.allow_write : true,
    pause_after_plan_approved: obj.pause_after_plan_approved === true,
    gate_commands: gateCommands,
  };
}

export interface NativeApprovalDispatchPayload {
  mission_id: string;
  owner_generation: number;
  approval_id: string;
  operation_summary_sha256: string;
  decision: "approve" | "deny";
  human_confirmed_native_dialog: boolean;
}

export interface NativeMergeDispatchPayload {
  mission_id: string;
  owner_generation: number;
  receipt_id: string;
  approved_plan_sha256: string;
  base_commit_sha: string;
  candidate_ref: string;
  reviewed_candidate_sha: string;
  target_ref: string;
  old_target_sha: string;
  diff_sha256: string;
  gate_receipt_ids_sha256: string;
  human_confirmed_native_dialog: boolean;
}

export async function executeTwoStageApprovalGate<TRes>(args: {
  req: ResolveApprovalRequest;
  registry: WorkflowStateRegistry;
  confirmNativeDialog: (prompt: ApprovalPromptDto) => Promise<boolean>;
  dispatchToWorker: (payload: NativeApprovalDispatchPayload) => Promise<{
    ok: boolean;
    detail?: TRes;
    error?: BridgeErrorPayload;
  }>;
}): Promise<{
  ok: boolean;
  approved: boolean;
  cancelled?: boolean;
  detail?: TRes;
  error?: BridgeErrorPayload;
}> {
  const verified = args.registry.verifyApprovalGateInput(args.req);
  if (!verified.ok) {
    return { ok: false, approved: false, error: verified.error };
  }
  const { record } = verified;

  if (args.req.decision === "deny") {
    const res = await args.dispatchToWorker({
      mission_id: record.missionId,
      owner_generation: record.ownerGeneration,
      approval_id: record.approvalId,
      operation_summary_sha256: record.operationSummarySha256,
      decision: "deny",
      human_confirmed_native_dialog: false,
    });
    return { ok: res.ok, approved: false, detail: res.detail, error: res.error };
  }

  // Stage 2 Native OS Gate: Renderer IPC alone CANNOT authorize!
  const nativeConfirmed = await args.confirmNativeDialog(record.prompt);
  if (!nativeConfirmed) {
    return {
      ok: true,
      approved: false,
      cancelled: true,
      error: { code: "NATIVE_AUTH_DECLINED", message: "Native OS authorization dialog declined." },
    };
  }

  // Re-verify after awaiting native modal in case mission generation advanced while dialog was open.
  const reVerified = args.registry.verifyApprovalGateInput(args.req);
  if (!reVerified.ok) {
    return { ok: false, approved: false, error: reVerified.error };
  }

  const res = await args.dispatchToWorker({
    mission_id: reVerified.record.missionId,
    owner_generation: reVerified.record.ownerGeneration,
    approval_id: reVerified.record.approvalId,
    operation_summary_sha256: reVerified.record.operationSummarySha256,
    decision: "approve",
    human_confirmed_native_dialog: true,
  });
  return { ok: res.ok, approved: res.ok, detail: res.detail, error: res.error };
}

/* ========================= Phase 4E Project Pre-Authorization Policy Gates ========================= */

const POLICY_ID_RE = /^pol_[A-Za-z0-9_-]{6,64}$/;

export interface ValidatedSignProjectPolicyInput {
  repoRoot: string;
  target_branch: string;
  allowed_write_globs: string[];
  allowed_command_prefixes: string[][];
  gate_commands: string[][];
  max_calls_per_mission: number;
  max_concurrency: number;
  allow_network: false;
  auto_merge_local: boolean;
  expires_at: string;
}

export function validateSignProjectPolicyRequest(
  raw: unknown,
  registry: WorkflowStateRegistry,
): { ok: true; data: ValidatedSignProjectPolicyInput } | { ok: false; error: BridgeErrorPayload } {
  if (!raw || typeof raw !== "object") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "Sign project policy request must be an object." } };
  }
  const obj = raw as Record<string, unknown>;
  if (!isValidOpaqueHandle(obj.workspace_handle, "w")) {
    return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Invalid workspace handle." } };
  }
  const repoRoot = registry.getWorkspaceRoot(obj.workspace_handle);
  if (!repoRoot) {
    return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Workspace handle is not bound." } };
  }
  if (obj.allow_network !== undefined && obj.allow_network !== false) {
    return {
      ok: false,
      error: { code: "POLICY_NETWORK_FORBIDDEN", message: "Phase 4E strictly forbids allow_network=true." },
    };
  }
  const branch = typeof obj.target_branch === "string" ? obj.target_branch.trim() : "";
  if (!branch || branch.length > 200 || /[\s\0\r\n]/.test(branch)) {
    return { ok: false, error: { code: "INVALID_ARGS", message: "target_branch must be a valid branch name." } };
  }
  if (!Array.isArray(obj.allowed_write_globs) || obj.allowed_write_globs.length === 0 || obj.allowed_write_globs.length > 64) {
    return {
      ok: false,
      error: { code: "INVALID_ARGS", message: "allowed_write_globs must be a non-empty array (max 64)." },
    };
  }
  const globs: string[] = [];
  for (const g of obj.allowed_write_globs) {
    if (typeof g !== "string" || !g.trim() || g.length > 256 || /[\0\r\n]/.test(g)) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "Each write glob must be a valid non-empty string." } };
    }
    globs.push(g.trim());
  }
  const cmdPrefixes: string[][] = [];
  if (obj.allowed_command_prefixes !== undefined) {
    if (!Array.isArray(obj.allowed_command_prefixes) || obj.allowed_command_prefixes.length > 32) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "allowed_command_prefixes must be an array (max 32)." } };
    }
    for (const row of obj.allowed_command_prefixes) {
      if (!Array.isArray(row) || row.length === 0 || row.length > 16 || !row.every((t) => typeof t === "string" && t.trim().length > 0 && t.length <= 128)) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "Each allowed_command_prefixes entry must be a non-empty argv array." } };
      }
      cmdPrefixes.push(row.map((t) => t.trim()));
    }
  }
  const gateCommands: string[][] = [];
  if (obj.gate_commands !== undefined) {
    if (!Array.isArray(obj.gate_commands) || obj.gate_commands.length > 20) {
      return { ok: false, error: { code: "INVALID_ARGS", message: "gate_commands must be an array (max 20)." } };
    }
    for (const row of obj.gate_commands) {
      if (!Array.isArray(row) || row.length === 0 || row.length > 64 || !row.every((a) => typeof a === "string") || row[0].trim().length === 0) {
        return { ok: false, error: { code: "INVALID_ARGS", message: "Each gate_commands entry must be a valid argv array." } };
      }
      gateCommands.push([...row]);
    }
  }
  const maxCalls = obj.max_calls_per_mission !== undefined ? obj.max_calls_per_mission : 16;
  if (!isValidSafeInt(maxCalls, 1, 64)) {
    return { ok: false, error: { code: "INVALID_ARGS", message: "max_calls_per_mission must be an integer 1..64." } };
  }
  const maxConc = obj.max_concurrency !== undefined ? obj.max_concurrency : 2;
  if (!isValidSafeInt(maxConc, 1, 4)) {
    return { ok: false, error: { code: "INVALID_ARGS", message: "max_concurrency must be an integer 1..4." } };
  }
  if (obj.auto_merge_local !== undefined && typeof obj.auto_merge_local !== "boolean") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "auto_merge_local must be a boolean." } };
  }
  const autoMerge = obj.auto_merge_local === true;
  if (autoMerge && gateCommands.length === 0) {
    return {
      ok: false,
      error: { code: "INVALID_ARGS", message: "auto_merge_local=true requires frozen gate_commands." },
    };
  }
  const expiresAt = typeof obj.expires_at === "string" ? obj.expires_at.trim() : "";
  const expMs = Date.parse(expiresAt);
  if (!/(?:Z|[+-]\d{2}:\d{2})$/i.test(expiresAt) || Number.isNaN(expMs) || expMs <= Date.now()) {
    return {
      ok: false,
      error: { code: "INVALID_ARGS", message: "expires_at must be a valid future ISO-8601 timestamp." },
    };
  }
  return {
    ok: true,
    data: {
      repoRoot,
      target_branch: branch,
      allowed_write_globs: globs,
      allowed_command_prefixes: cmdPrefixes,
      gate_commands: gateCommands,
      max_calls_per_mission: maxCalls,
      max_concurrency: maxConc,
      allow_network: false,
      auto_merge_local: autoMerge,
      expires_at: new Date(expMs).toISOString(),
    },
  };
}

export function validateRevokeProjectPolicyRequest(
  raw: unknown,
  registry: WorkflowStateRegistry,
): { ok: true; repoRoot: string; policy_id: string; reason: string } | { ok: false; error: BridgeErrorPayload } {
  if (!raw || typeof raw !== "object") {
    return { ok: false, error: { code: "INVALID_ARGS", message: "Revoke policy request must be an object." } };
  }
  const obj = raw as Record<string, unknown>;
  if (!isValidOpaqueHandle(obj.workspace_handle, "w")) {
    return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Invalid workspace handle." } };
  }
  const repoRoot = registry.getWorkspaceRoot(obj.workspace_handle);
  if (!repoRoot) {
    return { ok: false, error: { code: "UNKNOWN_HANDLE", message: "Workspace handle is not bound." } };
  }
  const policyId = typeof obj.policy_id === "string" ? obj.policy_id.trim() : "";
  if (!POLICY_ID_RE.test(policyId)) {
    return { ok: false, error: { code: "INVALID_ARGS", message: "Invalid policy_id." } };
  }
  const reason = typeof obj.reason === "string" && obj.reason.trim() ? obj.reason.trim().slice(0, 500) : "HUMAN_REVOKED";
  return { ok: true, repoRoot, policy_id: policyId, reason };
}

export async function executeNativeProjectPolicySignGate<TRes>(args: {
  req: SignProjectPolicyRequest;
  registry: WorkflowStateRegistry;
  confirmNativeDialog?: (validated: ValidatedSignProjectPolicyInput) => Promise<boolean>;
  dispatchToWorker: (payload: Record<string, unknown>) => Promise<{
    ok: boolean;
    policy?: TRes;
    error?: BridgeErrorPayload;
  }>;
}): Promise<{
  ok: boolean;
  cancelled?: boolean;
  policy?: TRes;
  error?: BridgeErrorPayload;
}> {
  const verified = validateSignProjectPolicyRequest(args.req, args.registry);
  if (!verified.ok) {
    return { ok: false, error: verified.error };
  }
  const confirmed = !args.confirmNativeDialog || await args.confirmNativeDialog(verified.data);
  if (!confirmed) {
    return {
      ok: true,
      cancelled: true,
      error: { code: "NATIVE_AUTH_DECLINED", message: "Native project policy signing dialog declined." },
    };
  }
  const reVerified = validateSignProjectPolicyRequest(args.req, args.registry);
  if (!reVerified.ok) {
    return { ok: false, error: reVerified.error };
  }
  if (JSON.stringify(verified.data) !== JSON.stringify(reVerified.data)) {
    return { ok: false, error: { code: "POLICY_CONFIRMATION_STALE", message: "Policy request changed before dispatch." } };
  }
  const res = await args.dispatchToWorker({
    repo_path: reVerified.data.repoRoot,
    target_branch: reVerified.data.target_branch,
    allowed_write_globs: reVerified.data.allowed_write_globs,
    allowed_command_prefixes: reVerified.data.allowed_command_prefixes,
    gate_commands: reVerified.data.gate_commands,
    max_calls_per_mission: reVerified.data.max_calls_per_mission,
    max_concurrency: reVerified.data.max_concurrency,
    allow_network: false,
    auto_merge_local: reVerified.data.auto_merge_local,
    expires_at: reVerified.data.expires_at,
  });
  return { ok: res.ok, policy: res.policy, error: res.error };
}

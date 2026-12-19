import { contextBridge, ipcRenderer } from "electron";
import type {
  AuthorizeCandidateProtectedPathsRequest,
  ConfirmCandidateMergeRequest,
  ConfirmWorkflowCheckpointRequest,
  LaunchMissionRequest,
  MissionRecoveryRequest,
  NiceDesktopApi,
  PreviewWorkflowRouteRequest,
  ResolveApprovalRequest,
  ResumeWorkflowQuotaNodeRequest,
  RevokeProjectPolicyRequest,
  SavePresetRequest,
  SignProjectPolicyRequest,
  WorkflowEvent,
} from "../src/shared/types";

const api: NiceDesktopApi = {
  getAppMeta: () => ipcRenderer.invoke("nice:get-app-meta"),
  setTheme: (theme) => ipcRenderer.invoke("nice:set-theme", theme),
  windowMinimize: () => ipcRenderer.invoke("nice:window-minimize"),
  windowToggleMaximize: () => ipcRenderer.invoke("nice:window-toggle-max"),
  windowClose: () => ipcRenderer.invoke("nice:window-close"),

  // Mission Studio APIs
  selectWorkspaceDialog: (mode) => ipcRenderer.invoke("nice:select-workspace-dialog", mode),
  onNoticeOpen: listener => {
    const open = (_event: Electron.IpcRendererEvent, workspace: string, mission: string) => listener(workspace, mission);
    ipcRenderer.on("nice:notice-open", open);
    return () => { ipcRenderer.removeListener("nice:notice-open", open); };
  },
  projectNotes: (handle, notes) => ipcRenderer.invoke("nice:project-notes", handle, notes),
  advanceQueue: (mission) => ipcRenderer.invoke("nice:advance-queue", mission),
  previewIteration: (handle, generation, request, input) =>
    ipcRenderer.invoke("nice:preview-iteration", handle, generation, request, input),
  submitWish: (handle, generation, request, node, iteration) =>
    ipcRenderer.invoke("nice:submit-wish", handle, generation, request, node, ...(iteration ? [iteration] : [])),
  webResult: (mission, candidate, action, expectedHead) => ipcRenderer.invoke("nice:web-result", mission, candidate, action, expectedHead),
  getProjectBill: handle => ipcRenderer.invoke("nice:project-bill", handle),
  getVersionFileChanges: (left, right) => ipcRenderer.invoke("nice:version-file-changes", left, right),
  openWorkspace: (workspaceHandle) => ipcRenderer.invoke("nice:open-workspace", workspaceHandle),
  discoverModels: (workspaceHandle, background) => ipcRenderer.invoke("nice:discover-models", workspaceHandle, background),
  listPresets: () => ipcRenderer.invoke("nice:list-presets"),
  savePreset: (req: SavePresetRequest) => ipcRenderer.invoke("nice:save-preset", req),
  deletePreset: (presetId: string) => ipcRenderer.invoke("nice:delete-preset", presetId),
  previewWorkflowRoute: (req: PreviewWorkflowRouteRequest) =>
    ipcRenderer.invoke("nice:preview-workflow-route", req),
  generateWorkflowDag: (req: PreviewWorkflowRouteRequest) =>
    ipcRenderer.invoke("nice:generate-workflow-dag", req),
  launchMission: (req: LaunchMissionRequest) => ipcRenderer.invoke("nice:launch-mission", req),
  listMissions: (workspaceHandle?: string) => ipcRenderer.invoke("nice:list-missions", workspaceHandle),
  getMissionDetail: (missionHandle: string) => ipcRenderer.invoke("nice:get-mission-detail", missionHandle),
  getModelSpeech: (mission, cursor) => ipcRenderer.invoke("nice:get-model-speech", mission, cursor),
  getWorkflowNodeOutput: (req) => ipcRenderer.invoke("nice:get-workflow-node-output", req),
  recoverMission: (req: MissionRecoveryRequest) => ipcRenderer.invoke("nice:recover-mission", req),
  confirmWorkflowCheckpoint: (req: ConfirmWorkflowCheckpointRequest) =>
    ipcRenderer.invoke("nice:confirm-workflow-checkpoint", req),
  resumeWorkflowQuotaNode: (req: ResumeWorkflowQuotaNodeRequest) =>
    ipcRenderer.invoke("nice:resume-workflow-quota-node", req),
  resolveApproval: (req: ResolveApprovalRequest) => ipcRenderer.invoke("nice:resolve-approval", req),
  getWorkflowCandidateDiff: (req) => ipcRenderer.invoke("nice:get-workflow-candidate-diff", req),
  authorizeWorkflowCandidateProtectedPaths: (req: AuthorizeCandidateProtectedPathsRequest) =>
    ipcRenderer.invoke("nice:authorize-workflow-candidate-protected-paths", req),
  configureWorkflowGates: (req) => ipcRenderer.invoke("nice:configure-workflow-gates", req),
  runWorkflowCandidateGates: (req) => ipcRenderer.invoke("nice:run-workflow-candidate-gates", req),
  runWorkflowCandidateReview: (req) => ipcRenderer.invoke("nice:run-workflow-candidate-review", req),
  rebaseWorkflowCandidate: (req) => ipcRenderer.invoke("nice:rebase-workflow-candidate", req),
  confirmWorkflowCandidateMerge: (req: ConfirmCandidateMergeRequest) =>
    ipcRenderer.invoke("nice:confirm-workflow-candidate-merge", req),
  recoverWorkflowWriteNode: (req) => ipcRenderer.invoke("nice:recover-workflow-write-node", req),
  resolveWorkflowConflict: (req) => ipcRenderer.invoke("nice:resolve-workflow-conflict", req),
  getProjectPolicy: (workspaceHandle: string) =>
    ipcRenderer.invoke("nice:get-project-policy", workspaceHandle),
  signProjectPolicy: (req: SignProjectPolicyRequest) =>
    ipcRenderer.invoke("nice:sign-project-policy", req),
  revokeProjectPolicy: (req: RevokeProjectPolicyRequest) =>
    ipcRenderer.invoke("nice:revoke-project-policy", req),
  onWorkflowEvent: (cb) => {
    const listener = (_event: Electron.IpcRendererEvent, payload: WorkflowEvent) => {
      cb(payload);
    };
    ipcRenderer.on("nice:workflow-event", listener);
    return () => {
      ipcRenderer.removeListener("nice:workflow-event", listener);
    };
  },
};

contextBridge.exposeInMainWorld("niceDesktop", Object.freeze(api));

(() => {
  "use strict";

  const appName = "Nice Studio · MyGo";
  const version = "0.9.6";
  const themeKey = "nice-mygo-090-theme";
  const darkQuery = "(prefers-color-scheme: dark)";
  const themes = { system: darkQuery, light: "not all", dark: "all" };
  const project = window.niceProjectControls;
  const openKodoModel = "openkodo/deepseek-v4.1-flash-1214";
  const workflowEventTypes = new Set([
    "mission_events_batch",
    "mission_state_changed",
    "approval_requested",
    "workflow_worker_status",
  ]);
  const connectionErrors = new Set(["WORKER_UNAVAILABLE", "BRIDGE_CLOSED"]);
  const workflowListeners = new Set();
  const notices = new Map();
  const noticeListeners = new Set();
  const inbox = document.createElement("button");
  inbox.className = "nice-inbox";
  inbox.type = "button";
  function showNotices() {
    inbox.hidden = !notices.size;
    inbox.textContent = notices.size + " 条任务消息";
    inbox.title = [...notices.values()].join("\n");
  }
  inbox.onclick = () => {
    const id = notices.keys().next().value;
    if (!id || !workspaceHandle) return;
    notices.delete(id);
    showNotices();
    for (const listener of noticeListeners) listener(workspaceHandle, id);
  };
  showNotices();
  let connected = true;
  let subscribed = false;
  let theme = "system";
  let darkRule;
  let workspaceHandle;

  try {
    const saved = window.localStorage.getItem(themeKey);
    if (Object.hasOwn(themes, saved)) theme = saved;
  } catch {
    // Appearance can still be changed for the current session.
  }

  function failure(code, message) {
    return { ok: false, error: { code, message } };
  }

  function dispatch(event) {
    if (!event || !workflowEventTypes.has(event.type)) return;
    if (event.type === "workflow_worker_status") connected = event.connected;
    const task = event.detail?.summary ?? event.approval;
    if (task?.mission_handle && workspaceHandle && (!task.workspace_handle || task.workspace_handle === workspaceHandle)) {
      const id = task.mission_handle;
      if (event.type === "approval_requested" || event.detail?.pending_approval ||
          ["completed","failed","aborted","paused","awaiting_confirmation","blocked","interrupted"].includes(task.status)) {
        notices.set(id, String(task.title || task.operation_summary || "查看任务").slice(0, 80));
      } else notices.delete(id);
      showNotices();
    }
    for (const listener of workflowListeners) listener(event);
  }

  async function call(method, args) {
    // Optional parameters omitted by the Electron preload must also be omitted here.
    while (args.length && args.at(-1) === undefined) args.pop();
    let result;
    try {
      if (method === "launchMission") {
        const choice = await project.launch(args[0]);
        if (choice.error) return choice;
        args[0] = choice;
      }
      result = await window.niceHost.call(method, args);
    } catch {
      result = failure("WORKER_UNAVAILABLE", "无法连接 Nice MyGo 服务，请重新打开应用后重试。");
    }
    const code = result?.error?.code;
    const available = !connectionErrors.has(code);
    if (available !== connected && (!available || result?.ok === true || result?.workspace)) {
      dispatch({
        type: "workflow_worker_status",
        connected: available,
        error: available ? undefined : result.error,
      });
    }
    return result;
  }

  function applyTheme(next = theme) {
    if (!darkRule) {
      for (const stylesheet of document.styleSheets) {
        try {
          darkRule = Array.from(stylesheet.cssRules).find(rule => rule.media?.mediaText === darkQuery);
          if (darkRule) break;
        } catch {
          // An inaccessible stylesheet cannot contain the bundled color tokens.
        }
      }
    }
    if (darkRule) darkRule.media.mediaText = themes[next];
    return Boolean(darkRule);
  }

  function showWorkspaceStatus(handle, catalog) {
    if (workspaceHandle !== handle) { notices.clear(); showNotices(); }
    workspaceHandle = handle;
    const openKodoAvailable = Array.isArray(catalog) &&
      catalog.some(model => model.available && model.native_model === openKodoModel);
    document.documentElement.toggleAttribute("data-nice-workspace", Boolean(handle));
    document.documentElement.toggleAttribute("data-nice-openkodo", openKodoAvailable);
  }

  const remoteMethods = [
    "projectNotes",
    "advanceQueue",
    "previewIteration",
    "submitWish",
    "webResult",
    "getProjectBill",
    "getVersionFileChanges",
    "openWorkspace",
    "savePreset",
    "deletePreset",
    "previewWorkflowRoute",
    "generateWorkflowDag",
    "launchMission",
    "listMissions",
    "getMissionDetail",
    "getModelSpeech",
    "getWorkflowNodeOutput",
    "recoverMission",
    "confirmWorkflowCheckpoint",
    "resumeWorkflowQuotaNode",
    "resolveApproval",
    "getWorkflowCandidateDiff",
    "authorizeWorkflowCandidateProtectedPaths",
    "configureWorkflowGates",
    "runWorkflowCandidateGates",
    "runWorkflowCandidateReview",
    "rebaseWorkflowCandidate",
    "confirmWorkflowCandidateMerge",
    "recoverWorkflowWriteNode",
    "resolveWorkflowConflict",
    "getProjectPolicy",
    "signProjectPolicy",
    "revokeProjectPolicy",
  ];

  const api = {
    ...Object.fromEntries(remoteMethods.map(method => [method, (...args) => call(method, args)])),
    getAppMeta: async () => ({ appName, version, theme }),
    setTheme: async next => {
      if (!Object.hasOwn(themes, next)) throw new Error("外观选项无效。");
      if (!applyTheme(next)) throw new Error("无法应用外观设置。");
      theme = next;
      try {
        window.localStorage.setItem(themeKey, theme);
        return true;
      } catch {
        return false;
      }
    },
    windowMinimize: async () => { await call("windowMinimize", []); },
    windowToggleMaximize: async () => { await call("windowToggleMaximize", []); },
    windowClose: async () => { await call("windowClose", []); },
    selectWorkspaceDialog: async (mode = "open") => {
      const result = await call("selectWorkspaceDialog", [mode]);
      if (result?.workspace) {
        const workspace = result.workspace;
        showWorkspaceStatus(workspace.workspace_handle, workspace.models_catalog);
        await project.bind(workspace);
      }
      return result?.cancelled === undefined ? { cancelled: false, ...result } : result;
    },
    discoverModels: async (handle, background) => {
      const result = await call("discoverModels", [handle, background]);
      // An older scan can complete while a different workspace is being opened.
      if (result?.ok && result.discovery && (handle ?? undefined) === workspaceHandle) {
        showWorkspaceStatus(workspaceHandle, result.discovery.models_catalog);
      }
      return result;
    },
    listPresets: async () => {
      const result = await call("listPresets", []);
      return Array.isArray(result) ? result : [];
    },
    onWorkflowEvent: listener => {
      workflowListeners.add(listener);
      if (!subscribed) {
        window.niceHost.onEvent(dispatch);
        subscribed = true;
      }
      return () => { workflowListeners.delete(listener); };
    },
    onNoticeOpen: listener => { noticeListeners.add(listener); return () => noticeListeners.delete(listener); },
  };

  Object.defineProperty(window, "niceDesktop", { value: Object.freeze(api) });
  document.documentElement.dataset.niceMygo = "";

  document.addEventListener("DOMContentLoaded", () => {
    applyTheme();
    const root = document.getElementById("root");
    if (!root) return;

    const label = document.createElement("span");
    label.className = "nice-mygo-label";
    label.textContent = `MyGo ${version}`;

    const status = document.createElement("span");
    status.className = "nice-mygo-status";
    const candidate = document.createElement("span");
    candidate.className = "nice-mygo-candidate";
    candidate.textContent = "手动合并";
    candidate.title = "候选通过测试和完整审阅后，需手动确认才能合并。";
    const model = document.createElement("span");
    model.className = "nice-mygo-openkodo";
    model.textContent = "OpenKodo 1214 可用";
    model.title = openKodoModel;
    status.append(candidate, model, inbox, project.button);

    function attachStatus() {
      const brand = root.querySelector(".titlebar-brand");
      if (!brand) return;
      const context = brand.querySelector(".brand-context");
      if (label.parentNode !== brand) brand.insertBefore(label, context);
      if (status.parentNode !== brand) brand.insertBefore(status, context);
    }

    attachStatus();
    new MutationObserver(attachStatus).observe(root, { childList: true, subtree: true });
  }, { once: true });
})();

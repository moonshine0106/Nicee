import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import type {
  ApprovalPromptDto,
  BridgeErrorPayload,
  MissionDetailDto,
  MissionEventDto,
  WorkflowEvent,
} from "../src/shared/types";

function listControlledPythonCandidates(explicitOverride?: string, repoRoot?: string): string[] {
  const envPy = process.env.NICE_DESKTOP_PYTHON;
  if (explicitOverride !== undefined) {
    if (!path.isAbsolute(explicitOverride)) {
      throw new Error("Explicit Python executable override must be an absolute path.");
    }
    return [explicitOverride];
  }
  if (envPy !== undefined && envPy.length > 0) {
    if (!path.isAbsolute(envPy)) {
      throw new Error("NICE_DESKTOP_PYTHON must be an absolute path.");
    }
    return [envPy];
  }

  const candidates: string[] = [];
  if (repoRoot && path.isAbsolute(repoRoot)) {
    const venvSub = process.platform === "win32" ? ["Scripts", "python.exe"] : ["bin", "python3"];
    candidates.push(path.join(repoRoot, ".venv", ...venvSub));
    candidates.push(path.join(repoRoot, "venv", ...venvSub));
  }

  if (process.platform === "win32") {
    const roots = [
      process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, "Programs", "Python") : null,
      process.env.ProgramFiles ? path.join(process.env.ProgramFiles) : null,
      process.env.USERPROFILE ? path.join(process.env.USERPROFILE, "miniconda3") : null,
      process.env.USERPROFILE ? path.join(process.env.USERPROFILE, "anaconda3") : null,
      process.env.ProgramData ? path.join(process.env.ProgramData, "miniconda3") : null,
    ].filter((v): v is string => Boolean(v && path.isAbsolute(v)));

    for (const root of roots) {
      candidates.push(path.join(root, "python.exe"));
      try {
        const entries = fs
          .readdirSync(root, { withFileTypes: true })
          .filter((d) => d.isDirectory() && /^Python3\d*$/i.test(d.name))
          .map((d) => d.name)
          .sort()
          .reverse();
        for (const sub of entries) {
          candidates.push(path.join(root, sub, "python.exe"));
        }
      } catch {
        // Ignore absent installation roots.
      }
    }
  } else {
    candidates.push("/usr/local/bin/python3", "/usr/bin/python3", "/opt/homebrew/bin/python3");
  }
  return candidates;
}

export function resolveTrustedPythonExecutable(explicitOverride?: string, repoRoot?: string): string {
  const candidates = listControlledPythonCandidates(explicitOverride, repoRoot);
  for (const candidate of candidates) {
    try {
      const real = fs.realpathSync(candidate);
      if (fs.statSync(real).isFile()) {
        return real;
      }
    } catch {
      continue;
    }
  }
  throw new Error("Unable to locate a trusted absolute Python 3 executable from controlled locations.");
}

export function buildIsolatedPythonEnv({ useWindowsProfile = false } = {}): Record<string, string> {
  const allowKeys =
    process.platform === "win32"
      ? ["SYSTEMROOT", "COMSPEC", "WINDIR", "TEMP", "TMP", "PATH", "Path", "PATHEXT"]
      : ["PATH", "HOME", "TMPDIR", "LANG", "LC_ALL"];
  if (process.platform === "win32" && useWindowsProfile) {
    allowKeys.push("USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA");
  }
  allowKeys.push("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "DSH_HOME", "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR",
    "NICE_AGY_EXE", "NICE_CODEX_EXE", "NICE_DSH_EXE", "NICE_OPENCODE_EXE", "NICE_CLAUDE_EXE", "CLAUDE_CONFIG_DIR");
  const env: Record<string, string> = {};
  for (const k of allowKeys) {
    const val = process.env[k];
    if (typeof val === "string" && val.length > 0) {
      env[k] = val;
    }
  }
  env.PYTHONUTF8 = "1";
  env.PYTHONIOENCODING = "utf-8";
  return env;
}

const MAX_FRAME_BYTES = 1024 * 1024;
const MAX_PENDING_QUEUE = 64;
const MAX_STDERR_BYTES = 64 * 1024;
const CONTROL_SHUTDOWN_TIMEOUT_MS = 1500;
const EVENT_COALESCE_MS = 50;

export interface BuildLauncherArgsOptions {
  launcherScriptPath: string;
  parentPid: number;
  isPackaged: boolean;
  unsafeTestDb?: string | null;
  smokeMode?: boolean;
  smokeMockMode?: boolean;
  argv?: string[];
}

export function buildJobLauncherArgs(opts: BuildLauncherArgsOptions): string[] {
  const argv = opts.argv ?? [];
  const hasArgvUnsafeFlag = argv.some(
    (a) => a === "--unsafe-test-db" || a.startsWith("--unsafe-test-db="),
  );
  const hasUnsafeDb = Boolean(opts.unsafeTestDb && opts.unsafeTestDb.trim().length > 0) || hasArgvUnsafeFlag;

  if (opts.isPackaged && hasUnsafeDb) {
    throw new Error("UNSAFE_FLAG_REJECTED: --unsafe-test-db is strictly forbidden when app.isPackaged is true.");
  }

  let resolvedUnsafeDb: string | null = null;
  if (opts.unsafeTestDb && opts.unsafeTestDb.trim().length > 0) {
    resolvedUnsafeDb = path.resolve(opts.unsafeTestDb);
  } else {
    for (let i = 0; i < argv.length; i++) {
      if (argv[i] === "--unsafe-test-db" && i + 1 < argv.length) {
        resolvedUnsafeDb = path.resolve(argv[i + 1]);
        break;
      }
      if (argv[i].startsWith("--unsafe-test-db=")) {
        resolvedUnsafeDb = path.resolve(argv[i].slice("--unsafe-test-db=".length));
        break;
      }
    }
  }

  const allowSmokeUnsafe = !opts.isPackaged && (Boolean(opts.smokeMode) || argv.includes("--smoke-unsafe-test"));
  if (hasUnsafeDb && !allowSmokeUnsafe) {
    throw new Error("UNSAFE_FLAG_REJECTED: --unsafe-test-db requires explicit non-packaged smoke mode.");
  }

  if (opts.isPackaged && opts.smokeMockMode) {
    throw new Error("UNSAFE_FLAG_REJECTED: --mock-mode is strictly forbidden when app.isPackaged is true.");
  }

  const args = ["-s", "-E", opts.launcherScriptPath, "--parent-pid", String(opts.parentPid)];
  if (allowSmokeUnsafe && resolvedUnsafeDb) {
    args.push("--unsafe-test-db", resolvedUnsafeDb);
  }
  if (!opts.isPackaged && opts.smokeMockMode) {
    args.push("--mock-mode");
  }
  return args;
}

export class WorkflowEventBatcher {
  private readonly coalesceMs: number;
  private readonly emit: (ev: WorkflowEvent) => void;
  private readonly buffers = new Map<string, MissionEventDto[]>();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private disposed = false;

  constructor(emit: (ev: WorkflowEvent) => void, coalesceMs = EVENT_COALESCE_MS) {
    this.emit = emit;
    this.coalesceMs = coalesceMs;
  }

  public enqueue(missionHandle: string, events: MissionEventDto | MissionEventDto[]): void {
    if (this.disposed) {
      return;
    }
    const items = Array.isArray(events) ? events : [events];
    if (items.length === 0) {
      return;
    }
    const existing = this.buffers.get(missionHandle);
    if (existing) {
      existing.push(...items);
    } else {
      this.buffers.set(missionHandle, [...items]);
    }
    if (this.timer === null) {
      this.timer = setTimeout(() => {
        this.timer = null;
        this.flushNow();
      }, this.coalesceMs);
    }
  }

  public flushNow(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    if (this.disposed || this.buffers.size === 0) {
      return;
    }
    const entries = Array.from(this.buffers.entries());
    this.buffers.clear();
    for (const [missionHandle, events] of entries) {
      if (events.length > 0) {
        this.emit({
          type: "mission_events_batch",
          mission_handle: missionHandle,
          events,
        });
      }
    }
  }

  public dispose(): void {
    this.disposed = true;
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    this.buffers.clear();
  }
}

export interface WorkflowRpcResponse<T = unknown> {
  id: number;
  ok: boolean;
  result?: T;
  error?: BridgeErrorPayload;
}

export interface WorkflowClientConfig {
  checkWeb?: (access: import("./webPreview").WebCheck) => Promise<Record<string, unknown>>;
  pythonExecutable: string;
  launcherScriptPath: string;
  repoRoot: string;
  isPackaged: boolean;
  unsafeTestDb?: string | null;
  smokeMode?: boolean;
  smokeMockMode?: boolean;
  argv?: string[];
  parentPid?: number;
  shutdownTimeoutMs?: number;
  coalesceMs?: number;
  onWorkflowEvent: (event: WorkflowEvent) => void;
}

interface PendingRpc {
  resolve: (res: WorkflowRpcResponse<unknown>) => void;
}

export interface WorkflowClientLike {
  readonly isClosed: boolean;
  request<T>(method: string, params: Record<string, unknown>): Promise<WorkflowRpcResponse<T>>;
  shutdown(): Promise<{ clean: boolean; exitCode: number | null }>;
}

export class StdioWorkflowClient implements WorkflowClientLike {
  public isClosed = false;

  private readonly child: ChildProcessWithoutNullStreams;
  private readonly shutdownTimeoutMs: number;
  private readonly checkWeb: WorkflowClientConfig["checkWeb"];
  private readonly onWorkflowEvent: (event: WorkflowEvent) => void;
  private readonly batcher: WorkflowEventBatcher;
  private readonly pending = new Map<number, PendingRpc>();
  private readonly writeQueue: string[] = [];
  private drainWaiting = false;
  private nextRequestId = 1;
  private stdoutBuffer: Buffer = Buffer.alloc(0);
  private oversizedDiscard = false;
  private stderrRing: Buffer = Buffer.alloc(0);
  private closePromise: Promise<number | null>;
  private closeResolve: ((code: number | null) => void) | null = null;
  private childExited = false;
  private childExitCode: number | null = null;
  private forcedKillUsed = false;

  constructor(cfg: WorkflowClientConfig) {
    this.shutdownTimeoutMs = cfg.shutdownTimeoutMs ?? CONTROL_SHUTDOWN_TIMEOUT_MS;
    this.checkWeb = cfg.checkWeb;
    this.onWorkflowEvent = cfg.onWorkflowEvent;
    this.batcher = new WorkflowEventBatcher((ev) => this.onWorkflowEvent(ev), cfg.coalesceMs ?? EVENT_COALESCE_MS);

    const realScript = fs.realpathSync(path.resolve(cfg.launcherScriptPath));
    const realRepo = fs.realpathSync(path.resolve(cfg.repoRoot));
    const spawnArgs = buildJobLauncherArgs({
      launcherScriptPath: realScript,
      parentPid: cfg.parentPid ?? process.pid,
      isPackaged: cfg.isPackaged,
      unsafeTestDb: cfg.unsafeTestDb,
      smokeMode: cfg.smokeMode,
      smokeMockMode: cfg.smokeMockMode,
      argv: cfg.argv,
    });

    this.closePromise = new Promise<number | null>((resolve) => {
      this.closeResolve = resolve;
    });

    this.child = spawn(cfg.pythonExecutable, spawnArgs, {
      cwd: realRepo,
      env: buildIsolatedPythonEnv({ useWindowsProfile: true }),
      stdio: ["pipe", "pipe", "pipe"],
      shell: false,
      windowsHide: true,
    });

    this.child.stdout.on("data", (chunk: Buffer) => this.onStdoutChunk(chunk));
    this.child.stderr.on("data", (chunk: Buffer) => this.onStderrChunk(chunk));
    this.child.stdin.on("drain", () => this.flushWriteQueue());
    this.child.stdin.on("error", () => {
      // Handled via close lifecycle.
    });
    this.child.on("error", () => {
      this.settleAllPending({ code: "WORKER_UNAVAILABLE", message: "Workflow launcher failed to start." });
      this.onWorkflowEvent({
        type: "workflow_worker_status",
        connected: false,
        error: { code: "WORKER_UNAVAILABLE", message: "Workflow launcher failed to start." },
      });
    });
    this.child.on("close", (code) => {
      this.childExited = true;
      this.childExitCode = code;
      this.isClosed = true;
      this.batcher.flushNow();
      try {
        this.child.stdout.destroy();
        this.child.stderr.destroy();
        if (!this.child.stdin.destroyed) {
          this.child.stdin.destroy();
        }
      } catch {
        // Ignore stream cleanup errors.
      }
      this.settleAllPending({ code: "BRIDGE_CLOSED", message: "Workflow launcher exited." });
      this.onWorkflowEvent({
        type: "workflow_worker_status",
        connected: false,
        error: code && code !== 0 ? { code: "BRIDGE_CLOSED", message: `Workflow launcher exited (${code}).` } : null,
      });
      if (this.closeResolve) {
        this.closeResolve(code);
        this.closeResolve = null;
      }
    });
  }

  public get pid(): number | undefined {
    return this.child.pid;
  }

  public get wasForceKilled(): boolean {
    return this.forcedKillUsed;
  }

  public get hasExited(): boolean {
    return this.childExited;
  }

  public getStderrSummary(): string {
    return this.stderrRing.toString("utf8");
  }

  private onStderrChunk(chunk: Buffer): void {
    const combined = Buffer.concat([this.stderrRing, chunk]);
    this.stderrRing =
      combined.length > MAX_STDERR_BYTES ? combined.subarray(combined.length - MAX_STDERR_BYTES) : combined;
  }

  private onStdoutChunk(chunk: Buffer): void {
    this.stdoutBuffer = Buffer.concat([this.stdoutBuffer, chunk]);
    while (true) {
      const nlIdx = this.stdoutBuffer.indexOf(0x0a);
      if (nlIdx === -1) {
        if (this.stdoutBuffer.length > MAX_FRAME_BYTES && !this.oversizedDiscard) {
          this.oversizedDiscard = true;
          this.stdoutBuffer = Buffer.alloc(0);
        } else if (this.oversizedDiscard && this.stdoutBuffer.length > MAX_FRAME_BYTES) {
          this.stdoutBuffer = Buffer.alloc(0);
        }
        return;
      }
      let lineBuf = this.stdoutBuffer.subarray(0, nlIdx);
      this.stdoutBuffer = this.stdoutBuffer.subarray(nlIdx + 1);
      if (this.oversizedDiscard) {
        this.oversizedDiscard = false;
        continue;
      }
      if (lineBuf.length > 0 && lineBuf[lineBuf.length - 1] === 0x0d) {
        lineBuf = lineBuf.subarray(0, lineBuf.length - 1);
      }
      if (lineBuf.length === 0 || lineBuf.length > MAX_FRAME_BYTES) {
        continue;
      }
      this.handleLine(lineBuf.toString("utf8"));
    }
  }

  private handleLine(line: string): void {
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(line) as Record<string, unknown>;
    } catch {
      return;
    }

    const reqId = parsed.id;
    if (typeof reqId === "number" && Number.isSafeInteger(reqId) && reqId > 0) {
      const entry = this.pending.get(reqId);
      if (!entry) {
        return;
      }
      this.pending.delete(reqId);
      entry.resolve({
        id: reqId,
        ok: Boolean(parsed.ok),
        result: parsed.result,
        error: parsed.error as BridgeErrorPayload | undefined,
      });
      return;
    }

    // Unsolicited push events from Python workflow worker
    const eventName =
      typeof parsed.event === "string"
        ? parsed.event
        : typeof parsed.type === "string"
          ? parsed.type
          : typeof parsed.method === "string"
            ? parsed.method
            : null;
    if (!eventName) {
      return;
    }
    const payload = (parsed.params ?? parsed.payload ?? parsed.data ?? parsed) as Record<string, unknown>;

    if (eventName === "web_check" && this.checkWeb) {
      void this.checkWeb(payload as unknown as import("./webPreview").WebCheck)
        .catch(() => ({ status: "unknown", errors: ["无法启动网页验收或页面加载超时。"] }))
        .then(result => this.request("web_check_result", { ...result, request: payload.request }));
      return;
    }
    if (eventName === "mission_event") {
      const ev = (payload.event ?? payload) as MissionEventDto;
      const missionHandle =
        typeof payload.mission_handle === "string" ? payload.mission_handle : ev?.mission_handle;
      if (missionHandle && ev) {
        this.batcher.enqueue(missionHandle, ev);
      }
      return;
    }

    if (eventName === "mission_events_batch") {
      const missionHandle = typeof payload.mission_handle === "string" ? payload.mission_handle : "";
      const events = Array.isArray(payload.events) ? (payload.events as MissionEventDto[]) : [];
      if (missionHandle && events.length > 0) {
        this.batcher.enqueue(missionHandle, events);
      }
      return;
    }

    if (eventName === "approval_requested") {
      this.batcher.flushNow();
      const approval = (payload.approval ?? payload) as ApprovalPromptDto;
      this.onWorkflowEvent({ type: "approval_requested", approval });
      return;
    }

    if (eventName === "mission_state_changed") {
      this.batcher.flushNow();
      const detail = (payload.detail ?? payload.mission ?? payload) as MissionDetailDto;
      this.onWorkflowEvent({ type: "mission_state_changed", detail });
      return;
    }

    if (eventName === "workflow_worker_status") {
      this.onWorkflowEvent({
        type: "workflow_worker_status",
        connected: Boolean(payload.connected),
        error: (payload.error as BridgeErrorPayload | undefined) ?? null,
      });
    }
  }

  private flushWriteQueue(): void {
    this.drainWaiting = false;
    while (!this.isClosed && this.writeQueue.length > 0) {
      const next = this.writeQueue.shift()!;
      const ok = this.child.stdin.write(next, "utf8");
      if (!ok) {
        this.drainWaiting = true;
        return;
      }
    }
  }

  private enqueueFrame(line: string): boolean {
    if (this.childExited || this.child.stdin.destroyed) {
      return false;
    }
    if (Buffer.byteLength(line, "utf8") > MAX_FRAME_BYTES) {
      return false;
    }
    if (this.writeQueue.length >= MAX_PENDING_QUEUE) {
      return false;
    }
    if (this.drainWaiting || this.writeQueue.length > 0) {
      this.writeQueue.push(line);
      return true;
    }
    const ok = this.child.stdin.write(line, "utf8");
    if (!ok) {
      this.drainWaiting = true;
    }
    return true;
  }

  public request<T>(method: string, params: Record<string, unknown>): Promise<WorkflowRpcResponse<T>> {
    if (this.isClosed || this.childExited) {
      return Promise.resolve({
        id: 0,
        ok: false,
        error: { code: "BRIDGE_CLOSED", message: "Workflow launcher is closing." },
      });
    }
    if (this.pending.size >= MAX_PENDING_QUEUE) {
      return Promise.resolve({
        id: 0,
        ok: false,
        error: { code: "QUEUE_FULL", message: "Workflow request queue is full." },
      });
    }
    const reqId = this.nextRequestId++;
    const line = `${JSON.stringify({ id: reqId, method, params })}\n`;
    if (Buffer.byteLength(line, "utf8") > MAX_FRAME_BYTES) {
      return Promise.resolve({
        id: reqId,
        ok: false,
        error: { code: "FRAME_TOO_LARGE", message: "Workflow request frame exceeds 1 MiB limit." },
      });
    }

    return new Promise<WorkflowRpcResponse<T>>((resolve) => {
      this.pending.set(reqId, { resolve: resolve as (res: WorkflowRpcResponse<unknown>) => void });
      if (!this.enqueueFrame(line)) {
        this.pending.delete(reqId);
        resolve({
          id: reqId,
          ok: false,
          error: { code: "QUEUE_FULL", message: "Unable to enqueue workflow request." },
        });
      }
    });
  }

  private settleAllPending(error: BridgeErrorPayload): void {
    if (this.pending.size === 0) {
      return;
    }
    const entries = Array.from(this.pending.entries());
    this.pending.clear();
    for (const [reqId, entry] of entries) {
      entry.resolve({ id: reqId, ok: false, error });
    }
  }

  public async shutdown(): Promise<{ clean: boolean; exitCode: number | null }> {
    this.batcher.dispose();
    if (this.childExited) {
      this.isClosed = true;
      return { clean: true, exitCode: this.childExitCode };
    }

    // Send control_shutdown frame first so job_launcher.py cleanly terminates Job tree.
    const reqId = this.nextRequestId++;
    const frame = `${JSON.stringify({ id: reqId, method: "control_shutdown", params: { reason: "app_quit" } })}\n`;
    const ackPromise = new Promise<void>((resolve) => {
      this.pending.set(reqId, { resolve: () => resolve() });
      if (!this.enqueueFrame(frame)) {
        this.pending.delete(reqId);
        resolve();
      }
    });

    this.isClosed = true;

    await Promise.race([
      Promise.all([ackPromise, this.closePromise]),
      new Promise<void>((resolve) => setTimeout(resolve, this.shutdownTimeoutMs)),
    ]);

    try {
      if (!this.child.stdin.destroyed) {
        this.child.stdin.end();
      }
    } catch {
      // Ignore already-ended pipe.
    }

    if (this.childExited) {
      this.settleAllPending({ code: "BRIDGE_CLOSED", message: "Workflow launcher shut down." });
      return { clean: true, exitCode: this.childExitCode };
    }

    const exitedAfterEof = await Promise.race([
      this.closePromise.then(() => true),
      new Promise<boolean>((resolve) => setTimeout(() => resolve(false), 400)),
    ]);
    if (exitedAfterEof || this.childExited) {
      return { clean: true, exitCode: this.childExitCode };
    }

    this.forcedKillUsed = true;
    const childPid = this.child.pid;
    if (process.platform === "win32" && typeof childPid === "number" && childPid > 0) {
      await new Promise<void>((resolve) => {
        let settled = false;
        const done = () => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          resolve();
        };
        const taskkillExe = path.join(process.env.SYSTEMROOT || "C:\\Windows", "System32", "taskkill.exe");
        const killer = spawn(taskkillExe, ["/T", "/F", "/PID", String(childPid)], {
          shell: false,
          windowsHide: true,
          stdio: "ignore",
        });
        const timer = setTimeout(() => {
          try {
            killer.kill();
          } catch {
            // Ignore already-exited killer process.
          }
          done();
        }, 3000);
        killer.on("error", done);
        killer.on("close", done);
      });
    }
    if (!this.childExited) {
      try {
        this.child.kill("SIGKILL");
      } catch {
        // Already reaped.
      }
    }
    const finalCode = await Promise.race([
      this.closePromise,
      new Promise<number | null>((resolve) => setTimeout(() => resolve(null), 500)),
    ]);
    this.settleAllPending({ code: "BRIDGE_CLOSED", message: "Workflow launcher force terminated." });
    return { clean: false, exitCode: finalCode };
  }
}

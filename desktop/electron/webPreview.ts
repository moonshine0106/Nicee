import { BrowserWindow, session, type NativeImage } from "electron";
import { randomUUID } from "node:crypto";
import { setTimeout as delay } from "node:timers/promises";

export interface WebAccess {
  url: string;
  token: string;
}

export interface WebCheck extends WebAccess {
  request: string;
  visual: boolean;
  animation: boolean;
}

// No Studio preload, credentials, filesystem access or outbound network in a project window.
function createPreview(access: WebAccess, visible: boolean, errors: Set<string>) {
  const url = new URL(access.url);
  if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.port || url.username || url.password ||
      !/^[0-9a-f]{48}$/.test(access.token)) throw new Error("无效的作品地址");
  const isolated = session.fromPartition("nice-preview-" + randomUUID(), { cache: false });
  isolated.setPermissionRequestHandler((_wc, _permission, reply) => reply(false));
  isolated.setPermissionCheckHandler(() => false);
  isolated.on("will-download", e => e.preventDefault());
  const failure = (message: string) => {
    if (errors.size < 10 && !message.includes("favicon.ico")) errors.add(message.slice(0, 300));
  };
  isolated.webRequest.onBeforeRequest((details, reply) => {
    const resource = new URL(details.url);
    const allowed = resource.origin === url.origin || ["data:", "blob:"].includes(resource.protocol);
    if (!allowed) failure("无法离线加载 " + resource.hostname + resource.pathname);
    reply({ cancel: !allowed });
  });
  isolated.webRequest.onBeforeSendHeaders((details, reply) => {
    const headers = details.requestHeaders;
    if (new URL(details.url).origin === url.origin) headers["X-Nice-Preview"] = access.token;
    reply({ requestHeaders: headers });
  });
  isolated.webRequest.onCompleted(details => {
    if (details.statusCode >= 400) failure(details.statusCode + " " + new URL(details.url).pathname);
  });
  isolated.webRequest.onErrorOccurred(details => {
    if (details.error !== "net::ERR_ABORTED") failure(details.error + " " + new URL(details.url).pathname);
  });
  const win = new BrowserWindow({
    width: 1000, height: 680, useContentSize: true, show: visible, autoHideMenuBar: true,
    webPreferences: {
      session: isolated, nodeIntegration: false, contextIsolation: true, sandbox: true, webSecurity: true,
      backgroundThrottling: false, devTools: false, webviewTag: false,
    },
  });
  const wc = win.webContents;
  wc.setWindowOpenHandler(() => ({ action: "deny" }));
  wc.on("will-navigate", (event, target) => {
    if (new URL(target).origin !== url.origin) event.preventDefault();
  });
  wc.on("console-message", (details) => {
    if (details.level === "error") failure(details.message + " · 行 " + details.lineNumber);
  });
  win.once("closed", () => {
    isolated.webRequest.onBeforeRequest(null);
    isolated.webRequest.onBeforeSendHeaders(null);
    isolated.webRequest.onCompleted(null);
    isolated.webRequest.onErrorOccurred(null);
    void isolated.clearStorageData().catch(() => {});
  });
  return win;
}

export async function openWebPreview(access: WebAccess, release: () => void) {
  let win: BrowserWindow | undefined;
  try {
    win = createPreview(access, true, new Set());
    win.once("closed", release);
    await win.loadURL(access.url);
  } catch (error) {
    if (!win) release();
    else if (!win.isDestroyed()) win.destroy();
    throw error;
  }
}

interface PageState {
  text: boolean;
  surface: { x: number; y: number; width: number; height: number } | null;
  controls: boolean;
}

const inspectPage = () => {
  const visible = (e: Element) => {
    const rect = e.getBoundingClientRect();
    const style = getComputedStyle(e);
    return rect.width > 0 && rect.height > 0 && rect.right > 0 && rect.bottom > 0 &&
      rect.x < innerWidth && rect.y < innerHeight && style.visibility !== "hidden" && Number(style.opacity) > 0;
  };
  const elements = Array.from(document.body.querySelectorAll("*")).filter(visible);
  const surfaces = elements.filter(e => e.matches("canvas,svg,img,video") ||
    getComputedStyle(e).backgroundImage.startsWith("url(") || e.getAnimations().length > 0);
  const rect = surfaces.map(e => e.getBoundingClientRect()).sort((a,b) => b.width*b.height - a.width*a.height)[0];
  return {
    text: !!document.body.innerText.trim(),
    controls: elements.some(e => e.matches("button,input,select,textarea")),
    surface: rect ? { x: rect.x, y: rect.y, width: rect.width, height: rect.height } : null,
  };
};

const tryInteraction = () => {
  const slider = document.querySelector<HTMLInputElement>('input[type="range"]:not(:disabled)');
  if (slider && slider.getBoundingClientRect().width) {
    const old = slider.value;
    const min = Number(slider.min || 0);
    const max = Number(slider.max || 100);
    slider.valueAsNumber = Number(old) > (max + min) / 2 ? min + (max - min) * 0.25 : max;
    slider.dispatchEvent(new Event("input", { bubbles: true }));
    slider.dispatchEvent(new Event("change", { bubbles: true }));
    return slider.value !== old ? "滑块值可调" : "滑块值未变化";
  }
  const play = Array.from(document.querySelectorAll<HTMLButtonElement>("button:not(:disabled)"))
    .find(b => /开始|播放|启动|play|start/i.test(b.innerText) && b.getBoundingClientRect().width);
  if (play) {
    play.click();
    return "已点击开始或播放";
  }
  return "";
};

function sample(image: NativeImage, rect: PageState["surface"]) {
  const { width, height } = image.getSize();
  const pixels = image.resize({ width: 240, height: 160 }).toBitmap();
  const samples: number[] = [];
  const colors = new Set<number>();
  for (let y = 0; y < 160; y++) {
    for (let x = 0; x < 240; x++) {
      const px = x * width / 240;
      const py = y * height / 160;
      if (rect && (px < rect.x + 3 || py < rect.y + 3 ||
          px >= rect.x + rect.width - 3 || py >= rect.y + rect.height - 3)) continue;
      const offset = (y * 240 + x) * 4;
      const color = pixels.readUInt32LE(offset);
      colors.add(color);
      samples.push(color);
    }
  }
  return { samples, colors: colors.size };
}

// Keep text legible at the preview window's width. The worker accepts JPEGs up to 600,000 bytes.
export function encodeWebScreenshot(image: NativeImage): string {
  for (const [width, quality] of [[1000, 90], [1000, 78], [800, 75], [640, 60]]) {
    const jpeg = image.resize({ width }).toJPEG(quality);
    if (jpeg.length <= 600_000) return jpeg.toString("base64");
  }
  throw new Error("网页截图超出大小限制");
}

export async function checkWebPreview(access: WebCheck) {
  const errors = new Set<string>();
  const verified: string[] = [];
  const unverified: string[] = [];
  const win = createPreview(access, false, errors);
  const wc = win.webContents;
  const timer = setTimeout(() => { if (!win.isDestroyed()) win.destroy(); }, 22000);
  const evaluate = <T>(fn: () => T): Promise<T> =>
    wc.executeJavaScriptInIsolatedWorld(1001, [{ code: "(" + fn.toString() + ")()" }]);
  try {
    await win.loadURL(access.url);
    await delay(650);
    const state = await evaluate(inspectPage);
    const first = await wc.capturePage();
    await delay(500);
    const second = await wc.capturePage();
    const action = await evaluate(tryInteraction);
    await delay(400);
    const last = await wc.capturePage();
    const before = sample(first, state.surface);
    const during = sample(second, state.surface);
    const after = sample(last, state.surface);
    const changed = (a: number[], b: number[]) => a.filter((color, i) => color !== b[i]).length >= 4;
    const moved = changed(before.samples, during.samples);
    let screenshot = second;
    let playing = moved;
    if (!moved && access.animation && action) {
      await delay(500);
      screenshot = await wc.capturePage();
      playing = changed(after.samples, sample(screenshot, state.surface).samples);
    }
    const visible = Math.max(before.colors, during.colors, after.colors) > 1;
    if (!visible || (!state.surface && !state.text && !state.controls && !playing)) errors.add("页面或绘图区域为空白");
    else if (access.visual && !state.surface && !playing) errors.add("未检测到绘图主体，仅有文字、控件或静态背景");
    else verified.push("页面有可见内容");
    if (playing) verified.push("间隔 500 毫秒的两帧有变化");
    else if (access.animation) errors.add("两次采样未检测到动画变化");
    if (action === "滑块值未变化") errors.add(action);
    else if (action) verified.push(action);
    else unverified.push("未找到可自动操作的滑块或开始按钮");
    if (action === "滑块值可调") unverified.push("滑块对实际速度的影响");
    if (access.visual || access.animation) unverified.push("主体身份、外观与动作是否符合愿望");
    return { status: errors.size ? "failed" : "passed", verified, unverified, errors: [...errors],
      image: encodeWebScreenshot(screenshot) };
  } finally {
    clearTimeout(timer);
    if (!win.isDestroyed()) win.destroy();
  }
}

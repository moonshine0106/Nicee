import type { WebContents } from "electron";
import { setTimeout as delay } from "node:timers/promises";

export interface WebInteractionOptions {
  animation: boolean;
  speed?: boolean;
  theme?: boolean;
  persistTheme?: boolean;
  playback?: boolean;
}

export interface WebInteraction {
  kind: "speed" | "playback" | "theme" | "persistTheme" | "range";
  label: string;
  status: "passed" | "failed" | "unverified";
  action: string;
  before: string;
  after: string;
  detail: string;
}

interface Control {
  index: number;
  type: string;
  label: string;
  hint: string;
  value: string;
  bounds: [number, number];
  x: number;
  y: number;
}

const controlSelector = 'button,input[type="button"],input[type="range"],[role="button"],[role="switch"]';

const readControls = (selector: string): Control[] => {
  const list: Control[] = [];
  Array.from(document.querySelectorAll<HTMLElement>(selector)).forEach((element, index) => {
    if (element.closest('a, [inert]') || element.matches(':disabled, [aria-disabled="true"]')) return;
    if (element instanceof HTMLButtonElement && element.form && element.type !== "button") return;
    const rect = element.getBoundingClientRect();
    const x = Math.round((Math.max(0, rect.left) + Math.min(innerWidth, rect.right)) / 2);
    const y = Math.round((Math.max(0, rect.top) + Math.min(innerHeight, rect.bottom)) / 2);
    const hit = document.elementFromPoint(x, y);
    if (!hit || !element.contains(hit) || !element.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return;
    const labelledBy = (element.getAttribute("aria-labelledby") || "").split(/\s+/)
      .map(id => document.getElementById(id)?.textContent || "").join(" ").trim();
    const input = element instanceof HTMLInputElement ? element : null;
    const labels = Array.from(input?.labels || []).map(label => label.innerText).join(" ");
    const label = element.getAttribute("aria-label") || labelledBy || labels ||
      element.title || element.innerText || (input?.type === "button" ? input.value : "");
    list.push({
      index,
      type: input?.type === "range" ? "range" : "button",
      label: label.replace(/\s+/g, " ").trim().slice(0, 300),
      hint: (element.id + " " + (input?.name || "")).slice(0, 300),
      value: input?.value || "",
      bounds: [Number(input?.min || 0), Number(input?.max || 100)],
      x, y,
    });
  });
  return list;
};

const focusControl = (selector: string, index: number) => {
  const element = document.querySelectorAll<HTMLElement>(selector)[index];
  element?.focus({ preventScroll: true });
  return document.activeElement === element;
};

interface MotionRate {
  key: string;
  rate: number;
  threshold: number;
  unit: string;
}

const readMotion = async (duration: number) => {
  const state = globalThis as typeof globalThis & {
    niceMotionIds?: WeakMap<object, number>;
    niceMotionNextId?: number;
  };
  // This global belongs to the isolated world and keeps element identities across samples.
  const ids = state.niceMotionIds ??= new WeakMap();
  const idFor = (target: object) => {
    let id = ids.get(target);
    if (id === undefined) {
      id = state.niceMotionNextId = (state.niceMotionNextId || 0) + 1;
      ids.set(target, id);
    }
    return id;
  };
  const ignored = 'button,input,select,textarea,label,output,[role="button"],[role="switch"],[aria-live]';
  const visible = (e: Element) => {
    const rect = e.getBoundingClientRect();
    const root = e instanceof SVGElement ? e.ownerSVGElement : null;
    const visibility = { opacityProperty: true, visibilityProperty: true };
    const shown = root ? root.checkVisibility(visibility) &&
      getComputedStyle(e).visibility === "visible" && Number(getComputedStyle(e).opacity) > 0 : e.checkVisibility(visibility);
    return rect.right > 0 && rect.bottom > 0 && rect.left < innerWidth && rect.top < innerHeight &&
      shown;
  };
  const candidates = Array.from(document.body.querySelectorAll("*")).slice(0, 600)
    .filter(e => !e.closest(ignored) && visible(e));
  const opaque = candidates.some(e => e.matches("canvas,iframe,object,embed,img"));
  const animated = document.getAnimations().filter(animation => {
    const effect = animation.effect;
    if (!(effect instanceof KeyframeEffect) || !(effect.target instanceof Element)
        || effect.target.closest(ignored) || !visible(effect.target)) return false;
    const motion = ["transform", "translate", "rotate", "scale", "d", "offsetDistance", "backgroundPosition", "strokeDashoffset"];
    const frames = effect.getKeyframes() as Record<string, unknown>[];
    return motion.some(name => new Set(frames.map(frame => frame[name]).filter(v => v !== undefined)).size > 1);
  }).slice(0, 100);
  const streams = new Map<string, { values: number[]; time: number; speeds: number[]; threshold: number; unit: string }>();
  const add = (key: string, values: number[], time: number, threshold: number, unit: string, angle = false) => {
    if (!values.every(Number.isFinite)) return;
    const previous = streams.get(key);
    if (previous) {
      const elapsed = (time - previous.time) / 1000;
      if (elapsed > 0 && elapsed < 0.22) {
        const delta = values.map((value, i) => value - previous.values[i]);
        const distance = angle ? Math.abs(Math.atan2(Math.sin(delta[0]), Math.cos(delta[0]))) : Math.hypot(...delta);
        previous.speeds.push(distance / elapsed);
      }
      previous.values = values;
      previous.time = time;
    } else streams.set(key, { values, time, speeds: [], threshold, unit });
  };
  const start = performance.now();
  let lastFrame = start - 60;
  do {
    const time = await new Promise<number>(requestAnimationFrame);
    if (time - lastFrame < 55) continue;
    lastFrame = time;
    for (const e of candidates) {
      if (!e.isConnected) continue;
      const id = idFor(e);
      const rect = e.getBoundingClientRect();
      add(id + "-position", [rect.x, rect.y], time, 5, "像素/秒");
      const transform = getComputedStyle(e).transform;
      if (transform !== "none") {
        const matrix = new DOMMatrixReadOnly(transform);
        if (matrix.is2D) {
          add(id + "-translation", [matrix.e, matrix.f], time, 5, "坐标单位/秒");
          add(id + "-rotation", [Math.atan2(matrix.b, matrix.a)], time, 0.04, "弧度/秒", true);
        }
      }
      if (e instanceof HTMLVideoElement) add(id + "-video", [e.currentTime], time, 0.05, "视频秒/秒");
    }
    for (const animation of animated) {
      const timing = animation.effect?.getComputedTiming();
      if (timing?.progress == null || timing.currentIteration == null) continue;
      // Counting iterations avoids mistaking loop boundaries for unusually large motion.
      const phase = timing.currentIteration + timing.progress;
      add(idFor(animation) + "-phase", [phase], time, 0.04, "动画周期/秒");
    }
  } while (lastFrame - start < duration);
  const rates: MotionRate[] = [];
  for (const [key, stream] of streams) {
    if (stream.speeds.length < 5) continue;
    const speeds = stream.speeds.slice().sort((a, b) => a - b);
    const rate = speeds[Math.floor(speeds.length / 2)];
    const spread = speeds[Math.floor(speeds.length * 0.75)] - speeds[Math.floor(speeds.length * 0.25)];
    if (spread <= Math.max(rate * 0.22, stream.threshold / 2)) {
      rates.push({ key, rate, threshold: stream.threshold, unit: stream.unit });
    }
  }
  return { rates, opaque };
};

const readPalette = (): string[] => {
  const candidates = [document.documentElement, document.body,
    ...Array.from(document.querySelectorAll("main,header,nav,section,article,footer,#app,#root,h1,h2")).slice(0, 35)];
  return candidates.flatMap(e => {
    const rect = e.getBoundingClientRect();
    if (rect.width < 24 || rect.height < 16 || rect.right < 0 || rect.bottom < 0 ||
        rect.left > innerWidth || rect.top > innerHeight ||
        !e.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return [];
    const style = getComputedStyle(e);
    return [style.backgroundColor, style.color];
  });
};

function changedColor(before: string[], after: string[]) {
  if (!before.length || before.length !== after.length) return -1;
  const paint = (value: string) => value.match(/^rgba?\(([\d.]+), ([\d.]+), ([\d.]+)(?:, ([\d.]+))?\)$/)?.slice(1).map(Number);
  const changes = before.map((value, index) => {
    if (value === after[index]) return 0;
    const a = paint(value);
    const b = paint(after[index]);
    if (!a || !b) return 0;
    // Transparent pixels reveal the ancestor, so compare these with a neutral baseline.
    const color = (c: number[]) => c.slice(0, 3).map(channel => 255 + (channel - 255) * (Number.isFinite(c[3]) ? c[3] : 1));
    return Math.hypot(...color(a).map((channel, i) => channel - color(b)[i]));
  });
  const background = changes.findIndex((distance, index) => index % 2 === 0 && distance > 65);
  if (background !== -1) return background;
  return changes.filter(distance => distance > 45).length >= 2 ? changes.findIndex(distance => distance > 45) : -1;
}

const playbackLabel = (label: string) => {
  if (/^(?:▶\uFE0F?\s*)?(?:开始|播放|启动|继续)(?:播放|动画|演示|模拟|运动|骑行)?$|^▶\uFE0F?$|^(?:play|start|resume)(?:\s+(?:animation|simulation|demo|playback))?$/i.test(label)) return "play";
  if (/^(?:⏸\uFE0F?\s*)?(?:暂停|停止)(?:播放|动画|演示|模拟|运动|骑行)?$|^⏸\uFE0F?$|^(?:pause|stop)(?:\s+(?:animation|simulation|demo|playback))?$/i.test(label)) return "pause";
  return "";
};

const themeLabel = (label: string) => /^(?:(?:[☀☾🌙🌞]\uFE0F?)\s*)?(?:主题(?:切换|开关)?|(?:切换|更换)(?:主题|配色|(?:深色|浅色|夜间|暗色|暗黑|白天)模式)|(?:深色|浅色|夜间|暗色|暗黑|白天)(?:模式|主题)|(?:toggle |switch )?(?:theme|dark mode|light mode|color scheme)|(?:dark|light) theme|switch to (?:dark|light)(?: mode| theme)?|[☀☾🌙🌞]\uFE0F?)$/i.test(label);
const speedLabel = (c: Control) =>
  /速度|速率|倍速|\bspeed\b|\b(?:playback|animation)\s+rate\b/i.test(c.label) ||
  /(?:^|[ _-])(?:speed|playbackrate|animationrate)(?:$|[ _-])/i.test(c.hint);

function helper(wc: WebContents) {
  type Args = (string | number)[];
  const evaluate = <A extends Args, T>(fn: (...args: A) => T, ...args: A): Promise<Awaited<T>> =>
    wc.executeJavaScriptInIsolatedWorld(1001, [{ code: "(" + fn.toString() + ")(..." + JSON.stringify(args) + ")" }]);
  const controls = () => evaluate(readControls, controlSelector);
  const range = async (control: Control, key: "Home" | "End") => {
    const fresh = (await controls()).find(c => c.index === control.index && c.type === "range");
    if (!fresh || !await evaluate(focusControl, controlSelector, fresh.index)) return undefined;
    wc.sendInputEvent({ type: "keyDown", keyCode: key });
    wc.sendInputEvent({ type: "keyUp", keyCode: key });
    await delay(110);
    return (await controls()).find(c => c.index === fresh.index && c.type === "range")?.value;
  };
  const click = (control: Control) => {
    const { x, y } = control;
    wc.sendInputEvent({ type: "mouseMove", x, y });
    wc.sendInputEvent({ type: "mouseDown", x, y, button: "left", clickCount: 1 });
    wc.sendInputEvent({ type: "mouseUp", x, y, button: "left", clickCount: 1 });
  };
  return { evaluate, controls, range, click };
}

type PageInput = ReturnType<typeof helper>;
type MotionObserver = () => Promise<boolean | undefined>;

function outcome(kind: WebInteraction["kind"], label: string, status: WebInteraction["status"],
  action: string, before: string, after: string, detail: string): WebInteraction {
  return { kind, label: label.slice(0, 300), status, action: action.slice(0, 300),
    before: before.slice(0, 300), after: after.slice(0, 300), detail: detail.slice(0, 300) };
}

async function checkSpeed(input: PageInput, control: Control) {
  const label = control.label || "速度滑块";
  const action = "用键盘依次调到最低、最高并恢复最低";
  const low = await input.range(control, "Home");
  if (low === undefined || Number(low) >= control.bounds[1]) {
    return outcome("speed", label, "unverified", action, control.value, low || "", "未能把滑块调到可用的低挡");
  }
  const slow = await input.evaluate(readMotion, 630);
  const high = await input.range(control, "End");
  if (high === undefined || !(Number(high) > Number(low))) {
    return outcome("speed", label, "unverified", action, low, high || "", "没有观察到滑块进入高挡");
  }
  const fast = await input.evaluate(readMotion, 630);
  const restored = await input.range(control, "Home");
  if (restored !== low) return outcome("speed", label, "unverified", action, low, high, "未能复测低挡");
  const repeat = await input.evaluate(readMotion, 630);
  const highRates = new Map(fast.rates.map(rate => [rate.key, rate.rate]));
  const repeatedRates = new Map(repeat.rates.map(rate => [rate.key, rate.rate]));
  const comparisons = slow.rates.flatMap(({ key, rate, threshold, unit }) => {
    const higher = highRates.get(key);
    const again = repeatedRates.get(key);
    if (higher === undefined || again === undefined || Math.max(rate, higher, again) < threshold ||
        Math.abs(rate - again) > Math.max(threshold / 2, Math.max(rate, again) * 0.25)) return [];
    return [{ rate: Math.max(rate, again), first: rate, higher, again, threshold, unit }];
  });
  const measured = ({ first, higher, again, unit }: typeof comparisons[number]) =>
    "同一轨迹低挡、高挡、恢复低挡分别为 " + [first, higher, again].map(rate => rate.toFixed(unit === "像素/秒" ? 1 : 2)).join(" / ") + " " + unit;
  const evidence = comparisons.find(({ rate, higher, threshold }) =>
    higher > rate * 1.25 && higher - rate >= threshold);
  if (evidence) {
    return outcome("speed", label, "passed", action, "低挡 " + low, "高挡 " + high,
      measured(evidence) + (evidence.rate >= evidence.threshold
        ? "，高挡约快 " + (evidence.higher / evidence.rate).toFixed(1) + " 倍"
        : "，两次低挡均近乎静止"));
  }
  const moving = comparisons.filter(({ rate }) => rate > 0);
  if (!slow.opaque && !fast.opaque && !repeat.opaque && moving.length > 0 &&
      moving.every(({ rate, higher, threshold }) => rate >= threshold && Math.abs(higher - rate) <= rate * 0.08)) {
    return outcome("speed", label, "failed", action, "低挡 " + low, "高挡 " + high,
      measured(moving[0]) + "，可追踪的持续运动速率基本相同");
  }
  return outcome("speed", label, "unverified", action, "低挡 " + low, "高挡 " + high,
    "挡位已改变，采样未能可靠比较实际运动速率");
}

async function checkPlayback(input: PageInput, control: Control, observe: MotionObserver, initial: boolean | undefined) {
  const action = "点击" + control.label;
  const expected = playbackLabel(control.label) === "play";
  input.click(control);
  await delay(220);
  const next = await observe();
  const before = initial === undefined ? "运动状态无法判定" : initial ? "画面持续运动" : "画面静止";
  const after = next === undefined ? "运动状态无法判定" : next ? "画面持续运动" : "画面静止";
  const passed = initial === !expected && next === expected;
  return { result: outcome("playback", control.label, passed ? "passed" : "unverified", action, before, after,
    passed ? "点击后的运动状态符合控件功能" : "未能可靠确认点击引起预期的运动变化"), moving: next === true };
}

async function checkTheme(input: PageInput, control: Control, reload: (() => Promise<void>) | undefined) {
  const before = await input.evaluate(readPalette);
  input.click(control);
  await delay(520);
  const after = await input.evaluate(readPalette);
  const index = changedColor(before, after);
  const changed = index >= 0;
  const paint = (palette: string[]) => (index % 2 === 0 ? "背景 " : "文字 ") + palette[index];
  const results = [outcome("theme", control.label, changed ? "passed" : "unverified", "点击主题控件",
    changed ? paint(before) : "初始页面配色", changed ? paint(after) : "未确认页面可见配色变化",
    changed ? "可见区域的背景或文字配色随操作改变" : "无法从采到的可见样式确认主题变化")];
  if (reload) {
    if (!changed) {
      results.push(outcome("persistTheme", control.label + " · 刷新保持", "unverified", "刷新页面", "", "", "尚未确认主题切换"));
      return results;
    }
    await reload();
    await delay(850);
    const refreshed = await input.evaluate(readPalette);
    const same = (a: string[], b: string[]) => a.length === b.length && a.every((color, i) => color === b[i]);
    const kept = same(refreshed, after);
    const reset = same(refreshed, before);
    results.push(outcome("persistTheme", control.label + " · 刷新保持", kept ? "passed" : reset ? "failed" : "unverified",
      "在同一预览窗口刷新", paint(after), kept || reset ? paint(refreshed) : "刷新后配色无法判定",
      kept ? "刷新前后可见区域配色一致" : reset ? "刷新使可见配色回到初始状态" : "刷新后的可见配色与两次采样均不一致"));
  }
  return results;
}

export async function checkWebInteractions(wc: WebContents, options: WebInteractionOptions,
  observeMotion: MotionObserver, initialMotion: boolean | undefined, reload: () => Promise<void>) {
  const input = helper(wc);
  const results: WebInteraction[] = [];
  let moving = initialMotion === true;
  const playback = (await input.controls()).filter(c => c.type === "button" && playbackLabel(c.label));
  const playbackControl = playback.find(c => playbackLabel(c.label) === (moving ? "pause" : "play"));
  if (options.playback || (options.animation && !moving)) {
    if (playbackControl) {
      const check = await checkPlayback(input, playbackControl, observeMotion, initialMotion);
      results.push(check.result);
      moving ||= check.moving;
      // Leave a running scene available for the speed measurement.
      if (options.speed && check.result.status === "passed" && playbackLabel(playbackControl.label) === "pause") {
        const resume = (await input.controls()).find(c => c.type === "button" && playbackLabel(c.label) === "play");
        if (resume) {
          input.click(resume);
          await delay(200);
        }
      }
    } else if (options.playback) {
      results.push(outcome("playback", "播放控件", "unverified", "", "", "", "未找到名称与画面状态匹配的可见播放控件"));
    }
  }
  const controls = await input.controls();
  const ranges = controls.filter(c => c.type === "range" && c.bounds[0] < c.bounds[1]);
  if (options.speed) {
    const candidates = ranges.filter(speedLabel);
    if (candidates.length === 1) results.push(await checkSpeed(input, candidates[0]));
    else results.push(outcome("speed", "速度滑块", "unverified", "", "", "",
      candidates.length ? "页面有多个速度滑块，无法确定对应的运动主体" : "未找到可见的速度滑块"));
  } else if (ranges.length === 1 && (options.animation || speedLabel(ranges[0]))) {
    const [range] = ranges;
    const target = Number(range.value) > (range.bounds[0] + range.bounds[1]) / 2 ? "Home" : "End";
    const value = await input.range(range, target);
    const changed = value !== undefined && value !== range.value;
    results.push(outcome("range", range.label || "滑块", changed ? "passed" : "unverified",
      "用键盘调整滑块", range.value, value ?? "", changed ? "滑块值可调" : "未能确认滑块值变化"));
  }
  if (options.theme || options.persistTheme) {
    const choices = (await input.controls()).filter(c => c.type === "button" && themeLabel(c.label));
    if (choices.length === 1) results.push(...await checkTheme(input, choices[0], options.persistTheme ? reload : undefined));
    else {
      const detail = choices.length ? "页面有多个主题控件，无法确定切换方式" : "未找到可见的主题切换控件";
      results.push(outcome("theme", "主题控件", "unverified", "", "", "", detail));
      if (options.persistTheme) results.push(outcome("persistTheme", "主题刷新保持", "unverified", "", "", "", detail));
    }
  }
  return { results, moving };
}

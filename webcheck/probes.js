// Browser-side acceptance rules adapted from Nice 0.8's webInteraction, webInteractionSteps and webPreview.
// This code runs in the trusted controller. DOM observations run in the project's isolated world.
"use strict";
function playbackLabel(label) {
    if (/^(?:▶\uFE0F?\s*)?(?:开始|播放|启动|继续|恢复)(?:播放|动画|演示|模拟|运动|骑行(?:动画|模拟)?)?$/.test(label) ||
        /^▶\uFE0F?$|^(?:play|start|resume)(?:\s+(?:animation|simulation|demo|playback|cycling(?: simulation)?))?$/i.test(label))
        return "play";
    if (/^(?:⏸\uFE0F?\s*)?(?:暂停|停止)(?:播放|动画|演示|模拟|运动|骑行(?:动画|模拟)?)?$/.test(label) ||
        /^⏸\uFE0F?$|^(?:pause|stop)(?:\s+(?:animation|simulation|demo|playback|cycling(?: simulation)?))?$/i.test(label))
        return "pause";
    return "";
}
function themeLabel(label) {
    return /^(?:(?:[☀☾🌙🌞]\uFE0F?)\s*)?(?:主题(?:切换|开关)?|(?:切换|更换)(?:到|为)?(?:主题|配色|(?:深色|浅色|亮色|夜间|暗色|暗黑|白天|日间)(?:模式|主题))|(?:深色|浅色|亮色|夜间|暗色|暗黑|白天|日间)(?:模式|主题)|(?:toggle |switch )?(?:theme|dark mode|light mode|color scheme)|(?:dark|light) theme|switch to (?:dark|light)(?: mode| theme)?|[☀☾🌙🌞]\uFE0F?)$/i.test(label);
}
const keys = ["Enter", "Space", "Tab", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
    "Home", "End", "PageUp", "PageDown"];
const properties = ["visible", "text", "value", "checked", "color", "backgroundColor", "scrollTop", "pressed"];
const aliases = ["@speed", "@play", "@pause", "@reset", "@theme", "@todoInput", "@todoAdd", "@todoItem", "@todoDone",
    "@reading", "@nextChapter", "@chapter"];
const actions = ["click", "key", "input", "range", "reload", "assert", "capture"];
function includes(choices, value) {
    return typeof value === "string" && choices.includes(value);
}
const numeric = (value) => typeof value === "number" && Number.isFinite(value);
function parseWebInteractionSteps(value) {
    if (value === undefined)
        return undefined;
    if (!Array.isArray(value) || value.length > 24)
        throw new Error("网页交互步骤格式无效");
    const slots = new Map();
    return value.map((item, index) => {
        const invalid = () => new Error(`第 ${index + 1} 步的网页交互参数无效`);
        if (!item || typeof item !== "object" || Array.isArray(item))
            throw invalid();
        const row = item;
        const { action, target, key, property, slot, expected, comparison } = row;
        if (!includes(actions, action))
            throw invalid();
        const fields = (...names) => {
            if (Object.keys(row).some(name => name !== "action" && !names.includes(name)))
                throw invalid();
        };
        if (action === "reload") {
            fields();
            return { action };
        }
        const checkedTarget = typeof target === "string" && target.trim() && target.length <= 240 &&
            !/[\u0000-\u001f\u007f]/.test(target) && (!target.startsWith("@") || includes(aliases, target)) ? target : undefined;
        if (action === "key") {
            fields("key", "target");
            if (!includes(keys, key) || (target !== undefined && !checkedTarget))
                throw invalid();
            return { action, key, ...(checkedTarget ? { target: checkedTarget } : {}) };
        }
        if (!checkedTarget)
            throw invalid();
        if (action === "click") {
            fields("target");
            return { action, target: checkedTarget };
        }
        if (action === "input") {
            fields("target", "value");
            if (typeof row.value !== "string" || row.value.length > 300 || row.value.includes("\0"))
                throw invalid();
            return { action, target: checkedTarget, value: row.value };
        }
        if (action === "range") {
            fields("target", "value");
            if (!numeric(row.value))
                throw invalid();
            return { action, target: checkedTarget, value: row.value };
        }
        if (!includes(properties, property))
            throw invalid();
        const observation = { target: checkedTarget, property };
        if (action === "capture" || comparison === "same" || comparison === "different") {
            fields("target", "property", "slot", ...(action === "capture" ? [] : ["comparison"]));
            if (typeof slot !== "string" || !/^[a-zA-Z][a-zA-Z0-9_-]{0,31}$/.test(slot))
                throw invalid();
            if (action === "capture") {
                slots.set(slot, property);
                return { action, ...observation, slot };
            }
            if (slots.get(slot) !== property || (comparison !== "same" && comparison !== "different"))
                throw invalid();
            return { action, ...observation, comparison, slot };
        }
        fields("target", "property", "comparison", "expected");
        if (comparison !== undefined && !includes(["equals", "contains", "atLeast"], comparison))
            throw invalid();
        if (property === "visible" || property === "checked" || property === "pressed") {
            if (typeof expected !== "boolean" || (comparison !== undefined && comparison !== "equals"))
                throw invalid();
        }
        else if (property === "scrollTop" || comparison === "atLeast") {
            if (!numeric(expected) || comparison === "contains" || (comparison === "atLeast" && property !== "scrollTop" && property !== "value"))
                throw invalid();
        }
        else if (!(typeof expected === "string" && expected.length <= 300) &&
            !(property === "value" && numeric(expected) && comparison !== "contains"))
            throw invalid();
        if (comparison === "contains" && !expected)
            throw invalid();
        return { action, ...observation, comparison, expected: expected };
    });
}
// Runs in an isolated browser world. The only page operations are local observations, scrolling and focus.
function inspectTarget(playback, theme, selector, intent, property, todoText = "", rangeValue) {
    const problem = (message) => ({ problem: message });
    const text = (value) => value.replace(/\s+/g, " ").trim();
    const shown = (el) => el.checkVisibility({ opacityProperty: true, visibilityProperty: true }) && el.getClientRects().length > 0;
    const inViewport = (el) => {
        const rect = el.getBoundingClientRect();
        let left = Math.max(rect.left, 0);
        let top = Math.max(rect.top, 0);
        let right = Math.min(rect.right, innerWidth);
        let bottom = Math.min(rect.bottom, innerHeight);
        for (let parent = el.parentElement; parent && right > left && bottom > top; parent = parent.parentElement) {
            const style = getComputedStyle(parent);
            const bounds = parent.getBoundingClientRect();
            if (style.overflowX !== "visible") {
                left = Math.max(left, bounds.left);
                right = Math.min(right, bounds.right);
            }
            if (style.overflowY !== "visible") {
                top = Math.max(top, bounds.top);
                bottom = Math.min(bottom, bounds.bottom);
            }
        }
        return right > left && bottom > top;
    };
    const label = (el) => {
        const labelledBy = (el.getAttribute("aria-labelledby") || "").split(/\s+/)
            .map(id => document.getElementById(id)?.textContent || "").join(" ");
        const native = el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement ? el : null;
        return text(el.getAttribute("aria-label") || labelledBy.trim() ||
            Array.from(native?.labels || []).map(item => item.innerText).join(" ") ||
            el.getAttribute("title") || (native?.type === "button" || native?.type === "submit" ? native.value : "") ||
            (el instanceof HTMLElement ? el.innerText : el.textContent) || "");
    };
    const select = (value) => Array.from(document.querySelectorAll(value));
    const buttons = 'button,input[type="button"],input[type="submit"],[role="button"],a[href]';
    const labelled = (elements, pattern) => elements.filter(el => pattern.test(label(el)));
    const textbox = 'textarea,input:not([type]),input[type="text"],input[type="search"],input[type="email"],input[type="number"],input[type="url"],input[type="tel"]';
    const taskSelector = 'li,[role="listitem"],[data-todo-item],.todo-item,.task-item';
    const taskRow = (box) => box.closest(taskSelector) ??
        (box instanceof HTMLInputElement && box.labels?.length === 1 ? box.labels[0] : null);
    const matchingTask = (row) => row instanceof HTMLElement && text(row.innerText).includes(todoText);
    const semantic = (alias) => {
        switch (alias) {
            case "@speed":
                return select('input[type="range"]').filter(el => /速度|速率|倍速|speed|playback.?rate|animation.?rate/i.test(label(el) + " " + el.id + " " + el.getAttribute("name")));
            case "@play":
                return select(buttons).filter(el => playback(label(el)) === "play");
            case "@pause":
                return select(buttons).filter(el => playback(label(el)) === "pause");
            case "@reset":
                return labelled(select(buttons + ',input[type="reset"]'), /^(?:重置|复位|恢复默认)(?:设置|速度|场景|模拟|骑行)?$|^(?:reset|restore defaults)(?: (?:speed|settings|simulation))?$/i);
            case "@theme":
                return select(buttons + ',[role="switch"]').filter(el => theme(label(el)));
            case "@todoInput": {
                const inputs = select(textbox).filter(shown);
                const named = inputs.filter(el => /待办|任务|事项|todo|task/i.test(label(el) + " " + el.id + " " + el.getAttribute("placeholder")));
                return named.length ? named : inputs;
            }
            case "@todoAdd":
                return labelled(select(buttons), /^(?:[+＋]\s*)?(?:添加|新增|创建)(?:待办|任务|事项)?$|^[+＋]$|^add(?: (?:todo|task|item))?$/i);
            case "@todoItem":
            case "@todoDone": {
                const boxes = select('input[type="checkbox"],[role="checkbox"]').filter(shown);
                const matching = todoText ? boxes.filter(box => matchingTask(taskRow(box))) : boxes;
                if (alias === "@todoDone")
                    return matching;
                const rows = [...new Set(matching.map(taskRow).filter((row) => !!row))];
                return rows.length || !todoText ? rows : select(taskSelector).filter(matchingTask);
            }
            case "@reading": {
                const containers = select('main,article,section,div,[role="main"]').filter(el => shown(el) &&
                    el.clientHeight > 0 && el.scrollHeight > el.clientHeight + 20 && /auto|scroll/.test(getComputedStyle(el).overflowY));
                return containers.length ? containers : document.scrollingElement ? [document.scrollingElement] : [];
            }
            case "@nextChapter":
                return labelled(select(buttons), /^(?:下一章|下一节|后续章节)\s*[→›»]?\s*$|^next\s+(?:chapter|section)\s*[→›»]?$/i);
            case "@chapter": {
                const headings = select('h1,h2,h3,[role="heading"]').filter(shown);
                const named = headings.filter(el => /chapter|章节/i.test(el.id + " " + el.className) ||
                    /^(?:第[^\s]{1,8}[章节回]|chapter\s+\d+)/i.test(label(el)) || el.hasAttribute("data-chapter-title"));
                return named.length ? named : headings.filter(el => el.closest('article,[role="article"]'));
            }
            default:
                return [];
        }
    };
    const alias = selector.startsWith("@");
    let matches;
    try {
        matches = (alias ? semantic(selector) : select(selector)).filter(shown);
    }
    catch {
        return problem("选择器格式无效");
    }
    if (matches.length > 1)
        return problem("定位到多个可见元素");
    const el = matches[0];
    if (intent === "observe" && property === "visible" && !alias)
        return { value: !!el && inViewport(el) };
    if (!el)
        return problem("未找到可定位的可见元素");
    if (el.matches('input[type="password"],input[type="file"]'))
        return problem("此类输入控件不可用于网页验收");
    const input = el instanceof HTMLInputElement ? el : null;
    if (intent === "observe") {
        if (property === "visible")
            return { value: inViewport(el) };
        if (!inViewport(el))
            return problem("元素在当前视口之外");
        switch (property) {
            case "text": return { value: text(el instanceof HTMLElement ? el.innerText : el.textContent || "").slice(0, 4096) };
            case "value":
                if (input?.type === "range")
                    return { value: input.valueAsNumber };
                if (input)
                    return { value: input.value };
                if (el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement || el instanceof HTMLOutputElement)
                    return { value: el.value };
                break;
            case "checked":
                if (input?.type === "checkbox" || input?.type === "radio")
                    return { value: input.checked };
                if (el.getAttribute("aria-checked") === "true" || el.getAttribute("aria-checked") === "false")
                    return { value: el.getAttribute("aria-checked") === "true" };
                break;
            case "pressed":
                if (el.getAttribute("aria-pressed") === "true" || el.getAttribute("aria-pressed") === "false")
                    return { value: el.getAttribute("aria-pressed") === "true" };
                break;
            case "scrollTop": return { value: el.scrollTop };
            case "color": return { value: getComputedStyle(el).color };
            case "backgroundColor": return { value: getComputedStyle(el).backgroundColor };
        }
        return problem("元素没有可核对的属性");
    }
    if (el.closest('[inert], :disabled, [aria-disabled="true"]'))
        return problem("控件不可操作");
    if (intent === "range" && input?.type !== "range")
        return problem("目标不是原生滑块");
    if (intent === "input" && (!el.matches(textbox) || el.matches(":read-only")))
        return problem("目标不是可编辑的文本输入框");
    el.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" });
    const rect = el.getBoundingClientRect();
    const point = {
        x: Math.round((Math.max(0, rect.left) + Math.min(innerWidth - 1, rect.right)) / 2),
        y: Math.round((Math.max(0, rect.top) + Math.min(innerHeight - 1, rect.bottom)) / 2),
    };
    if (intent === "click" || intent === "range") {
        const hit = document.elementFromPoint(point.x, point.y);
        if (!inViewport(el) || !hit || !el.contains(hit))
            return problem("控件被遮挡或没有可点击区域");
        const anchor = hit.closest("a[href]");
        const file = hit.closest("label")?.control;
        if ((anchor instanceof HTMLAnchorElement && (anchor.origin !== location.origin || anchor.hasAttribute("download") ||
            !["", "_self"].includes(anchor.target))) || (file instanceof HTMLInputElement && file.type === "file") ||
            hit.matches('input[type="file"]'))
            return problem("该控件不能在隔离预览中打开");
        if (intent === "click")
            return { point };
    }
    if (!(el instanceof HTMLElement))
        return problem("控件无法获得键盘焦点");
    if (el !== document.scrollingElement) {
        el.focus({ preventScroll: true });
        if (document.activeElement !== el)
            return problem("控件无法获得键盘焦点");
    }
    else if (document.activeElement instanceof HTMLElement)
        document.activeElement.blur();
    if (intent === "input" && (input || el instanceof HTMLTextAreaElement))
        (input || el).select();
    if (intent === "range" && input) {
        const style = getComputedStyle(input);
        const vertical = /vertical|sideways/.test(style.writingMode) || input.getAttribute("orient") === "vertical";
        const min = input.min && Number.isFinite(Number(input.min)) ? Number(input.min) : 0;
        const max = input.max && Number.isFinite(Number(input.max)) ? Number(input.max) : 100;
        const increment = input.step === "any" ? 0 : Number(input.step) > 0 ? Number(input.step) : 1;
        const range = { value: input.valueAsNumber, min, max, increment };
        if (rangeValue !== undefined && rangeValue > min && rangeValue < max) {
            // The track click is approximate. Only use it if the coordinates hit this slider, then read its actual value.
            const ratio = (rangeValue - min) / (max - min);
            const span = vertical ? rect.height : rect.width;
            const offset = (ratio - 0.5) * Math.max(0, span - 16) * (style.direction === "rtl" ? -1 : 1);
            const x = Math.round(rect.left + rect.width / 2 + (vertical ? 0 : offset));
            const y = Math.round(rect.top + rect.height / 2 + (vertical ? offset : 0));
            if (document.elementFromPoint(x, y) === input)
                range.trackPoint = { x, y };
        }
        return { range };
    }
    return { ready: true };
}
async function runWebInteractionSteps(wc, steps, reload) {
    const slots = new Map();
    let todoText = "";
    const inspect = (target, intent, property, value) => wc.executeJavaScriptInIsolatedWorld(1001, [{ code: `(${inspectTarget.toString()})(${playbackLabel.toString()}, ${themeLabel.toString()},
      ...${JSON.stringify([target, intent, property, todoText, value])})` }]);
    const click = ({ x, y }) => {
        wc.sendInputEvent({ type: "mouseMove", x, y });
        wc.sendInputEvent({ type: "mouseDown", x, y, button: "left", clickCount: 1 });
        wc.sendInputEvent({ type: "mouseUp", x, y, button: "left", clickCount: 1 });
    };
    const key = (code) => {
        const keyCode = code.replace(/^Arrow/, "");
        wc.sendInputEvent({ type: "keyDown", keyCode });
        if (code === "Enter" || code === "Space")
            wc.sendInputEvent({ type: "char", keyCode: code === "Enter" ? "\r" : " " });
        wc.sendInputEvent({ type: "keyUp", keyCode });
    };
    const show = (value) => typeof value === "string" ? value.trim().slice(0, 300) || "（空文本）" : String(value);
    const equal = (actual, expected) => typeof expected === "number" &&
        (typeof actual === "number" || (typeof actual === "string" && actual.trim() !== ""))
        ? Math.abs(Number(actual) - expected) <= Math.max(1e-9, Math.abs(expected) * 1e-9) : actual === expected;
    const adjustRange = async (target, value, range) => {
        const read = () => inspect(target, "observe", "value");
        if (value < range.min || value > range.max)
            return read();
        let actual = range.value;
        if (equal(actual, value))
            return { value: actual };
        if (value === range.min || value === range.max)
            key(value === range.min ? "Home" : "End");
        else {
            if (Math.abs(actual - value) / range.increment > 30) {
                const edge = Math.abs(value - range.min) < Math.abs(range.max - value) ? "Home" : "End";
                if (Math.min(value - range.min, range.max - value) / range.increment <= 30)
                    key(edge);
                else if (range.trackPoint)
                    click(range.trackPoint);
                await delay(50);
                const observed = await read();
                if (!("value" in observed) || typeof observed.value !== "number")
                    return observed;
                actual = observed.value;
            }
            const count = Math.round(Math.abs(actual - value) / range.increment);
            if (count <= 30)
                for (let i = 0; i < count; i++)
                    key(value > actual ? "ArrowUp" : "ArrowDown");
        }
        await delay(50);
        return read();
    };
    const results = [];
    for (const step of steps) {
        const row = { index: results.length + 1, action: step.action,
            target: "target" in step ? step.target ?? "" : "", status: "passed", expected: "", actual: "" };
        results.push(row);
        try {
            if (step.action === "reload") {
                row.expected = "在当前窗口刷新网页";
                await reload();
                await delay(350);
                row.actual = "页面已重新加载";
            }
            else if (step.action === "assert" || step.action === "capture") {
                const comparison = step.action === "assert" ? step.comparison ?? "equals" : undefined;
                const expected = "expected" in step ? step.expected : slots.get(step.slot);
                row.expected = step.action === "capture" ? `记录 ${step.property} 到 ${step.slot}` :
                    `${step.property} ${comparison === "same" ? "保持" : comparison === "different" ? "不同于" : comparison === "contains"
                        ? "包含" : comparison === "atLeast" ? "至少为" : "等于"} ${show(expected ?? "")}`.slice(0, 300);
                const matches = (value) => {
                    if (comparison === "contains")
                        return typeof value === "string" && value.includes(String(expected));
                    if (comparison === "atLeast")
                        return (typeof value === "number" || (typeof value === "string" && value.trim() !== "")) &&
                            Number(value) >= Number(expected);
                    if (comparison === "different")
                        return expected !== undefined && typeof value === typeof expected && !equal(value, expected);
                    return expected !== undefined && equal(value, expected);
                };
                let observed = await inspect(step.target, "observe", step.property);
                if (step.action === "assert")
                    for (let i = 0; i < 5 && (!("value" in observed) || !matches(observed.value)); i++) {
                        await delay(120);
                        observed = await inspect(step.target, "observe", step.property);
                    }
                if ("value" in observed) {
                    row.actual = show(observed.value);
                    if (step.action === "capture")
                        slots.set(step.slot, observed.value);
                    else if (!matches(observed.value))
                        row.status = "failed";
                }
                else {
                    row.actual = "problem" in observed ? observed.problem : "无法读取页面属性";
                    row.status = "unverified";
                }
            }
            else {
                row.expected = step.action === "click" ? "点击可见目标" : step.action === "key" ? `按 ${step.key}` :
                    step.action === "input" ? "填写文本输入框" : `将滑块调到 ${step.value}`;
                const intent = step.action === "key" ? "focus" : step.action;
                const target = step.target ? await inspect(step.target, intent, undefined, step.action === "range" ? step.value : undefined)
                    : { ready: true };
                if ("problem" in target) {
                    row.status = "unverified";
                    row.actual = target.problem;
                }
                else if (step.action === "click" && "point" in target) {
                    click(target.point);
                    row.actual = "已发送点击";
                }
                else if (step.action === "key") {
                    key(step.key);
                    row.actual = "已发送按键";
                    if (step.key === "PageDown" || step.key === "PageUp")
                        await delay(300);
                }
                else if (step.action === "input") {
                    if (!step.value)
                        key("Backspace");
                    else
                        await wc.insertText(step.value);
                    if (step.target === "@todoInput")
                        todoText = step.value.replace(/\s+/g, " ").trim();
                    row.actual = "已发送文本输入";
                }
                else if (step.action === "range" && "range" in target) {
                    const observed = await adjustRange(step.target, step.value, target.range);
                    row.actual = "value" in observed ? show(observed.value) : "problem" in observed ? observed.problem : "无法读取滑块值";
                    if (!("value" in observed))
                        row.status = "unverified";
                    else if (!equal(observed.value, step.value))
                        row.status = "failed";
                }
                else {
                    row.status = "unverified";
                    row.actual = "无法执行操作";
                }
                await delay(100);
            }
        }
        catch {
            row.status = "unverified";
            row.actual = "浏览器未完成此步骤";
        }
        if (row.status !== "passed")
            break;
    }
    return results;
}
const controlSelector = 'button,input[type="button"],input[type="range"],[role="button"],[role="switch"]';
const readControls = (selector) => {
    const list = [];
    Array.from(document.querySelectorAll(selector)).forEach((element, index) => {
        if (element.closest('a, [inert]') || element.matches(':disabled, [aria-disabled="true"]'))
            return;
        if (element instanceof HTMLButtonElement && element.form && element.type !== "button")
            return;
        const rect = element.getBoundingClientRect();
        const x = Math.round((Math.max(0, rect.left) + Math.min(innerWidth, rect.right)) / 2);
        const y = Math.round((Math.max(0, rect.top) + Math.min(innerHeight, rect.bottom)) / 2);
        const hit = document.elementFromPoint(x, y);
        if (!hit || !element.contains(hit) || !element.checkVisibility({ opacityProperty: true, visibilityProperty: true }))
            return;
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
const focusControl = (selector, index) => {
    const element = document.querySelectorAll(selector)[index];
    element?.focus({ preventScroll: true });
    return document.activeElement === element;
};
const readMotion = async (duration) => {
    const state = globalThis;
    // This global belongs to the isolated world and keeps element identities across samples.
    const ids = state.niceMotionIds ??= new WeakMap();
    const idFor = (target) => {
        let id = ids.get(target);
        if (id === undefined) {
            id = state.niceMotionNextId = (state.niceMotionNextId || 0) + 1;
            ids.set(target, id);
        }
        return id;
    };
    const ignored = 'button,input,select,textarea,label,output,[role="button"],[role="switch"],[aria-live]';
    const visible = (e) => {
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
            || effect.target.closest(ignored) || !visible(effect.target))
            return false;
        const motion = ["transform", "translate", "rotate", "scale", "d", "offsetDistance", "backgroundPosition", "strokeDashoffset"];
        const frames = effect.getKeyframes();
        return motion.some(name => new Set(frames.map(frame => frame[name]).filter(v => v !== undefined)).size > 1);
    }).slice(0, 100);
    const streams = new Map();
    const add = (key, values, time, threshold, unit, angle = false) => {
        if (!values.every(Number.isFinite))
            return;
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
        }
        else
            streams.set(key, { values, time, speeds: [], threshold, unit });
    };
    const start = performance.now();
    let lastFrame = start - 60;
    do {
        const time = await new Promise(requestAnimationFrame);
        if (time - lastFrame < 55)
            continue;
        lastFrame = time;
        for (const e of candidates) {
            if (!e.isConnected)
                continue;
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
            if (e instanceof HTMLVideoElement)
                add(id + "-video", [e.currentTime], time, 0.05, "视频秒/秒");
        }
        for (const animation of animated) {
            const timing = animation.effect?.getComputedTiming();
            if (timing?.progress == null || timing.currentIteration == null)
                continue;
            // Counting iterations avoids mistaking loop boundaries for unusually large motion.
            const phase = timing.currentIteration + timing.progress;
            add(idFor(animation) + "-phase", [phase], time, 0.04, "动画周期/秒");
        }
    } while (lastFrame - start < duration);
    const rates = [];
    for (const [key, stream] of streams) {
        if (stream.speeds.length < 5)
            continue;
        const speeds = stream.speeds.slice().sort((a, b) => a - b);
        const rate = speeds[Math.floor(speeds.length / 2)];
        const spread = speeds[Math.floor(speeds.length * 0.75)] - speeds[Math.floor(speeds.length * 0.25)];
        if (spread <= Math.max(rate * 0.22, stream.threshold / 2)) {
            rates.push({ key, rate, threshold: stream.threshold, unit: stream.unit });
        }
    }
    return { rates, opaque };
};
const readPalette = () => {
    const candidates = [document.documentElement, document.body,
        ...Array.from(document.querySelectorAll("main,header,nav,section,article,footer,#app,#root,h1,h2")).slice(0, 35)];
    return candidates.flatMap(e => {
        const rect = e.getBoundingClientRect();
        if (rect.width < 24 || rect.height < 16 || rect.right < 0 || rect.bottom < 0 ||
            rect.left > innerWidth || rect.top > innerHeight ||
            !e.checkVisibility({ opacityProperty: true, visibilityProperty: true }))
            return [];
        const style = getComputedStyle(e);
        return [style.backgroundColor, style.color];
    });
};
function changedColor(before, after) {
    if (!before.length || before.length !== after.length)
        return -1;
    const paint = (value) => value.match(/^rgba?\(([\d.]+), ([\d.]+), ([\d.]+)(?:, ([\d.]+))?\)$/)?.slice(1).map(Number);
    const changes = before.map((value, index) => {
        if (value === after[index])
            return 0;
        const a = paint(value);
        const b = paint(after[index]);
        if (!a || !b)
            return 0;
        // Transparent pixels reveal the ancestor, so compare these with a neutral baseline.
        const color = (c) => c.slice(0, 3).map(channel => 255 + (channel - 255) * (Number.isFinite(c[3]) ? c[3] : 1));
        return Math.hypot(...color(a).map((channel, i) => channel - color(b)[i]));
    });
    const background = changes.findIndex((distance, index) => index % 2 === 0 && distance > 65);
    if (background !== -1)
        return background;
    return changes.filter(distance => distance > 45).length >= 2 ? changes.findIndex(distance => distance > 45) : -1;
}
const speedLabel = (c) => /速度|速率|倍速|\bspeed\b|\b(?:playback|animation)\s+rate\b/i.test(c.label) ||
    /(?:^|[ _-])(?:speed|playbackrate|animationrate)(?:$|[ _-])/i.test(c.hint);
function helper(wc) {
    const evaluate = (fn, ...args) => wc.executeJavaScriptInIsolatedWorld(1001, [{ code: "(" + fn.toString() + ")(..." + JSON.stringify(args) + ")" }]);
    const controls = () => evaluate(readControls, controlSelector);
    const range = async (control, key) => {
        const fresh = (await controls()).find(c => c.index === control.index && c.type === "range");
        if (!fresh || !await evaluate(focusControl, controlSelector, fresh.index))
            return undefined;
        wc.sendInputEvent({ type: "keyDown", keyCode: key });
        wc.sendInputEvent({ type: "keyUp", keyCode: key });
        await delay(110);
        return (await controls()).find(c => c.index === fresh.index && c.type === "range")?.value;
    };
    const click = (control) => {
        const { x, y } = control;
        wc.sendInputEvent({ type: "mouseMove", x, y });
        wc.sendInputEvent({ type: "mouseDown", x, y, button: "left", clickCount: 1 });
        wc.sendInputEvent({ type: "mouseUp", x, y, button: "left", clickCount: 1 });
    };
    return { evaluate, controls, range, click };
}
function outcome(kind, label, status, action, before, after, detail) {
    return { kind, label: label.slice(0, 300), status, action: action.slice(0, 300),
        before: before.slice(0, 300), after: after.slice(0, 300), detail: detail.slice(0, 300) };
}
async function checkSpeed(input, control) {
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
    if (restored !== low)
        return outcome("speed", label, "unverified", action, low, high, "未能复测低挡");
    const repeat = await input.evaluate(readMotion, 630);
    const highRates = new Map(fast.rates.map(rate => [rate.key, rate.rate]));
    const repeatedRates = new Map(repeat.rates.map(rate => [rate.key, rate.rate]));
    const comparisons = slow.rates.flatMap(({ key, rate, threshold, unit }) => {
        const higher = highRates.get(key);
        const again = repeatedRates.get(key);
        if (higher === undefined || again === undefined || Math.max(rate, higher, again) < threshold ||
            Math.abs(rate - again) > Math.max(threshold / 2, Math.max(rate, again) * 0.25))
            return [];
        return [{ rate: Math.max(rate, again), first: rate, higher, again, threshold, unit }];
    });
    const measured = ({ first, higher, again, unit }) => "同一轨迹低挡、高挡、恢复低挡分别为 " + [first, higher, again].map(rate => rate.toFixed(unit === "像素/秒" ? 1 : 2)).join(" / ") + " " + unit;
    const evidence = comparisons.find(({ rate, higher, threshold }) => higher > rate * 1.25 && higher - rate >= threshold);
    if (evidence) {
        return outcome("speed", label, "passed", action, "低挡 " + low, "高挡 " + high, measured(evidence) + (evidence.rate >= evidence.threshold
            ? "，高挡约快 " + (evidence.higher / evidence.rate).toFixed(1) + " 倍"
            : "，两次低挡均近乎静止"));
    }
    const moving = comparisons.filter(({ rate }) => rate > 0);
    if (!slow.opaque && !fast.opaque && !repeat.opaque && moving.length > 0 &&
        moving.every(({ rate, higher, threshold }) => rate >= threshold && Math.abs(higher - rate) <= rate * 0.08)) {
        return outcome("speed", label, "failed", action, "低挡 " + low, "高挡 " + high, measured(moving[0]) + "，可追踪的持续运动速率基本相同");
    }
    return outcome("speed", label, "unverified", action, "低挡 " + low, "高挡 " + high, "挡位已改变，采样未能可靠比较实际运动速率");
}
async function checkPlayback(input, control, observe, initial) {
    const action = "点击" + control.label;
    const expected = playbackLabel(control.label) === "play";
    input.click(control);
    await delay(220);
    const next = await observe();
    const before = initial === undefined ? "运动状态无法判定" : initial ? "画面持续运动" : "画面静止";
    const after = next === undefined ? "运动状态无法判定" : next ? "画面持续运动" : "画面静止";
    const passed = initial === !expected && next === expected;
    return { result: outcome("playback", control.label, passed ? "passed" : "unverified", action, before, after, passed ? "点击后的运动状态符合控件功能" : "未能可靠确认点击引起预期的运动变化"), moving: next === true };
}
async function checkTheme(input, control, reload) {
    const before = await input.evaluate(readPalette);
    input.click(control);
    await delay(520);
    const after = await input.evaluate(readPalette);
    const index = changedColor(before, after);
    const changed = index >= 0;
    const paint = (palette) => (index % 2 === 0 ? "背景 " : "文字 ") + palette[index];
    const results = [outcome("theme", control.label, changed ? "passed" : "unverified", "点击主题控件", changed ? paint(before) : "初始页面配色", changed ? paint(after) : "未确认页面可见配色变化", changed ? "可见区域的背景或文字配色随操作改变" : "无法从采到的可见样式确认主题变化")];
    if (reload) {
        if (!changed) {
            results.push(outcome("persistTheme", control.label + " · 刷新保持", "unverified", "刷新页面", "", "", "尚未确认主题切换"));
            return results;
        }
        await reload();
        await delay(850);
        const refreshed = await input.evaluate(readPalette);
        const same = (a, b) => a.length === b.length && a.every((color, i) => color === b[i]);
        const kept = same(refreshed, after);
        const reset = same(refreshed, before);
        results.push(outcome("persistTheme", control.label + " · 刷新保持", kept ? "passed" : reset ? "failed" : "unverified", "在同一预览窗口刷新", paint(after), kept || reset ? paint(refreshed) : "刷新后配色无法判定", kept ? "刷新前后可见区域配色一致" : reset ? "刷新使可见配色回到初始状态" : "刷新后的可见配色与两次采样均不一致"));
    }
    return results;
}
async function checkWebInteractions(wc, options, observeMotion, initialMotion, reload) {
    const input = helper(wc);
    const results = [];
    let moving = initialMotion === true;
    const playback = (await input.controls()).filter(c => c.type === "button" && playbackLabel(c.label));
    const playbackChoices = playback.filter(c => playbackLabel(c.label) === (moving ? "pause" : "play"));
    const playbackControl = playbackChoices.length === 1 ? playbackChoices[0] : undefined;
    if (options.playback || options.resume || (options.animation && !moving)) {
        if (playbackControl) {
            const check = await checkPlayback(input, playbackControl, observeMotion, initialMotion);
            results.push(check.result);
            moving ||= check.moving;
            // A successful pause alone cannot verify that playback can resume.
            if (check.result.status === "passed" && (options.resume || (options.speed && !check.moving))) {
                const followup = check.moving && options.playback ? ["pause", "play"] : check.moving ? [] : ["play"];
                for (const command of followup) {
                    const choices = (await input.controls()).filter(c => c.type === "button" && playbackLabel(c.label) === command);
                    if (choices.length !== 1) {
                        if (options.resume)
                            results.push(outcome("playback", command === "play" ? "继续" : "暂停", "unverified", "", "", "", "未找到唯一可操作的播放控件"));
                        break;
                    }
                    const next = await checkPlayback(input, choices[0], observeMotion, command === "pause");
                    results.push(next.result);
                    if (next.result.status !== "passed")
                        break;
                }
            }
        }
        else if (options.playback || options.resume) {
            results.push(outcome("playback", "播放控件", "unverified", "", "", "", playbackChoices.length > 1
                ? "页面有多个名称与画面状态匹配的可见播放控件" : "未找到名称与画面状态匹配的可见播放控件"));
        }
    }
    const controls = await input.controls();
    const ranges = controls.filter(c => c.type === "range" && c.bounds[0] < c.bounds[1]);
    if (options.speed) {
        const candidates = ranges.filter(speedLabel);
        if (candidates.length === 1)
            results.push(await checkSpeed(input, candidates[0]));
        else
            results.push(outcome("speed", "速度滑块", "unverified", "", "", "", candidates.length ? "页面有多个速度滑块，无法确定对应的运动主体" : "未找到可见的速度滑块"));
    }
    else if (ranges.length === 1 && (options.animation || speedLabel(ranges[0]))) {
        const [range] = ranges;
        const target = Number(range.value) > (range.bounds[0] + range.bounds[1]) / 2 ? "Home" : "End";
        const value = await input.range(range, target);
        const changed = value !== undefined && value !== range.value;
        results.push(outcome("range", range.label || "滑块", changed ? "passed" : "unverified", "用键盘调整滑块", range.value, value ?? "", changed ? "滑块值可调" : "未能确认滑块值变化"));
    }
    if (options.theme || options.persistTheme) {
        const choices = (await input.controls()).filter(c => c.type === "button" && themeLabel(c.label));
        if (choices.length === 1)
            results.push(...await checkTheme(input, choices[0], options.persistTheme ? reload : undefined));
        else {
            const detail = choices.length ? "页面有多个主题控件，无法确定切换方式" : "未找到可见的主题切换控件";
            results.push(outcome("theme", "主题控件", "unverified", "", "", "", detail));
            if (options.persistTheme)
                results.push(outcome("persistTheme", "主题刷新保持", "unverified", "", "", "", detail));
        }
    }
    return { results, moving };
}
const inspectPage = () => {
    const visible = (e) => {
        const rect = e.getBoundingClientRect();
        const style = getComputedStyle(e);
        return rect.width > 0 && rect.height > 0 && rect.right > 0 && rect.bottom > 0 &&
            rect.x < innerWidth && rect.y < innerHeight && style.visibility !== "hidden" && Number(style.opacity) > 0;
    };
    const elements = Array.from(document.body.querySelectorAll("*")).filter(visible);
    const surfaces = elements.filter(e => e.matches("canvas,svg,img,video") ||
        getComputedStyle(e).backgroundImage.startsWith("url(") || e.getAnimations().length > 0);
    const rect = surfaces.map(e => e.getBoundingClientRect()).sort((a, b) => b.width * b.height - a.width * a.height)[0];
    return {
        text: !!document.body.innerText.trim(),
        controls: elements.some(e => e.matches("button,input,select,textarea")),
        surface: rect ? { x: rect.x, y: rect.y, width: rect.width, height: rect.height } : null,
    };
};

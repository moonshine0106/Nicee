// Runs on an about:blank target that is separate from the inspected page.
const waiting = new Map();
let nextRequest = 0;
function rpc(page, action, params = {}) {
    const id = ++nextRequest;
    return new Promise((resolve, reject) => {
        waiting.set(id, { resolve, reject });
        __niceCall(JSON.stringify({ id, page, action, params }));
    });
}
globalThis.niceReply = ({ id, value, error }) => {
    const pending = waiting.get(id);
    if (!pending) return;
    waiting.delete(id);
    if (error) pending.reject(new Error(error));
    else pending.resolve(value);
};
const delay = (ms) => new Promise(resolve => setTimeout(resolve, ms));

async function newPage() {
    const page = await rpc(0, "open");
    let pending = Promise.resolve();
    const call = (action, params) => pending.then(() => rpc(page, action, params));
    function send(event) {
        pending = call("input", event);
        pending.catch(() => {}); // The next page operation propagates a failed input.
    }
    return {
        evaluate(fn, ...args) {
            // Only local probe functions are code. All step data is serialized as JSON.
            const encoded = args.map(arg => typeof arg === "function" ? `(${arg})` : JSON.stringify(arg) ?? "null");
            return call("evaluate", { code: `(${fn})(${encoded.join(",")})` });
        },
        click({ x, y }) {
            for (const type of ["mouseMove", "mouseDown", "mouseUp"]) send({ type, x, y });
        },
        key(code) {
            const keyCode = code.replace(/^Arrow/, "");
            send({ type: "keyDown", keyCode });
            if (code === "Enter" || code === "Space") send({ type: "char", keyCode: code === "Enter" ? "\r" : " " });
            send({ type: "keyUp", keyCode });
        },
        insertText: (text) => call("insert", { text }),
        reload: () => call("reload"),
        capture: () => call("capture"),
        sample: (image, rect) => call("sample", { image, rect }),
        jpeg: (image, limit) => call("jpeg", { image, limit }),
        errors: () => call("errors"),
        close: () => rpc(page, "close"),
    };
}

function framesChanged(a, b) {
    let differences = 0;
    for (let i = 0; i < a.length; i++) {
        if (a[i] === b[i]) continue;
        const delta = Math.abs((a[i] & 255) - (b[i] & 255)) +
            Math.abs(((a[i] >> 8) & 255) - ((b[i] >> 8) & 255)) +
            Math.abs(((a[i] >> 16) & 255) - ((b[i] >> 16) & 255));
        if (delta > 24 && ++differences >= 6) return true;
    }
    return false;
}

async function checkLegacy(access, includeImage) {
    const page = await newPage();
    const verified = [];
    const unverified = [];
    const inspect = () => page.evaluate(inspectPage);
    try {
        await delay(650);
        const state = await inspect();
        const first = await page.capture();
        await delay(500);
        const second = await page.capture();
        const before = await page.sample(first, state.surface);
        const during = await page.sample(second, state.surface);
        const moved = framesChanged(before.samples, during.samples);
        let screenshot = second;
        const observeMotion = async () => {
            const { surface } = await inspect();
            if (!surface) return undefined;
            const a = await page.sample(await page.capture(), surface);
            await delay(370);
            const bFrame = await page.capture();
            const b = await page.sample(bFrame, surface);
            await delay(450);
            const c = await page.sample(await page.capture(), surface);
            const firstChange = framesChanged(a.samples, b.samples);
            const secondChange = framesChanged(b.samples, c.samples);
            if (firstChange && secondChange && !moved) screenshot = bFrame;
            return firstChange === secondChange ? firstChange : undefined;
        };
        const initialMotion = access.playback || (access.animation && !moved)
            ? (state.surface ? await observeMotion() : undefined) : state.surface ? moved : undefined;
        const { results: interactions, moving } = await checkWebInteractions(page, access, observeMotion, initialMotion, page.reload);
        const playing = moved || moving;
        const visible = Math.max(before.colors, during.colors) > 1 || playing;
        const errors = new Set(await page.errors());
        if (!visible || (!state.surface && !state.text && !state.controls && !playing)) errors.add("页面或绘图区域为空白");
        else if (access.visual && !state.surface && !playing) errors.add("未检测到绘图主体，仅有文字、控件或静态背景");
        else verified.push("页面有可见内容");
        if (playing) verified.push("间隔采样的两帧有变化");
        else if (access.animation) errors.add("两次采样未检测到动画变化");
        for (const interaction of interactions) {
            if (interaction.kind === "range" && interaction.status === "passed") verified.push("滑块值可调");
            if (interaction.status === "failed") errors.add(interaction.label + " · " + interaction.detail);
            if (interaction.status === "unverified") unverified.push(interaction.label + " · " + interaction.detail);
        }
        if (access.visual || access.animation) unverified.push("主体身份、外观与动作是否符合愿望");
        return { status: errors.size ? "failed" : "passed", verified, unverified, errors: [...errors],
            image: includeImage ? await page.jpeg(screenshot, 600000) : undefined, interactions };
    } finally {
        await page.close();
    }
}

async function checkStructured(steps) {
    const page = await newPage();
    const screenshot = async () => page.jpeg(await page.capture(), 300000);
    try {
        await delay(450);
        const beforeImage = await screenshot();
        const results = await runWebInteractionSteps(page, steps, page.reload);
        const image = await screenshot();
        return { beforeImage, image, steps: results, errors: await page.errors() };
    } finally {
        await page.close();
    }
}

async function runCheck(access) {
    const steps = parseWebInteractionSteps(access.steps);
    const legacy = await checkLegacy(access, !steps?.length);
    if (!steps?.length) return legacy;
    const structured = await checkStructured(steps);
    const stopped = structured.steps.find(step => step.status !== "passed");
    const errors = [...new Set([...legacy.errors, ...structured.errors])];
    const unverified = [...legacy.unverified];
    if (stopped) {
        const description = `第 ${stopped.index} 步 · ${stopped.actual}`;
        if (stopped.status === "failed") errors.push(description);
        else unverified.push(description);
    }
    const assertions = structured.steps.filter(step => step.action === "assert" && step.status === "passed").length;
    const verified = assertions ? [...legacy.verified, `${assertions} 项指定网页断言通过`] : legacy.verified;
    return { ...legacy, ...structured, verified, unverified, errors, status: errors.length ? "failed" : "passed" };
}

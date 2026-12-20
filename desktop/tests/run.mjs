import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";
import { runnerImport } from "vite";

await runnerImport("./tests/workflow.test.ts");
await runnerImport("./tests/state.test.ts");

test("the desktop bridge exposes the typed API and preserves sensitive request payloads", async () => {
  const requests = JSON.parse(readFileSync("tests/requests.json", "utf8"));
  const calls = [];
  const context = vm.createContext({
    window: { mygo: { call: (...args) => { calls.push(args); return { ok: true }; } } },
    document: { createElement: () => ({ addEventListener() {} }), addEventListener() {}, documentElement: { dataset: {} } },
  });
  for (const name of ["host", "project", "bridge"]) {
    vm.runInContext(readFileSync("../ui/" + name + ".js", "utf8"), context);
  }
  const api = context.window.niceDesktop;
  const { version } = JSON.parse(readFileSync("package.json", "utf8"));
  const lock = JSON.parse(readFileSync("package-lock.json", "utf8"));
  assert.equal(lock.version, version, "lockfile version");
  assert.equal(lock.packages[""].version, version, "locked desktop version");
  assert.equal((await api.getAppMeta()).version, version, "bridge version");
  const file = "src/shared/types.ts";
  const program = ts.createProgram([file], { target: ts.ScriptTarget.ESNext, noEmit: true });
  const checker = program.getTypeChecker();
  const decl = program.getSourceFile(file).statements.find(s => ts.isInterfaceDeclaration(s) && s.name.text === "NiceDesktopApi");
  const methods = checker.getTypeAtLocation(decl).getProperties();
  assert.deepEqual(Object.keys(api).sort(), methods.map(m => m.name).sort());
  for (const m of methods) assert.equal(typeof api[m.name], "function", m.name);
  for (const [name, request] of Object.entries(requests)) {
    const method = methods.find(m => m.name === name);
    const [param] = checker.getTypeOfSymbolAtLocation(method, decl).getCallSignatures()[0].parameters;
    const fields = checker.getTypeOfSymbolAtLocation(param, decl).getProperties();
    const required = fields.filter(f => !(f.flags & ts.SymbolFlags.Optional)).map(f => f.name);
    assert.deepEqual(Object.keys(request).sort(), required.sort(), name);
    await api[name](structuredClone(request));
    assert.equal(calls.length, 1, name);
    assert.deepEqual(JSON.parse(JSON.stringify(calls.pop())), ["Host.Call", name, [request]]);
  }
});

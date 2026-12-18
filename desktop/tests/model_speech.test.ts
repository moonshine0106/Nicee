import assert from "node:assert/strict";
import { test } from "node:test";
import { readableSpeech, modelSpeechRows, localSpeechTime } from "../src/shared/modelSpeech";
import type { ModelSpeechChunk } from "../src/shared/types";

test("keeps prose and only the speaker's display fields from protocol output", () => {
  assert.equal(readableSpeech("保留 [链接](url) 和 {name}\n第二行。"), "保留 [链接](url) 和 {name}\n第二行。");
  assert.equal(readableSpeech('开头\n```json\n{"reasoning":"xx","summary":"已检查 {a}。"}\n```\n结束'), "开头\n已检查 {a}。\n结束");
  assert.equal(readableSpeech('开始\n{"partial":"xx'), "开始");
  assert.equal(readableSpeech('{"tool":"xx"}'), "");
  assert.equal(readableSpeech('{"verdict":"APPROVED","private":"xx"}'), "APPROVED");
});

test("parallel speakers, old-format timestamps and retry model changes never mix", () => {
  const ts = (n: number) => `2026-12-10T23:59:0${n}+00:00`;
  const chunk = (n: number, id: string, t: string): ModelSpeechChunk => ({
    seq: String(n), ts: ts(n), node_id: id, attempt_no: null, native_model: null, text: t,
  });
  const run = (id: string, model: string, attempt: number, begin: number, end: number) => ({
    node_id: id, native_model: model, attempt_no: attempt, started_at: ts(begin), ended_at: ts(end),
  });
  const rows = modelSpeechRows([chunk(1, "n", "甲"), chunk(2, "parallel", "乙"),
    chunk(3, "n", "。"), chunk(5, "n", "重试"), {...chunk(6, "next", "新格式"), attempt_no: 2, native_model: "sol"}],
    [run("n","neon",1,0,4), run("n","hydrogen",2,5,6), run("parallel","sol",1,1,6)]);
  assert.deepEqual(rows.map(({model, text, ts}) => [model,text,ts]), [
    ["neon","甲。",ts(1)], ["sol","乙",ts(2)], ["hydrogen","重试",ts(5)], ["sol","新格式",ts(6)]]);
  assert.deepEqual(rows.map(row => [row.nodeId, row.attempt]), [
    ["n", 1], ["parallel", 1], ["n", 2], ["next", 2],
  ]);
  assert.deepEqual(modelSpeechRows([], []), []);
});

test("interleaved updates keep first-speaker order and only mark the running model on the latest attempt", () => {
  const run = { node_id: "write", title: "实现", kind: "execute", native_model: "A", attempt_no: 2,
    status: "running", started_at: "2026-12-10T23:59:00Z", ended_at: null };
  const chunk = { node_id: "write", native_model: "A", attempt_no: 2, ts: "2026-12-10T23:59:01Z" };
  const rows = modelSpeechRows([
    { ...chunk, seq: "1", text: "旧", attempt_no: 1 },
    { ...chunk, seq: "2", text: "替补前", native_model: "B" },
    { ...chunk, seq: "3", text: "主线" },
    { ...chunk, seq: "4", text: "并行", node_id: "other" },
    { ...chunk, seq: "5", text: "更新" },
  ], [run, { ...run, attempt_no: 1 }, { ...run, node_id: "other" }]);
  assert.deepEqual(rows.map(row => [row.text, row.running, row.lastIndex]), [
    ["旧", false, 0], ["替补前", false, 1], ["主线更新", true, 4], ["并行", true, 3],
  ]);
  const [older] = modelSpeechRows([{ ...chunk, ts: "2026-12-09T00:00:00Z", attempt_no: null,
    seq: "1", text: "旧记录" }], [run]);
  assert.equal(older.running, false);
});

test("local calendar date/time follows machine timezone across UTC midnight", () => {
  const old = process.env.TZ, ts = "2026-12-10T23:59:01Z";
  try {
    process.env.TZ = "Asia/Shanghai"; assert.match(localSpeechTime(ts), /07:59:01/);
    process.env.TZ = "America/New_York"; assert.match(localSpeechTime(ts), /18:59:01/);
    assert.equal(localSpeechTime("bad"), "时间未知");
    assert.equal(localSpeechTime(ts, new Date(ts)), "18:59:01");
    assert.equal(localSpeechTime(ts, new Date("2026-12-11T12:00:00Z")), localSpeechTime(ts));
  } finally { if (old === undefined) delete process.env.TZ; else process.env.TZ = old; }
});

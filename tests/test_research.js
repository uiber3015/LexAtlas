"use strict";
// Run: node --test tests/test_research.js. No packages or browser needed.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const research = require("../app/research.js");
const ORIGIN = "http://127.0.0.1:8092";
const key = research.STORAGE_KEY;
const script = fs.readFileSync(require.resolve("../app/research.js"), "utf8");

function evidence(overrides = {}) {
  const quote = overrides.quote === undefined ? "条文𠮷文。\nالنص القانوني" : overrides.quote;
  const start = overrides.start === undefined ? 7 : overrides.start;
  return { id: "finding:1", question_id: "q5", provision_id: "vn-c001-12", jurisdiction: "vn", title: "企业法 · 第十二条", quote, start, end: start + Array.from(quote).length, status: "draft", status_label: "待审核", source_url: "/p/vn-c001-12", in_force_label: "手头目录中的现行文件", limitation: "没有历史版本；需要专业复核。", body_sha256: "Ab".repeat(32), ...overrides };
}
function envelope(items, schema_version = 1) { return JSON.stringify({ schema_version, items }); }
function storage(raw = null) {
  let value = raw;
  return {
    failRead: false, failWrite: false, writes: 0,
    getItem(k) { assert.equal(k, key); if (this.failRead) throw new Error("disabled"); return value; },
    setItem(k, next) { assert.equal(k, key); if (this.failWrite) throw new Error("quota"); this.writes++; value = next; },
    replace(next) { value = next; },
    raw() { return value; }
  };
}

// Requests are queued until grantNext(), or auto-granted for DOM regressions.
class FakeLockManager {
  constructor(auto = false) { this.auto = auto; this.queue = []; this.requests = []; this.active = new Set(); this.inside = false; this.reject = false; }
  request(name, options, callback) {
    this.requests.push({ name, options });
    if (this.reject) return Promise.reject(new Error("lock denied"));
    const result = new Promise((resolve, reject) => this.queue.push({ name, options, callback, resolve, reject }));
    if (this.auto) queueMicrotask(() => { void this.grantNext(); });
    return result;
  }
  async grantNext() {
    const index = this.queue.findIndex(entry => !this.active.has(entry.name));
    if (index < 0) return;
    const entry = this.queue.splice(index, 1)[0];
    this.active.add(entry.name);
    try {
      this.inside = true;
      const result = entry.callback({ name: entry.name, mode: "exclusive" });
      this.inside = false;
      entry.resolve(await result);
    } catch (error) { entry.reject(error); }
    finally {
      this.inside = false;
      this.active.delete(entry.name);
      if (this.auto && this.queue.length) queueMicrotask(() => { void this.grantNext(); });
    }
  }
  rejectNext() { this.queue.shift().reject(new Error("lock denied")); }
}
async function settle() { await new Promise(resolve => setImmediate(resolve)); }

function context(overrides = {}) {
  return {
    snapshot_kind: "search_results", original_question: "中美股东权益有哪些差异？不比较韩国。", company_type: "股份有限公司（条件待核）", research_date: "2026-06-15",
    explicit_scope: { a: "cn", b: "us", jurisdiction: "" },
    scope: { requested: ["cn", "us"], resolved: ["cn"], unsupported: ["us"], excluded: ["kr"], conflicts: [{ parameter: "sides", text: ["cn", "us"], explicit: ["cn"] }] },
    outcome: "partial", message: "部分维度有材料，条件与例外仍待复核。", gaps: [{ question_id: "q14", jurisdiction: "cn", sentence: "查阅权材料尚缺。" }],
    material_coverage: { hit_count: 73, case_count: 2 }, scope_coverage: [{ jurisdiction: "us", status: "raw_only", raw_provision_count: 1, sentence: "仅有原文，未支持问题流程。" }],
    overviews: [{ text: "中美股东权益有哪些差异？", title: "股东权益研究维度", dimensions: [{ question_id: "q14", title: "查阅权", question: "可查阅哪些账簿？", coverage: [{ jurisdiction: "cn", hit_count: 0, status: "no_materials", sentence: "未找到本维度材料。" }] }] }],
    ...overrides
  };
}
function incomplete(overrides = {}) {
  return context({ snapshot_kind: "incomplete", scope: null, outcome: null, message: null, gaps: null, material_coverage: null, scope_coverage: null, overviews: null, ...overrides });
}

// Schema, Unicode, sizes and URL trust boundary.
test("Unicode code-point offsets, text and hash survive unchanged", () => {
  const item = evidence();
  assert.deepEqual(research.validateEvidence(item, ORIGIN), item);
  assert.equal(Object.isFrozen(research.validateEvidence(item, ORIGIN)), true);
  assert.deepEqual(research.parseEvidence(JSON.stringify(item), ORIGIN), item);
  assert.throws(() => research.validateEvidence(evidence({ end: item.start + item.quote.length }), ORIGIN), /Unicode/);
});
test("provision identity is bound to provision ID and both offsets", () => {
  const item = evidence({ question_id: null, status: "source", status_label: "原文" });
  item.id = `provision:${item.provision_id}:${item.start}:${item.end}`;
  assert.deepEqual(research.validateEvidence(item, ORIGIN), item);
  assert.throws(() => research.validateEvidence({ ...item, id: item.id + "0" }, ORIGIN), /ID/);
  assert.throws(() => research.validateEvidence(evidence({ question_id: null }), ORIGIN), /question_id/);
});
test("unknown metadata is explicit, not upgraded to accepted", () => {
  const item = evidence({ status: null, status_label: null, body_sha256: null, in_force_label: "", limitation: "" });
  const out = JSON.parse(research.exportResearch([item], "json", ORIGIN));
  assert.equal(out.items[0].status, null);
  assert.equal(out.version_status, "unknown");
  assert.equal(out.record_status_revalidated, false);
  assert.match(research.exportResearch([item], "markdown", ORIGIN), /状态未知/);
});
test("all known page status codes stay unchanged through export", () => {
  for (const status of ["draft", "accepted", "rejected", "unknown", "original", "source", null]) {
    const out = JSON.parse(research.exportResearch([evidence({ status })], "json", ORIGIN));
    assert.equal(out.items[0].status, status);
    assert.equal(out.export_kind, "research_draft");
  }
});
const invalidFields = [
  ["missing field", item => { delete item.quote; }],
  ["extra field", item => { item.html = "<b>"; }],
  ["bad finding ID", item => { item.id = "finding:../1"; }],
  ["unknown evidence type", item => { item.id = "case:1"; }],
  ["bad provision ID", item => { item.provision_id = "../admin"; }],
  ["wrong question type", item => { item.question_id = 5; }],
  ["empty title", item => { item.title = "   "; }],
  ["empty quote", item => { item.quote = ""; }],
  ["control character", item => { item.title = "bad\u0000title"; }],
  ["lone surrogate", item => { item.quote = "\ud800"; item.end = item.start + 1; }],
  ["fractional offset", item => { item.start = .5; }],
  ["negative offset", item => { item.start = -1; }],
  ["unsafe offset", item => { item.end = Number.MAX_SAFE_INTEGER + 1; }],
  ["reversed range", item => { item.end = item.start; }],
  ["string offset", item => { item.start = "7"; }],
  ["unknown status", item => { item.status = "published"; }],
  ["array status", item => { item.status = ["draft"]; }],
  ["object label", item => { item.status_label = {}; }],
  ["invalid hash", item => { item.body_sha256 = "not-a-hash"; }],
  ["oversized title", item => { item.title = "文".repeat(2001); }],
  ["oversized quote", item => { item.quote = "文".repeat(research.LIMITS.quote + 1); item.end = item.start + item.quote.length; }]
];
for (const [name, change] of invalidFields) test("reject " + name, () => { const item = evidence(); change(item); assert.throws(() => research.validateEvidence(item, ORIGIN)); });
const invalidURLs = [
  "javascript:alert(1)", "data:text/html,bad", "file:///p/vn-c001-12", "//evil.test/p/vn-c001-12", "https://evil.test/p/vn-c001-12", "/search", "/p/other", "/p/vn-c001-12/", "/p/../p/vn-c001-12", "/p/%2e/vn-c001-12", "/p/other/%2e%2e/vn-c001-12", "/x/../p/vn-c001-12", "/p/%76n-c001-12", "/p/vn-c001-12?next=https://evil.test", "/p/vn-c001-12?start=7", "/p/vn-c001-12?start=7&end=999", "/p/vn-c001-12?start=7&start=7&end=1", "/p/vn-c001-12#evil", "/p/vn-c001-12\n", "/p/vn-c001-12\\evil", "http://user:pass@127.0.0.1:8092/p/vn-c001-12", "http://127.0.0.1:9999/p/vn-c001-12", "/p/vn-c001-12?x=%0a"
];
for (const url of invalidURLs) test("reject untrusted source " + JSON.stringify(url), () => assert.throws(() => research.validateEvidence(evidence({ source_url: url }), ORIGIN)));
test("only same-origin /p URLs, matched coordinates and quote anchor are allowed", () => {
  const item = evidence();
  for (const url of [item.source_url, ORIGIN + item.source_url, item.source_url + `?start=${item.start}&end=${item.end}#quote`]) {
    assert.equal(research.validateEvidence({ ...item, source_url: url }, ORIGIN).source_url, url);
  }
  assert.equal(research.sourceLink(item, ORIGIN), `${item.source_url}?start=${item.start}&end=${item.end}`);
  assert.throws(() => research.validateEvidence(item, "file:///tmp"));
});
test("JSON boundary rejects invalid, enormous and duplicate payloads", () => {
  assert.throws(() => research.parseEvidence("{", ORIGIN));
  assert.throws(() => research.parseEvidence(" ".repeat(research.LIMITS.entry + 1), ORIGIN));
  assert.throws(() => research.exportResearch([evidence(), evidence()], "json", ORIGIN), /重复/);
  assert.throws(() => research.exportResearch([evidence()], "html", ORIGIN));
});

// Damaged/unknown schema is read-only until explicit recovery or reset.
test("missing storage is empty; corrupt JSON and unknown versions never self-overwrite", () => {
  assert.equal(research.parseStorage(null, ORIGIN).problem, null);
  for (const raw of ["{", "null", "[]", "{}", envelope([], 99), JSON.stringify({ schema_version: 1, items: {}, html: true }), " ".repeat(research.LIMITS.storage + 1)]) {
    const backend = storage(raw);
    const store = research.createStore(() => backend, ORIGIN);
    assert.ok(store.snapshot().problem);
    assert.equal(store.add(evidence()).ok, false);
    assert.equal(backend.raw(), raw);
    assert.equal(backend.writes, 0);
    assert.equal(store.clear().saved, true);
    assert.deepEqual(JSON.parse(backend.raw()), { schema_version: 1, items: [] });
  }
});
test("valid rows can be recovered explicitly; duplicate IDs keep the first snapshot", () => {
  const first = evidence();
  const raw = envelope([first, { ...first, status: "accepted" }, evidence({ id: "finding:2", end: 1 })]);
  const backend = storage(raw);
  const store = research.createStore(() => backend, ORIGIN);
  assert.equal(store.snapshot().items.length, 0);
  assert.equal(store.snapshot().recoverable.length, 1);
  assert.equal(store.recover().saved, true);
  assert.equal(store.snapshot().items[0].status, "draft");
  assert.equal(store.snapshot().problem, null);
});
test("count limit is enforced without truncation or overwrite", () => {
  const rows = Array.from({ length: research.LIMITS.items }, (_, index) => evidence({ id: "finding:" + (index + 1) }));
  const backend = storage(envelope(rows));
  const store = research.createStore(() => backend, ORIGIN);
  assert.equal(store.add(evidence({ id: "finding:999" })).ok, false);
  assert.equal(store.snapshot().items.length, research.LIMITS.items);
  assert.ok(research.parseStorage(envelope(rows.concat(evidence({ id: "finding:999" }))), ORIGIN).problem);
});
test("entry budget includes JSON escaping, not only the raw quote length", () => {
  assert.throws(() => research.validateEvidence(evidence({ quote: "\n".repeat(150000) + "甲" }), ORIGIN), /单条证据/);
});
test("total string budget is enforced without dropping existing long quotes", () => {
  const backend = storage();
  const store = research.createStore(() => backend, ORIGIN);
  const quote = "字".repeat(research.LIMITS.quote);
  for (let id = 1; id <= 4; id++) assert.equal(store.add(evidence({ id: "finding:" + id, quote })).ok, true);
  const last = backend.raw();
  assert.equal(store.add(evidence({ id: "finding:5", quote })).ok, false);
  assert.equal(backend.raw(), last);
  assert.equal(store.snapshot().items[0].quote.length, research.LIMITS.quote);
});
test("sequential pages merge additions, deduplicate and synchronize removals", () => {
  const backend = storage();
  const a = research.createStore(() => backend, ORIGIN);
  const b = research.createStore(() => backend, ORIGIN);
  a.add(evidence()); b.add(evidence({ id: "finding:2" }));
  assert.deepEqual(a.refresh().items.map(item => item.id), ["finding:1", "finding:2"]);
  assert.equal(b.add(evidence({ status: "accepted" })).duplicate, true);
  assert.equal(b.snapshot().items[0].status, "draft");
  a.remove("finding:1");
  assert.deepEqual(b.refresh().items.map(item => item.id), ["finding:2"]);
  b.clear(); assert.equal(a.refresh().items.length, 0);
});
test("write failure keeps exportable in-memory items and replays them over other-page updates", () => {
  const backend = storage();
  const store = research.createStore(() => backend, ORIGIN);
  backend.failWrite = true;
  assert.equal(store.add(evidence()).saved, false);
  assert.equal(store.snapshot().unsaved, true);
  assert.match(store.snapshot().warning, /写入失败/);
  assert.equal(JSON.parse(research.exportResearch(store.snapshot().items, "json", ORIGIN)).items.length, 1);
  backend.replace(envelope([evidence({ id: "finding:2" })]));
  backend.failWrite = false;
  assert.equal(store.retry().saved, true);
  assert.deepEqual(store.snapshot().items.map(item => item.id), ["finding:2", "finding:1"]);
});
test("read failure does not overwrite unread storage and preserves pending removals", () => {
  const backend = storage(envelope([evidence()]));
  const store = research.createStore(() => backend, ORIGIN);
  backend.failRead = true;
  assert.equal(store.remove("finding:1").saved, false);
  assert.equal(backend.writes, 0);
  assert.equal(store.snapshot().items.length, 0);
  backend.failRead = false;
  assert.equal(store.retry().saved, true);
  assert.equal(JSON.parse(backend.raw()).items.length, 0);
});
test("blocked storage getter does not crash; explicitly cleared corruption can retry", () => {
  const store = research.createStore(() => { throw new Error("blocked getter"); }, ORIGIN);
  assert.match(store.snapshot().warning, /无法读取/);
  assert.equal(store.add(evidence()).saved, false);
  assert.equal(store.snapshot().items.length, 1);
  const backend = storage("{");
  const recovering = research.createStore(() => backend, ORIGIN);
  backend.failWrite = true;
  assert.equal(recovering.clear().saved, false);
  assert.equal(recovering.snapshot().unsaved, true);
  backend.failWrite = false;
  assert.equal(recovering.retry().saved, true);
  assert.equal(recovering.snapshot().problem, null);
  assert.equal(JSON.parse(backend.raw()).items.length, 0);
});
test("tab changes that exceed the combined limit preserve the local list until explicit recovery", () => {
  const backend = storage();
  const store = research.createStore(() => backend, ORIGIN);
  backend.failWrite = true;
  store.add(evidence({ id: "finding:999" }));
  const rows = Array.from({ length: research.LIMITS.items }, (_, index) => evidence({ id: "finding:" + (index + 1) }));
  backend.replace(envelope(rows)); backend.failWrite = false;
  assert.equal(store.refresh().problem.kind, "conflict");
  assert.equal(store.snapshot().items.length, 1);
  assert.equal(store.recover().saved, true);
  assert.equal(store.snapshot().items.length, research.LIMITS.items);
});
test("new corruption after a valid load preserves the last valid export but blocks mutation", () => {
  const backend = storage(envelope([evidence()]));
  const store = research.createStore(() => backend, ORIGIN);
  backend.replace("{");
  assert.ok(store.refresh().problem);
  assert.equal(store.snapshot().items.length, 1);
  assert.equal(store.remove("finding:1").ok, false);
  assert.equal(backend.raw(), "{");
});

test("Markdown is a draft, quote uses collision-safe fences, metadata cannot inject HTML/Markdown", () => {
  const quote = "原文𠮷\n```\n<img src=x onerror=alert(1)>\n````\n# embedded heading";
  const item = evidence({ title: "<img src=x> [evil](https://evil.test)", quote, status_label: "已审定（伪标签）" });
  const md = research.exportResearch([item], "markdown", ORIGIN, new Date("2026-12-07T00:00:00Z"));
  assert.match(md, /研究草稿/); assert.match(md, /非法律意见/); assert.match(md, /资料版本未知/);
  assert.ok(md.includes("`````text\n" + quote + "\n`````"));
  assert.ok(md.includes("&lt;img src=x&gt;"));
  assert.ok(!md.includes("[evil](https://evil.test)"));
  assert.match(md, /原记录审核状态：draft/);
  assert.ok(md.includes("[查看原文及定位](" + ORIGIN + item.source_url + "?start=" + item.start + "&end=" + item.end + ")"));
  const json = JSON.parse(research.exportResearch([item], "json", ORIGIN));
  assert.deepEqual(json.items[0], item);
  assert.equal(json.offset_unit, "unicode_code_point");
  assert.equal(json.offset_interval, "[start,end)");
  assert.equal(json.source_origin, ORIGIN);
});

test("golden research export binds original tasks to evidence without legal revalidation", () => {
  const ctx = context({ original_question: "背景𠮷。".repeat(1000) + "\r\n中美股东权益有哪些差异？不比较韩国。" });
  const first = evidence({ research_contexts: [ctx] });
  const second = evidence({ id: "finding:2", research_contexts: [ctx] });
  const old = evidence({ id: "finding:3" });
  const date = new Date("2026-12-07T00:00:00Z");
  const out = JSON.parse(research.exportResearch([first, second, old], "json", ORIGIN, date));
  assert.deepEqual(out, {
    schema_version: 1, export_kind: "research_draft", generated_at: date.toISOString(), source_origin: ORIGIN, version_status: "unknown", record_status_revalidated: false, research_context_revalidated: false,
    offset_unit: "unicode_code_point", offset_interval: "[start,end)", disclaimer: research.DISCLAIMER, research_context_disclaimer: research.CONTEXT_DISCLAIMER,
    tasks: [{ task_id: "task:1", research_context: ctx, evidence_ids: [first.id, second.id] }], context_unknown_evidence_ids: [old.id], items: [first, second, old]
  });
  const md = research.exportResearch([first, second, old], "markdown", ORIGIN, date);
  for (const word of ["unreviewed local snapshot", "context unknown", "查阅权材料尚缺", "未找到本维度材料", "股份有限公司", "研究维度", "范围冲突", "未支持范围", "排除范围", "73", "2026\\-06\\-15", "背景𠮷。".repeat(1000)]) assert.ok(md.includes(word), word);
  assert.equal(out.tasks[0].research_context.original_question, ctx.original_question);
});

test("old valid schema1 remains intact and reports context unknown without fabricated tasks", () => {
  const raw = " \r\n" + envelope([evidence()]) + "\r\n";
  const backend = storage(raw), store = research.createStore(() => backend, ORIGIN);
  assert.equal(store.snapshot().problem, null);
  store.refresh();
  const out = JSON.parse(research.exportResearch(store.snapshot().items, "json", ORIGIN));
  assert.deepEqual(out.tasks, []);
  assert.deepEqual(out.context_unknown_evidence_ids, [evidence().id]);
  assert.deepEqual(out.items, [evidence()]);
  assert.equal(backend.writes, 0); assert.equal(backend.raw(), raw);
  assert.match(research.exportResearch(store.snapshot().items, "markdown", ORIGIN), /context unknown/);
  assert.deepEqual(research.validateEvidence(evidence({ research_contexts: [] }), ORIGIN).research_contexts, []);
});

test("same evidence across tasks merges contexts and never replaces first quote or status", () => {
  const backend = storage(), a = research.createStore(() => backend, ORIGIN), b = research.createStore(() => backend, ORIGIN);
  const one = context(), two = context({ original_question: "第二次任务：公司治理的例外条件？", company_type: "一人公司" });
  a.add(evidence({ research_contexts: [one] }));
  const changed = evidence({ status: "accepted", quote: "另一引文𠮷", research_contexts: [two] });
  assert.equal(b.add(changed).contextAdded, true);
  const item = a.refresh().items[0];
  assert.equal(item.quote, evidence().quote); assert.equal(item.status, "draft"); assert.equal(item.end, evidence().end);
  assert.deepEqual(item.research_contexts, [one, two]);
  const reordered = Object.fromEntries(Object.entries(one).reverse());
  assert.equal(a.add(evidence({ research_contexts: [reordered, one] })).duplicate, true);
  assert.equal(a.snapshot().items[0].research_contexts.length, 2);
  const parsed = research.parseStorage(envelope([evidence({ research_contexts: [one] }), changed]), ORIGIN);
  assert.equal(parsed.problem, null); assert.deepEqual(parsed.items[0].research_contexts, [one, two]);
  assert.equal(parsed.items[0].status, "draft");
});

const invalidContexts = [
  null, {}, "task", [null], [context({ html: "extra" })], [context({ company_type: {} })], [context({ original_question: "bad\ud800" })], [context({ message: "bad\u0000" })],
  [context({ explicit_scope: { jurisdiction: ["cn"] } })], [context({ explicit_scope: { inferred: "cn" } })], [context({ scope: { requested: "cn" } })],
  [context({ gaps: "unknown" })], [context({ material_coverage: { hit_count: -1 } })], [context({ material_coverage: { hit_count: "73" } })],
  [context({ overviews: [{ dimensions: [{ coverage: "all" }] }] })], [incomplete({ scope: {} })], [context({ snapshot_kind: "verified" })],
  [context({ original_question: "文".repeat(research.LIMITS.context + 1) })], Array.from({ length: research.LIMITS.contexts + 1 }, () => context()),
  [context({ gaps: Array.from({ length: research.LIMITS.contextArray + 1 }, () => ({})) })],
  Array.from({ length: 4 }, (_, i) => context({ original_question: String(i) + "文".repeat(50000) }))
];
for (const [index, contexts] of invalidContexts.entries()) test("invalid/oversized research contexts fail closed " + index, () => {
  const item = evidence({ research_contexts: contexts });
  assert.throws(() => research.validateEvidence(item, ORIGIN));
  const raw = envelope([evidence(), { ...item, id: "finding:2" }]), backend = storage(raw);
  const store = research.createStore(() => backend, ORIGIN);
  assert.ok(store.snapshot().problem); assert.equal(store.add(evidence()).ok, false);
  assert.equal(backend.raw(), raw); assert.equal(backend.writes, 0);
  assert.equal(store.snapshot().recoverable.length, 1);
});

test("context merge caps reject entire addition and cross-tab overflow stays recoverable", () => {
  const contexts = Array.from({ length: research.LIMITS.contexts }, (_, i) => incomplete({ original_question: "任务 " + i }));
  const backend = storage(envelope([evidence({ research_contexts: contexts })]));
  const store = research.createStore(() => backend, ORIGIN), raw = backend.raw();
  assert.equal(store.add(evidence({ research_contexts: [incomplete({ original_question: "新增任务" })] })).ok, false);
  assert.equal(backend.raw(), raw); assert.deepEqual(store.snapshot().items[0].research_contexts, contexts);
  const localBackend = storage(), local = research.createStore(() => localBackend, ORIGIN);
  localBackend.failWrite = true;
  local.add(evidence({ research_contexts: [incomplete({ original_question: "新增任务" })] }));
  localBackend.replace(raw); localBackend.failWrite = false;
  assert.equal(local.refresh().problem.kind, "conflict");
  assert.equal(local.snapshot().items[0].research_contexts[0].original_question, "新增任务");
  assert.equal(JSON.parse(research.exportResearch(local.snapshot().items, "json", ORIGIN)).tasks.length, 1);
  assert.equal(localBackend.raw(), raw); assert.equal(localBackend.writes, 0);
});

test("pending context merges retain first local quote/status when another tab writes accepted evidence", () => {
  const one = incomplete({ original_question: "第一次任务" }), two = incomplete({ original_question: "第二次任务" }), three = incomplete({ original_question: "另一页任务" });
  const backend = storage(envelope([evidence({ research_contexts: [one] })])), store = research.createStore(() => backend, ORIGIN);
  backend.failWrite = true;
  assert.equal(store.add(evidence({ status: "accepted", quote: "后来的页面引文", research_contexts: [two] })).saved, false);
  backend.replace(envelope([evidence({ status: "accepted", quote: "另一页的引文", research_contexts: [three] })]));
  backend.failWrite = false;
  assert.equal(store.retry().saved, true);
  const item = store.snapshot().items[0];
  assert.equal(item.status, "draft"); assert.equal(item.quote, evidence().quote); assert.equal(item.end, evidence().end);
  assert.deepEqual(item.research_contexts, [three, one, two]);
  assert.equal(JSON.parse(research.exportResearch([item], "json", ORIGIN)).items[0].status, "draft");
});

test("incomplete contexts keep explicit blanks and unknown coverage rather than default scope", () => {
  const ctx = incomplete({ original_question: null, explicit_scope: { a: "", b: "" } });
  const item = evidence({ research_contexts: [ctx] });
  const out = JSON.parse(research.exportResearch([item], "json", ORIGIN));
  assert.deepEqual(out.tasks[0].research_context.explicit_scope, { a: "", b: "" });
  assert.equal(out.tasks[0].research_context.material_coverage, null);
  const md = research.exportResearch([item], "markdown", ORIGIN);
  assert.match(md, /context unknown/); assert.match(md, /不完整/); assert.match(md, /未记录；不推断覆盖/);
});

test("context HTML and Markdown injection is escaped while JSON and fenced quotes retain originals", () => {
  const attack = '\"><img src=x onerror="bad">[evil](https://evil.test)\n# injected';
  const ctx = context({ original_question: attack, company_type: attack, gaps: [{ sentence: attack }], scope: { unsupported: [attack], conflicts: [{ text: attack }] } });
  const quote = "````\n" + attack;
  const item = evidence({ quote, research_contexts: [ctx] });
  const md = research.exportResearch([item], "markdown", ORIGIN);
  assert.ok(md.includes("`````text\n" + quote + "\n`````"));
  const metadata = md.split("### 原文引文")[0];
  assert.ok(!metadata.includes("<img")); assert.ok(!metadata.includes("[evil](https://evil.test)")); assert.ok(!metadata.includes("\n# injected"));
  assert.equal(JSON.parse(research.exportResearch([item], "json", ORIGIN)).tasks[0].research_context.original_question, attack);
});

test("coordinated concurrent additions do all read-modify-write inside one exclusive queue", async () => {
  const backend = storage(), locks = new FakeLockManager();
  let enforce = false, reads = 0;
  const guarded = {
    getItem(k) { if (enforce) assert.equal(locks.inside, true); reads++; return backend.getItem(k); },
    setItem(k, raw) { assert.equal(locks.inside, true); backend.setItem(k, raw); }
  };
  const a = research.createCoordinatedStore(() => guarded, ORIGIN, locks);
  const b = research.createCoordinatedStore(() => guarded, ORIGIN, locks);
  enforce = true;
  const before = reads;
  const one = a.add(evidence()), two = b.add(evidence({ id: "finding:2" }));
  assert.equal(reads, before); assert.equal(backend.writes, 0);
  assert.equal(a.snapshot().items.length, 0); assert.equal(b.snapshot().items.length, 0);
  await locks.grantNext(); assert.equal((await one).saved, true);
  await locks.grantNext(); assert.equal((await two).saved, true);
  assert.deepEqual(JSON.parse(backend.raw()).items.map(item => item.id), ["finding:1", "finding:2"]);
  assert.equal(new Set(locks.requests.map(request => request.name)).size, 1);
  for (const request of locks.requests) {
    assert.ok(request.name.includes(key)); assert.deepEqual(request.options, { mode: "exclusive" });
  }
  enforce = false;
  assert.equal(a.refresh().items.length, 2); assert.equal(b.refresh().items.length, 2);
});

test("coordinated concurrent tasks merge contexts while preserving first evidence metadata", async () => {
  const backend = storage(), locks = new FakeLockManager();
  const a = research.createCoordinatedStore(() => backend, ORIGIN, locks), b = research.createCoordinatedStore(() => backend, ORIGIN, locks);
  const first = evidence({ research_contexts: [context()] });
  const second = evidence({ quote: "第二页引文", status: "accepted", research_contexts: [incomplete({ original_question: "第二页任务" })] });
  const one = a.add(first), two = b.add(second);
  await locks.grantNext(); await one;
  await locks.grantNext(); assert.equal((await two).contextAdded, true);
  const item = a.refresh().items[0];
  for (const field of Object.keys(first).filter(field => field !== "research_contexts")) assert.deepEqual(item[field], first[field]);
  assert.deepEqual(item.research_contexts, [context(), incomplete({ original_question: "第二页任务" })]);
  assert.equal(JSON.parse(research.exportResearch([item], "json", ORIGIN)).tasks.length, 2);
});

test("coordinated different add/remove/clear operations obey request order", async () => {
  const backend = storage(), locks = new FakeLockManager();
  const a = research.createCoordinatedStore(() => backend, ORIGIN, locks), b = research.createCoordinatedStore(() => backend, ORIGIN, locks);
  const pending = [a.add(evidence()), b.add(evidence({ id: "finding:2" })), a.remove("finding:1"), b.clear(), a.add(evidence({ id: "finding:3" })), b.remove("finding:2")];
  const expected = [["finding:1"], ["finding:1", "finding:2"], ["finding:2"], [], ["finding:3"], ["finding:3"]];
  for (let i = 0; i < pending.length; i++) {
    await locks.grantNext(); assert.equal((await pending[i]).saved, true);
    assert.deepEqual(JSON.parse(backend.raw()).items.map(item => item.id), expected[i]);
  }
  assert.equal(new Set(locks.requests.map(request => request.name)).size, 1);
});

test("rejected or throwing lock requests never fall back to mutation", async () => {
  for (const synchronous of [false, true]) {
    const raw = envelope([evidence()]), backend = storage(raw), locks = new FakeLockManager();
    if (synchronous) locks.request = () => { throw new Error("denied"); };
    const store = research.createCoordinatedStore(() => backend, ORIGIN, locks);
    for (const [method, args] of [["add", [evidence({ id: "finding:2" })]], ["remove", ["finding:1"]], ["clear", []], ["recover", []], ["retry", []]]) {
      const operation = store[method](...args);
      if (!synchronous) locks.rejectNext();
      const result = await operation;
      assert.equal(result.ok, false); assert.match(result.message, /锁申请失败/);
      assert.equal(backend.raw(), raw); assert.equal(backend.writes, 0);
      assert.deepEqual(store.snapshot().items, [evidence()]); assert.equal(store.snapshot().unsaved, false);
    }
    assert.equal(JSON.parse(research.exportResearch(store.snapshot().items, "json", ORIGIN)).items.length, 1);
  }
});

test("missing locks use real reads but retain temporary operations without any shared writes", async () => {
  for (const locks of [undefined, null, {}]) {
    const original = envelope([evidence()]), backend = storage(original);
    const store = research.createCoordinatedStore(() => backend, ORIGIN, locks);
    assert.equal((await store.add(evidence({ id: "finding:2" }))).saved, false);
    assert.equal(store.snapshot().unsaved, true); assert.match(store.snapshot().warning, /不能协调多页面保存，本页临时保留，请导出/);
    backend.replace(envelope([evidence(), evidence({ id: "finding:3" })]));
    assert.deepEqual(store.refresh().items.map(item => item.id), ["finding:1", "finding:3", "finding:2"]);
    assert.equal(JSON.parse(research.exportResearch(store.snapshot().items, "json", ORIGIN)).items.length, 3);
    const raw = backend.raw();
    assert.equal((await store.remove("finding:1")).saved, false);
    assert.equal((await store.retry()).saved, false);
    assert.equal((await store.clear()).saved, false);
    assert.equal(backend.writes, 0); assert.equal(backend.raw(), raw);
    const damaged = storage(envelope([evidence(), { broken: true }]));
    const recover = research.createCoordinatedStore(() => damaged, ORIGIN, locks);
    assert.equal((await recover.recover()).saved, false);
    assert.equal(recover.snapshot().items.length, 1); assert.equal(recover.snapshot().unsaved, true);
    assert.equal(damaged.writes, 0);
  }
});

test("coordinated quota failure remains exportable and retry rebases another page under lock", async () => {
  const backend = storage(), locks = new FakeLockManager();
  const a = research.createCoordinatedStore(() => backend, ORIGIN, locks), b = research.createCoordinatedStore(() => backend, ORIGIN, locks);
  const one = incomplete({ original_question: "本页最初任务" }), two = incomplete({ original_question: "另一页任务" });
  backend.failWrite = true;
  const local = a.add(evidence({ research_contexts: [one] }));
  await locks.grantNext(); assert.equal((await local).saved, false);
  assert.equal(a.snapshot().unsaved, true); assert.equal(backend.raw(), null);
  assert.equal(JSON.parse(research.exportResearch(a.snapshot().items, "json", ORIGIN)).tasks.length, 1);
  backend.failWrite = false;
  const remote = b.add(evidence({ quote: "另一页引文", status: "accepted", research_contexts: [two] }));
  const extra = b.add(evidence({ id: "finding:2" })), retry = a.retry();
  await locks.grantNext(); await remote;
  await locks.grantNext(); await extra;
  await locks.grantNext(); assert.equal((await retry).saved, true);
  const item = a.snapshot().items[0];
  assert.equal(item.quote, evidence().quote); assert.equal(item.status, "draft");
  assert.deepEqual(item.research_contexts, [two, one]);
  assert.deepEqual(a.snapshot().items.map(item => item.id), ["finding:1", "finding:2"]);
  assert.equal(a.snapshot().unsaved, false); assert.equal(a.snapshot().warning, "");
  assert.equal(new Set(locks.requests.map(request => request.name)).size, 1);
});

test("failed replacement retry cannot overwrite another page update and requires explicit recovery", async () => {
  for (const method of ["clear", "recover"]) {
    const backend = storage(envelope(method === "recover" ? [evidence(), { broken: true }] : [evidence()]));
    const locks = new FakeLockManager();
    const a = research.createCoordinatedStore(() => backend, ORIGIN, locks), b = research.createCoordinatedStore(() => backend, ORIGIN, locks);
    backend.failWrite = true;
    const local = a[method]();
    await locks.grantNext(); assert.equal((await local).saved, false);
    const localItems = a.snapshot().items;
    backend.failWrite = false;
    if (method === "recover") {
      const clear = b.clear(); await locks.grantNext(); assert.equal((await clear).saved, true);
    }
    const remote = b.add(evidence({ id: "finding:2" }));
    await locks.grantNext(); assert.equal((await remote).saved, true);
    const raw = backend.raw(), writes = backend.writes;
    for (let attempt = 0; attempt < 2; attempt++) {
      const retry = a.retry(); await locks.grantNext(); assert.equal((await retry).ok, false);
      assert.equal(backend.raw(), raw); assert.equal(backend.writes, writes);
      assert.deepEqual(a.snapshot().items, localItems); assert.equal(a.snapshot().unsaved, true);
      assert.equal(a.snapshot().problem.kind, "conflict");
      assert.deepEqual(JSON.parse(research.exportResearch(a.snapshot().items, "json", ORIGIN)).items, localItems);
    }
    const recover = a.recover(); await locks.grantNext(); assert.equal((await recover).saved, true);
    assert.deepEqual(a.snapshot().items, JSON.parse(raw).items); assert.equal(a.snapshot().unsaved, false);
  }
});

test("coordinated corrupt storage is never auto-overwritten and recovery is explicit", async () => {
  for (const raw of ["{", envelope([], 99), envelope([evidence(), { broken: true }])]) {
    const backend = storage(raw), locks = new FakeLockManager();
    const store = research.createCoordinatedStore(() => backend, ORIGIN, locks);
    for (const operation of [store.add(evidence()), store.retry()]) {
      await locks.grantNext(); assert.equal((await operation).ok, false);
      assert.equal(backend.raw(), raw); assert.equal(backend.writes, 0);
    }
    assert.deepEqual(store.rawBackup(), { raw, readable: true });
    const operation = store.snapshot().recoverable.length ? store.recover() : store.clear();
    assert.equal(backend.writes, 0);
    await locks.grantNext(); assert.equal((await operation).saved, true);
    assert.equal(store.snapshot().problem, null);
  }
});

test("queued recovery re-reads in its callback and cannot overwrite a newly valid list", async () => {
  const backend = storage(envelope([evidence(), { broken: true }])), locks = new FakeLockManager();
  const a = research.createCoordinatedStore(() => backend, ORIGIN, locks), b = research.createCoordinatedStore(() => backend, ORIGIN, locks);
  const clear = b.clear(), add = b.add(evidence({ id: "finding:2" })), recover = a.recover();
  await locks.grantNext(); await clear;
  await locks.grantNext(); await add;
  const raw = backend.raw();
  await locks.grantNext(); assert.equal((await recover).ok, false);
  assert.equal(backend.raw(), raw); assert.equal(backend.writes, 2);
  assert.deepEqual(a.snapshot().items.map(item => item.id), ["finding:2"]);
});

// Small DOM test double: exercises integration/events/focus/textContent without
// dependencies. It does NOT claim actual browser layout/zoom/AT verification.
class Element {
  constructor(tag, document) { this.tagName = tag.toUpperCase(); this.nodeType = 1; this.document = document; this.children = []; this.parentNode = null; this.attributes = {}; this.listeners = {}; this.className = ""; this._text = ""; this.hidden = false; this.disabled = false; }
  get classList() { return { add: name => { this.className += (this.className ? " " : "") + name; } }; }
  get isConnected() { return this === this.document.body || Boolean(this.parentNode && this.parentNode.isConnected); }
  set textContent(value) { this.replaceChildren(); this._text = String(value); }
  get textContent() { return this._text + this.children.map(node => node.textContent).join(""); }
  setAttribute(key, value) { this.attributes[key] = String(value); if (key === "class") this.className = String(value); if (key === "id") this.id = String(value); }
  getAttribute(key) { if (key === "class") return this.className || null; if (key === "id") return this.id || null; return this.attributes[key] === undefined ? null : this.attributes[key]; }
  append(...nodes) { for (const node of nodes) { node.remove(); node.parentNode = this; this.children.push(node); } }
  replaceChildren(...nodes) { for (const node of this.children) { if (node.contains(this.document.activeElement)) this.document.activeElement = this.document.body; node.parentNode = null; } this.children = []; this._text = ""; this.append(...nodes); }
  remove() { if (!this.parentNode) return; const siblings = this.parentNode.children; siblings.splice(siblings.indexOf(this), 1); this.parentNode = null; }
  contains(node) { while (node) { if (node === this) return true; node = node.parentNode; } return false; }
  matches(selector) {
    return selector.split(",").some(part => {
      part = part.trim();
      const tag = part.match(/^[a-z][a-z0-9]*/i); if (tag && this.tagName !== tag[0].toUpperCase()) return false;
      const id = part.match(/#([\w-]+)/); if (id && this.id !== id[1]) return false;
      const classes = Array.from(part.matchAll(/\.([\w-]+)/g)); if (classes.some(match => !this.className.split(/\s+/).includes(match[1]))) return false;
      for (const match of part.matchAll(/\[([^\]=]+)(?:="([^"]*)")?\]/g)) { const value = this.getAttribute(match[1]); if (value === null || (match[2] !== undefined && value !== match[2])) return false; }
      return true;
    });
  }
  querySelectorAll(selector) { const nodes = []; const visit = parent => { for (const node of parent.children) { if (node.matches(selector)) nodes.push(node); visit(node); } }; visit(this); return nodes; }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { let node = this; while (node) { if (node.matches(selector)) return node; node = node.parentNode; } return null; }
  insertAdjacentElement(where, node) { assert.equal(where, "afterend"); node.remove(); const parent = this.parentNode; node.parentNode = parent; parent.children.splice(parent.children.indexOf(this) + 1, 0, node); }
  addEventListener(type, callback) { (this.listeners[type] ||= []).push(callback); }
  focus() { this.document.activeElement = this; }
  click() { if (this.disabled) return; const event = { target: this, preventDefault() {} }; for (const callback of this.listeners.click || []) callback(event); this.document.fire("click", event); if (this.tagName === "A" && this.download) this.document.downloads.push(this.download); }
}
class Document {
  constructor() { this.readyState = "complete"; this.listeners = {}; this.body = new Element("body", this); this.activeElement = this.body; this.downloads = []; this.visibilityState = "visible"; }
  createElement(tag) { return new Element(tag, this); }
  querySelectorAll(selector) { return this.body.querySelectorAll(selector); }
  querySelector(selector) { return this.body.querySelector(selector); }
  getElementById(id) { return this.body.querySelectorAll("[id]").find(node => node.id === id) || null; }
  addEventListener(type, callback) { (this.listeners[type] ||= []).push(callback); }
  fire(type, event = {}) { for (const callback of this.listeners[type] || []) callback(event); }
}
function browser(backend = storage(), withWorkspace = true, locks = new FakeLockManager(true)) {
  const document = new Document();
  const main = document.createElement("main"); document.body.append(main);
  if (withWorkspace) { const section = document.createElement("section"); section.id = "research-workspace"; main.append(section); }
  const add = item => { const node = document.createElement("button"); node.className = "research-add"; node.setAttribute("data-evidence", typeof item === "string" ? item : JSON.stringify(item)); main.append(node); return node; };
  const first = add(evidence()); const second = add(evidence());
  const listeners = {};
  const blobs = [];
  const window = { document, location: { origin: ORIGIN }, navigator: { locks }, localStorage: backend, Blob, URL: { createObjectURL(blob) { blobs.push(blob); return "blob:test"; }, revokeObjectURL() {} }, setTimeout(callback) { callback(); }, addEventListener(type, callback) { (listeners[type] ||= []).push(callback); }, MutationObserver: class { constructor(callback) { window.mutations = callback; } observe() {} } };
  const run = () => vm.runInNewContext(script, { window, URL });
  run();
  return { document, window, first, second, backend, blobs, add, run, fire(type, event = {}) { for (const callback of listeners[type] || []) callback(event); } };
}
function findButton(document, label) { return document.querySelectorAll("button").find(node => node.textContent === label); }
function status(document) { return document.querySelector(".research-live").textContent; }
function attachContext(page, node, ctx) {
  const container = page.document.createElement("div");
  container.setAttribute("data-research-context", typeof ctx === "string" ? ctx : JSON.stringify(ctx));
  node.parentNode.append(container); container.append(node);
  page.window.mutations([{ type: "attributes", addedNodes: [], target: container }]);
  return container;
}

test("DOM surrounding context attaches to both evidence cards and adds a second task instead of removing", async () => {
  const page = browser();
  const one = context(), two = context({ original_question: "第二个原始任务𠮷？", company_type: "一人公司" });
  attachContext(page, page.first, one); attachContext(page, page.second, two);
  page.first.click(); await settle();
  assert.equal(page.second.textContent, "关联当前研究任务");
  page.second.click(); await settle();
  assert.equal(page.document.querySelector(".research-confirm"), null);
  assert.deepEqual(JSON.parse(page.backend.raw()).items[0].research_contexts, [research.validateContext(one), research.validateContext(two)]);
  assert.match(status(page.document), /关联当前研究任务/);
  const row = page.document.querySelector(".research-evidence");
  for (const phrase of [one.original_question, two.original_question, "范围冲突", "未支持范围", "排除范围", "查阅权材料尚缺", "73", "unreviewed local snapshot"]) assert.ok(row.textContent.includes(phrase), phrase);
  findButton(page.document, "导出 JSON 草稿").click(); findButton(page.document, "导出 Markdown 草稿").click();
  const out = JSON.parse(await page.blobs[0].text());
  assert.deepEqual(out.tasks.map(task => task.evidence_ids), [[evidence().id], [evidence().id]]);
  assert.ok((await page.blobs[1].text()).includes(two.original_question));
  page.second.click(); await settle(); assert.ok(page.document.querySelector(".research-confirm"));
});

test("DOM old storage remains read-only on load and unknown tasks are explicit in list", () => {
  const raw = envelope([evidence()]), page = browser(storage(raw));
  assert.equal(page.backend.writes, 0); assert.equal(page.backend.raw(), raw);
  assert.match(page.document.querySelector(".research-evidence").textContent, /context unknown/);
  assert.match(page.document.querySelector(".research-evidence").textContent, /unreviewed local snapshot/);
});

test("DOM invalid surrounding contexts never quietly save evidence without its task", async () => {
  const page = browser();
  const container = attachContext(page, page.first, "{");
  assert.equal(page.first.textContent, "证据不可加入");
  page.first.click(); await settle(); assert.match(status(page.document), /上下文 JSON/);
  assert.equal(page.backend.writes, 0);
  container.setAttribute("data-research-context", JSON.stringify(context()));
  page.window.mutations([{ type: "attributes", addedNodes: [], target: container }]);
  page.first.click(); await settle(); assert.equal(JSON.parse(page.backend.raw()).items[0].research_contexts.length, 1);
  container.setAttribute("data-research-context", " ".repeat(research.LIMITS.context + 1));
  page.first.click(); await settle(); assert.match(status(page.document), /超长/);
  assert.equal(JSON.parse(page.backend.raw()).items[0].research_contexts.length, 1);
});

test("DOM task wording stays textContent-only including malicious scope/gaps", async () => {
  const attack = '<script>attack()</script><img src=x onerror="bad">';
  const page = browser();
  attachContext(page, page.first, context({ original_question: attack, company_type: attack, gaps: [{ sentence: attack }] }));
  page.first.click(); await settle();
  assert.equal(page.document.querySelectorAll("script, img, iframe").length, 0);
  assert.ok(page.document.querySelector(".research-evidence").textContent.includes(attack));
});

test("DOM unavailable storage exports temporary contexts and retry merges other-tab task without upgrading status", async () => {
  for (const failure of ["failRead", "failWrite"]) {
    const page = browser(storage(), false), one = context(), two = incomplete({ original_question: "另一页任务？" });
    attachContext(page, page.first, one); page.backend[failure] = true; page.first.click(); await settle();
    findButton(page.document, "导出 JSON 草稿").click();
    assert.equal(JSON.parse(await page.blobs[0].text()).tasks[0].research_context.original_question, one.original_question);
    assert.equal(page.backend.writes, 0);
    page.backend.replace(envelope([evidence({ research_contexts: [two] })])); page.backend[failure] = false;
    page.fire("storage", { key, storageArea: page.backend });
    findButton(page.document, "重试保存").click(); await settle();
    const item = JSON.parse(page.backend.raw()).items[0];
    assert.deepEqual(item.research_contexts, [research.validateContext(two), research.validateContext(one)]);
    assert.equal(item.status, "draft"); assert.equal(item.quote, evidence().quote);
  }
});

test("DOM integration: empty state, duplicate buttons, inline confirmation, Escape and focus", async () => {
  const page = browser();
  assert.equal(page.document.querySelector(".research-empty").hidden, false);
  assert.equal(page.first.getAttribute("aria-pressed"), "false");
  assert.equal(findButton(page.document, "导出 JSON 草稿").disabled, true);
  page.first.focus(); page.first.click(); await settle();
  assert.equal(page.second.getAttribute("aria-pressed"), "true");
  assert.equal(page.document.querySelectorAll(".research-evidence").length, 1);
  assert.equal(page.document.activeElement, page.first);
  page.second.click(); await settle();
  assert.equal(page.document.querySelectorAll(".research-confirm").length, 1);
  assert.equal(page.document.activeElement.textContent, "确认移除");
  page.document.fire("keydown", { key: "Escape", preventDefault() {} });
  assert.equal(page.document.querySelectorAll(".research-confirm").length, 0);
  assert.equal(page.document.activeElement, page.second);
  page.second.click(); await settle(); findButton(page.document, "确认移除").click(); await settle();
  assert.equal(page.first.getAttribute("aria-pressed"), "false");
  assert.equal(page.document.activeElement, page.second);
  assert.equal(page.document.querySelector(".research-empty").hidden, false);
});
test("DOM row removal and clear are confirmed, cancelable and keyboard-focused", async () => {
  const page = browser(); page.first.click(); await settle();
  const remove = findButton(page.document, "移除证据"); remove.focus(); remove.click();
  findButton(page.document, "取消").click();
  assert.equal(page.document.activeElement, remove);
  findButton(page.document, "清空资料夹").click();
  assert.equal(JSON.parse(page.backend.raw()).items.length, 1);
  findButton(page.document, "确认清空").click(); await settle();
  assert.equal(JSON.parse(page.backend.raw()).items.length, 0);
  assert.equal(page.document.activeElement, page.document.querySelector(".research-title"));
});
test("DOM corrupted data shows explicit recovery options, not a misleading empty state", async () => {
  const page = browser(storage(envelope([evidence(), { broken: true }])));
  assert.equal(page.first.getAttribute("aria-disabled"), "true");
  assert.equal(page.document.querySelector(".research-empty").hidden, true);
  assert.match(status(page.document), /无效/);
  findButton(page.document, "恢复有效清单（1 条）").click();
  assert.equal(page.document.activeElement.textContent, "确认恢复");
  findButton(page.document, "确认恢复").click(); await settle();
  assert.equal(page.first.getAttribute("aria-pressed"), "true");
  assert.equal(page.first.getAttribute("aria-disabled"), "false");
});
test("DOM storage event updates every duplicate button and cancels stale confirmation", async () => {
  const page = browser();
  page.backend.replace(envelope([evidence()]));
  page.fire("storage", { key, storageArea: page.backend });
  assert.equal(page.first.getAttribute("aria-pressed"), "true");
  assert.equal(page.second.getAttribute("aria-pressed"), "true");
  page.first.click(); await settle();
  assert.equal(page.document.querySelectorAll(".research-confirm").length, 1);
  page.backend.replace(envelope([]));
  page.fire("storage", { key: null, storageArea: page.backend });
  assert.equal(page.document.querySelectorAll(".research-confirm").length, 0);
  assert.equal(page.first.getAttribute("aria-pressed"), "false");
  assert.match(status(page.document), /共 0 条/);
});
test("DOM buttons on non-workspace pages remain usable and report storage failures", async () => {
  const page = browser(storage(), false);
  page.backend.failWrite = true; page.first.click(); await settle();
  assert.match(status(page.document), /未写入/);
  assert.equal(page.first.getAttribute("aria-pressed"), "true");
  assert.match(page.document.querySelector(".research-storage-warning").textContent, /写入失败/);
  page.backend.failWrite = false;
  const retry = findButton(page.document, "重试保存"); retry.focus(); retry.click(); await settle();
  assert.equal(page.document.activeElement, page.document.querySelector(".research-feedback").querySelector("a"));
  assert.equal(page.document.querySelectorAll(".research-storage-warning").length, 0);
  assert.equal(JSON.parse(page.backend.raw()).items.length, 1);
});
test("DOM dynamic evidence and script double-loading do not double-register events", async () => {
  const page = browser();
  const dynamic = page.add(evidence({ id: "finding:2" }));
  page.window.mutations([{ type: "childList", addedNodes: [dynamic] }]);
  assert.equal(dynamic.getAttribute("aria-pressed"), "false");
  page.run(); dynamic.click(); await settle();
  assert.equal(page.document.querySelectorAll(".research-confirm").length, 0);
  assert.equal(JSON.parse(page.backend.raw()).items.length, 1);
});
test("DOM evidence is textContent only, with no HTML nodes or script execution", () => {
  const dangerous = evidence({ title: "<script>attack()</script>", quote: "<img src=x onerror=attack()>𠮷", limitation: "<iframe src=https://evil.test>" });
  const page = browser(storage(envelope([dangerous])));
  assert.equal(page.document.querySelectorAll("img, script, iframe").length, 0);
  assert.equal(page.document.querySelector(".research-quote").textContent, dangerous.quote);
  assert.equal(page.document.querySelector(".research-evidence-title").textContent, "1. " + dangerous.title);
  const invalid = page.add("{");
  page.window.mutations([{ type: "childList", addedNodes: [invalid] }]);
  invalid.click(); assert.match(status(page.document), /JSON/);
});
test("DOM both download formats use local Blob URLs and retain the draft metadata", async () => {
  const page = browser(); page.first.click(); await settle();
  findButton(page.document, "导出 JSON 草稿").click();
  findButton(page.document, "导出 Markdown 草稿").click();
  assert.equal(page.document.downloads.length, 2);
  assert.match(page.document.downloads[0], /research-draft-.*\.json$/);
  const out = JSON.parse(await page.blobs[0].text());
  assert.equal(out.items[0].body_sha256, evidence().body_sha256);
  assert.equal(out.items[0].end, evidence().end);
  assert.match(await page.blobs[1].text(), /非法律意见/);
});

test("DOM non-workspace write/read failures offer both local exports with temporary items", async () => {
  for (const failure of ["failWrite", "failRead"]) {
    const page = browser(storage(), false);
    page.backend[failure] = true;
    page.first.click(); await settle();
    const feedback = page.document.querySelector(".research-feedback");
    assert.match(feedback.textContent, /离开当前页.*会丢失未保存项/);
    for (const label of ["导出 JSON 草稿", "导出 Markdown 草稿"]) {
      const action = findButton(page.document, label);
      assert.ok(feedback.contains(action));
      action.click();
    }
    assert.equal(page.document.downloads.length, 2);
    assert.deepEqual(JSON.parse(await page.blobs[0].text()).items, [evidence()]);
    assert.ok((await page.blobs[1].text()).includes(evidence().quote));
    assert.equal(page.backend.writes, 0);
    assert.equal(page.backend.raw(), null);
  }
});

test("DOM raw backups preserve damaged/unknown data exactly without accepting or writing it", async () => {
  const unknown = " \r\n" + JSON.stringify({ schema_version: 99, items: [evidence({ status: "accepted" })] }, null, 2) + "\r\n  ";
  for (const raw of ["\ufeff \r\n损坏 JSON 𠮷 <script>\u0000\r\n  {", unknown, " ".repeat(research.LIMITS.storage + 1), "坏\ud800\r\n\udfff𠮷"]) {
    const page = browser(storage(raw));
    assert.equal(page.document.querySelectorAll(".research-evidence").length, 0);
    assert.equal(page.first.getAttribute("aria-pressed"), "false");
    assert.match(page.document.querySelector(".research-storage-warning").textContent, /不是有效证据或草稿 JSON/);
    findButton(page.document, "备份原始本地数据").click();
    assert.equal(page.blobs.length, 1);
    assert.match(page.document.downloads[0], /research-raw-local-data-.*\.txt$/);
    const bytes = Buffer.from(await page.blobs[0].arrayBuffer());
    if (/[\uD800-\uDFFF]/u.test(raw)) {
      assert.equal(page.blobs[0].type, "text/plain;charset=utf-16le");
      assert.deepEqual([...bytes.subarray(0, 2)], [255, 254]);
      assert.equal(bytes.subarray(2).toString("utf16le"), raw);
    } else {
      assert.equal(page.blobs[0].type, "text/plain;charset=utf-8");
      assert.equal(bytes.toString("utf8"), raw);
    }
    assert.equal(page.backend.writes, 0);
    assert.equal(page.backend.raw(), raw);
    assert.equal(page.first.getAttribute("aria-pressed"), "false");
    page.backend.failRead = true;
    page.fire("pageshow");
    assert.equal(findButton(page.document, "备份原始本地数据"), undefined);
    assert.match(page.document.querySelector(".research-storage-warning").textContent, /不可备份/);
    assert.equal(page.backend.writes, 0);
  }
  const backend = storage(unknown);
  const store = research.createStore(() => backend, ORIGIN);
  backend.failRead = true;
  store.refresh();
  assert.deepEqual(store.rawBackup(), { raw: unknown, readable: false });
  const blocked = storage(); blocked.failRead = true;
  assert.match(browser(blocked, false).document.querySelector(".research-storage-warning").textContent, /不可备份/);
});

test("DOM unchanged refreshes preserve confirmation/row/focus while real changes cancel", async () => {
  const page = browser(storage(envelope([evidence()])));
  findButton(page.document, "移除证据").click();
  const row = page.document.querySelector(".research-evidence");
  const confirmation = page.document.querySelector(".research-confirm");
  const accept = page.document.activeElement;
  const unchanged = () => {
    assert.equal(page.document.querySelector(".research-confirm"), confirmation);
    assert.equal(page.document.querySelector(".research-evidence"), row);
    assert.equal(page.document.activeElement, accept);
  };
  page.fire("pageshow"); unchanged();
  page.document.fire("visibilitychange"); unchanged();
  page.backend.replace(" \n" + envelope([evidence()]) + "\n");
  page.fire("storage", { key, storageArea: page.backend }); unchanged();
  const dynamic = page.add(evidence());
  page.window.mutations([{ type: "childList", addedNodes: [dynamic] }]);
  assert.equal(dynamic.getAttribute("aria-pressed"), "true"); unchanged();
  page.backend.replace(envelope([evidence({ title: "跨页更新后的标题" })]));
  page.fire("storage", { key, storageArea: page.backend });
  assert.equal(page.document.querySelector(".research-confirm"), null);
  assert.notEqual(page.document.querySelector(".research-evidence"), row);
  assert.match(page.document.querySelector(".research-evidence-title").textContent, /跨页更新/);
  findButton(page.document, "清空资料夹").click();
  const clearConfirmation = page.document.querySelector(".research-confirm");
  const clearFocus = page.document.activeElement;
  page.fire("pageshow");
  assert.equal(page.document.querySelector(".research-confirm"), clearConfirmation);
  assert.equal(page.document.activeElement, clearFocus);
  page.backend.replace(envelope([])); page.document.fire("visibilitychange");
  assert.equal(page.document.querySelector(".research-confirm"), null);
  const damaged = browser(storage(envelope([evidence(), { broken: true }])));
  findButton(damaged.document, "恢复有效清单（1 条）").click();
  const recovery = damaged.document.querySelector(".research-confirm");
  const recoveryFocus = damaged.document.activeElement;
  damaged.fire("pageshow");
  assert.equal(damaged.document.querySelector(".research-confirm"), recovery);
  assert.equal(damaged.document.activeElement, recoveryFocus);
  damaged.backend.replace(envelope([evidence(), { different: true }]));
  damaged.fire("storage", { key, storageArea: damaged.backend });
  assert.equal(damaged.document.querySelector(".research-confirm"), null);
  const lateWorkspace = browser(storage(envelope([evidence()])), false);
  const section = lateWorkspace.document.createElement("section"); section.id = "research-workspace";
  lateWorkspace.document.body.append(section);
  lateWorkspace.window.mutations([{ type: "childList", addedNodes: [section] }]);
  assert.equal(section.querySelectorAll(".research-evidence").length, 1);
  const unsaved = browser(); unsaved.backend.failWrite = true; unsaved.first.click(); await settle();
  findButton(unsaved.document, "移除证据").click();
  const pendingConfirmation = unsaved.document.querySelector(".research-confirm");
  const pendingFocus = unsaved.document.activeElement;
  const pendingRow = unsaved.document.querySelector(".research-evidence");
  unsaved.fire("pageshow"); unsaved.document.fire("visibilitychange");
  assert.equal(unsaved.document.querySelector(".research-confirm"), pendingConfirmation);
  assert.equal(unsaved.document.querySelector(".research-evidence"), pendingRow);
  assert.equal(unsaved.document.activeElement, pendingFocus);
});

test("DOM queued add/remove/clear/recover/retry expose saving state and block repeated actions and exports", async () => {
  const names = new Set();
  for (const method of ["add", "remove", "clear", "recover", "retry"]) {
    const initial = method === "recover" ? envelope([evidence(), { broken: true }]) : method === "retry" ? null : envelope([evidence()]);
    const backend = storage(initial), locks = new FakeLockManager(), page = browser(backend, true, locks);
    let trigger;
    if (method === "add") {
      trigger = page.add(evidence({ id: "finding:2" }));
      page.window.mutations([{ type: "childList", addedNodes: [trigger] }]);
    } else if (method === "retry") {
      backend.failWrite = true; page.first.click();
      await locks.grantNext(); await settle();
      assert.match(page.document.querySelector(".research-count").textContent, /未保存/);
      backend.failWrite = false;
      backend.replace(envelope([evidence({ id: "finding:2" })]));
      page.fire("storage", { key, storageArea: backend });
      trigger = findButton(page.document, "重试保存");
    } else {
      const open = findButton(page.document, method === "remove" ? "移除证据" : method === "clear" ? "清空资料夹" : "恢复有效清单（1 条）");
      open.click();
      trigger = findButton(page.document, method === "remove" ? "确认移除" : method === "clear" ? "确认清空" : "确认恢复");
    }
    const raw = backend.raw(), writes = backend.writes;
    trigger.focus(); trigger.click();
    assert.equal(locks.queue.length, 1); assert.equal(backend.raw(), raw); assert.equal(backend.writes, writes);
    assert.match(status(page.document), /保存中/);
    assert.equal(page.document.querySelector(".research-live").getAttribute("role"), "status");
    assert.equal(page.document.getElementById("research-workspace").getAttribute("aria-busy"), "true");
    for (const node of page.document.querySelectorAll("button.research-button, button.research-add")) assert.equal(node.disabled, true, method + ": " + node.textContent);
    findButton(page.document, "导出 JSON 草稿").click();
    page.first.click(); page.second.click();
    assert.equal(page.blobs.length, 0); assert.equal(locks.queue.length, 1);
    page.fire("pageshow"); page.fire("storage", { key, storageArea: backend });
    assert.match(status(page.document), /保存中/);
    const dynamic = page.add(evidence({ id: "finding:9" }));
    page.window.mutations([{ type: "childList", addedNodes: [dynamic] }]);
    assert.equal(dynamic.disabled, true);
    // Native browsers may drop focus when a focused button becomes disabled.
    page.document.activeElement = page.document.body;
    await locks.grantNext(); await settle();
    assert.equal(page.first.disabled, false); assert.equal(dynamic.disabled, false);
    assert.equal(page.document.getElementById("research-workspace").getAttribute("aria-busy"), "false");
    assert.doesNotMatch(status(page.document), /保存中/);
    assert.notEqual(page.document.activeElement, page.document.body);
    const ids = JSON.parse(backend.raw()).items.map(item => item.id);
    assert.deepEqual(ids, method === "add" ? ["finding:1", "finding:2"] : method === "remove" || method === "clear" ? [] : method === "retry" ? ["finding:2", "finding:1"] : ["finding:1"]);
    const action = findButton(page.document, "导出 JSON 草稿");
    assert.equal(action.disabled, ids.length === 0);
    if (ids.length) {
      action.click();
      assert.deepEqual(JSON.parse(await page.blobs[0].text()).items.map(item => item.id), ids);
    }
    for (const request of locks.requests) names.add(request.name);
  }
  assert.equal(names.size, 1);
});

test("DOM two pages queue concurrent additions and synchronize without lost selections", async () => {
  const backend = storage(), locks = new FakeLockManager();
  const a = browser(backend, true, locks), b = browser(backend, true, locks);
  const other = b.add(evidence({ id: "finding:2" }));
  a.first.click(); other.click();
  assert.equal(locks.queue.length, 2); assert.equal(backend.writes, 0);
  await locks.grantNext(); await settle();
  b.fire("storage", { key, storageArea: backend });
  assert.match(status(b.document), /保存中/); assert.equal(other.disabled, true);
  await locks.grantNext(); await settle();
  a.fire("storage", { key, storageArea: backend });
  assert.equal(a.document.querySelectorAll(".research-evidence").length, 2);
  assert.equal(b.document.querySelectorAll(".research-evidence").length, 2);
  assert.equal(backend.writes, 2);
});

test("DOM missing lock API never writes and leaves temporary exports enabled after failure", async () => {
  for (const withWorkspace of [true, false]) {
    const backend = storage(), page = browser(backend, withWorkspace, null);
    page.first.focus(); page.first.click();
    assert.match(status(page.document), /保存中/);
    await settle();
    assert.equal(backend.writes, 0); assert.equal(backend.raw(), null);
    assert.match(page.document.querySelector(".research-count").textContent, /未保存/);
    assert.match(page.document.querySelector(".research-storage-warning").textContent, /不能协调多页面保存，本页临时保留，请导出/);
    assert.equal(page.first.disabled, false); assert.equal(page.document.activeElement, page.first);
    for (const label of ["导出 JSON 草稿", "导出 Markdown 草稿"]) {
      const action = findButton(page.document, label); assert.equal(action.disabled, false); action.click();
    }
    assert.equal(JSON.parse(await page.blobs[0].text()).items.length, 1);
    findButton(page.document, "重试保存").click(); await settle();
    assert.equal(backend.writes, 0); assert.equal(findButton(page.document, "导出 JSON 草稿").disabled, false);
  }
});

test("DOM lock rejection is handled, never writes unlocked, and pending data can still export and retry", async () => {
  const backend = storage(), locks = new FakeLockManager(), page = browser(backend, false, locks);
  page.first.click(); locks.rejectNext(); await settle();
  assert.equal(backend.writes, 0); assert.equal(backend.raw(), null);
  assert.match(status(page.document), /锁申请失败/); assert.equal(page.first.disabled, false);
  assert.equal(page.first.getAttribute("aria-pressed"), "false");
  backend.failWrite = true; page.first.click();
  await locks.grantNext(); await settle();
  backend.failWrite = false;
  findButton(page.document, "重试保存").click();
  assert.equal(findButton(page.document, "导出 JSON 草稿").disabled, true);
  locks.rejectNext(); await settle();
  assert.equal(backend.writes, 0); assert.equal(backend.raw(), null);
  assert.match(status(page.document), /锁申请失败/);
  assert.equal(findButton(page.document, "导出 JSON 草稿").disabled, false);
  findButton(page.document, "导出 JSON 草稿").click();
  assert.equal(JSON.parse(await page.blobs[0].text()).items.length, 1);
  findButton(page.document, "重试保存").click();
  await locks.grantNext(); await settle();
  assert.equal(backend.writes, 1); assert.equal(JSON.parse(backend.raw()).items.length, 1);
  assert.equal(page.document.querySelector(".research-storage-warning"), null);
});

test("DOM headings and source names distinguish cards; actions precede unabridged quotes", () => {
  const items = [evidence({ quote: "长引文𠮷\n".repeat(10000) }), evidence({ id: "finding:2", title: "另一条文" })];
  const page = browser(storage(envelope(items)));
  assert.equal(page.document.querySelector(".research-title").tagName, "H2");
  const caution = page.document.querySelector(".research-caution");
  assert.equal(caution.tagName, "DETAILS");
  assert.equal(caution.querySelector("summary").textContent, "关于收藏与导出");
  assert.equal(Boolean(caution.open), false);
  assert.equal(page.document.querySelector(".research-empty").querySelector("h3").textContent, "把有用的条文留在这里");
  const rows = page.document.querySelectorAll(".research-evidence");
  rows.forEach((row, index) => {
    assert.equal(row.querySelector(".research-evidence-title").tagName, "H3");
    assert.equal(row.querySelector(".research-quote-label").tagName, "H4");
    assert.equal(row.querySelector("h2"), null);
    const actions = row.querySelector(".research-evidence-actions");
    assert.equal(actions.querySelector("a").textContent, "查看原文与定位");
    const target = new URL(actions.querySelector("a").href, ORIGIN);
    assert.equal(target.searchParams.get("return"), "/research");
    assert.equal(target.searchParams.get("start"), String(items[index].start));
    assert.equal(target.searchParams.get("end"), String(items[index].end));
    assert.equal(actions.querySelector("a").getAttribute("aria-label"), "研究预览原文及定位（离开已审定视图）：" + items[index].title);
    assert.equal(actions.querySelector("button").getAttribute("aria-label"), "移除证据：" + items[index].title);
    assert.ok(row.children.indexOf(actions) < row.children.indexOf(row.querySelector(".research-quote-label")));
    assert.ok(row.children.indexOf(actions) < row.children.indexOf(row.querySelector(".research-quote")));
    assert.equal(row.querySelector(".research-quote").textContent, items[index].quote);
  });
  assert.deepEqual(JSON.parse(research.exportResearch(items, "json", ORIGIN)).items, items);
  assert.ok(research.exportResearch(items, "markdown", ORIGIN).includes(items[0].quote));
});

test("DOM empty browse link goes to the workspace rather than the commercial homepage", async () => {
  const page = browser();
  const empty = page.document.querySelector(".research-empty");
  assert.equal(empty.hidden, false);
  assert.equal(empty.querySelector("a").href, "/workspace");
  page.first.click(); await settle();
  findButton(page.document, "清空资料夹").click();
  findButton(page.document, "确认清空").click(); await settle();
  assert.equal(empty.hidden, false);
  assert.equal(empty.querySelector("a").href, "/workspace");
});

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {
  readerPath, nodeReaderUrl, safeResultUrl, catalogResults, nextOption, createCatalogSearch,
  directedCites, citationLinks, questionHost, resolveQuestionHost, cameraForBounds, zoomCamera,
} = require("../app/map.js");

const origin = "http://localhost:8092";
const hit = (id = "cn-company-1", title = "第一条") => ({ id, title, type: "provision", url: "/p/" + id });
const pack = (results = [hit()], total = results.length) => ({ results, scope: "catalog", total });
const response = (data, ok = true) => ({ ok, json: async () => data });
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((a, b) => { resolve = a; reject = b; });
  return { promise, resolve, reject };
};
const flush = async () => { for (let i = 0; i < 12; i += 1) await Promise.resolve(); };

function searchHarness() {
  const requests = [];
  const states = [];
  const timers = new Map();
  let next = 0;
  const search = createCatalogSearch({
    origin, publish: (state) => states.push(state),
    schedule: (run) => { timers.set(++next, run); return next; },
    unschedule: (id) => timers.delete(id),
    fetcher: (url, options) => {
      const task = deferred();
      requests.push({ url, options, ...task });
      return task.promise;
    },
  });
  const tick = () => { const jobs = [...timers.values()]; timers.clear(); jobs.forEach((run) => run()); };
  return { search, requests, states, timers, tick };
}

test("only matching local reader routes and safe parameters are accepted", () => {
  assert.equal(safeResultUrl("/p/cn-company-1?start=5&end=20&return=https://evil.test#x", origin, "cn-company-1", "article"), "/p/cn-company-1?start=5&end=20");
  assert.equal(safeResultUrl(origin + "/read/q/q29?a=cn&b=vn", origin, "q29", "q"), "/read/q/q29?a=cn&b=vn");
  for (const url of [
    "https://evil.test/p/cn-company-1", "//evil.test/p/cn-company-1",
    "javascript:alert(1)", "data:text/html,x", "/p/cn-company-1/extra",
    "/p/../p/cn-company-1", "/p/%2e%2e/p/cn-company-1",
    "/p/cn-company-1\\x", "/p/cn-company-1\n", "/api/search?q=x", "/review/q/q29",
    "/read/p/cn-company-1", "/law/cn-company-1", "/p/other",
  ]) assert.equal(safeResultUrl(url, origin, "cn-company-1", "article"), "", url);
  assert.equal(safeResultUrl("/c/cn-1", origin, "cn-1", "case"), "/c/cn-1");
  assert.equal(safeResultUrl("/realm/us", origin, "us", "country"), "/realm/us");
});

test("encoded single-segment IDs preserve exact Unicode and URL punctuation without allowing traversal", () => {
  for (const id of ["公司法.第一条", "cn-company-1#part", "cn-company-1?part", "q.29", "case;part", "a..b", "百分比%", "甲😀乙"]) {
    for (const [kind, route] of [["law", "law"], ["article", "p"], ["q", "q"], ["case", "c"], ["country", "realm"]]) {
      const expected = "/" + route + "/" + encodeURIComponent(id);
      assert.equal(readerPath(kind, id), expected);
      assert.equal(safeResultUrl(expected + "?return=https://evil.test&start=2&end=8", origin, id, kind), expected + "?start=2&end=8");
      assert.equal(nodeReaderUrl({ kind, id, side: id }, origin), expected);
      assert.equal(decodeURIComponent(new URL(expected, origin).pathname.split("/").at(-1)), id);
      assert.equal(safeResultUrl(expected, origin, id + "other", kind), "");
    }
  }
  assert.equal(safeResultUrl("/p/%63n-company-1", origin, "cn-company-1", "article"), "/p/cn-company-1");
  assert.equal(safeResultUrl("/read/q/" + encodeURIComponent("问.29#甲"), origin, "问.29#甲", "q"), "/read/q/" + encodeURIComponent("问.29#甲"));
  for (const id of ["", ".", "..", "a/b", "a\\b", "a\u0000b", "a\nb", "a\u007fb", "\ud800"]) {
    assert.equal(readerPath("article", id), "", JSON.stringify(id));
    assert.equal(safeResultUrl("/p/" + (id === "\ud800" ? "%ED%A0%80" : encodeURIComponent(id)), origin, id, "article"), "", JSON.stringify(id));
  }
  for (const segment of ["%", "%ZZ", "%E0%A4%A", "%FF", "%2e", "%2E%2e", "%2F", "%5c", "%00", "%0a", "%7f"]) {
    let id;
    try { id = decodeURIComponent(segment); } catch { id = segment; }
    assert.equal(safeResultUrl("/p/" + segment, origin, id, "article"), "", segment);
  }
  assert.equal(readerPath("unknown", "q29"), "");
});

test("catalog normalization keeps more than eight results, treats titles as text, filters unsafe and duplicate results", () => {
  const title = '<img src=x onerror="alert(1)">';
  const results = Array.from({ length: 12 }, (_, i) => hit("cn-company-" + i, title));
  results.push(hit("cn-company-0"), { ...hit(), url: "https://evil.test/p/cn-company-1" }, null, { ...hit(), type: "mystery" });
  const normalized = catalogResults(pack(results, 40), origin);
  assert.equal(normalized.results.length, 12);
  assert.equal(normalized.results[0].title, title);
  assert.equal(normalized.total, 40);
  assert.equal(normalized.omitted, 4);
});

test("unknown scope and malformed catalog payloads fail explicitly", () => {
  for (const data of [null, {}, { ...pack(), scope: "loaded" }, { ...pack(), total: 0 }, { ...pack(), total: -1 }, { ...pack(), total: "1" }, { ...pack(), results: {} }]) {
    assert.throws(() => catalogResults(data, origin));
  }
  assert.deepEqual(catalogResults(pack([]), origin).results, []);
});

test("debounce sends only the latest full query and clearing cancels scheduled work", async () => {
  const h = searchHarness();
  h.search.request("旧");
  const query = "背景。".repeat(150) + " &股东?";
  h.search.request(" " + query + " ");
  assert.equal(h.timers.size, 1);
  h.tick();
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests[0].url, "/api/search?q=" + encodeURIComponent(query));
  h.requests[0].resolve(response(pack()));
  await flush();
  assert.equal(h.states.at(-1).status, "ready");
  h.search.request("另一个");
  h.search.request("   ");
  h.tick();
  assert.equal(h.requests.length, 1);
  assert.equal(h.states.at(-1).status, "idle");
});

test("new input aborts in-flight work immediately, even before the debounce fires", async () => {
  const h = searchHarness();
  h.search.request("旧"); h.tick();
  h.search.request("新");
  assert.equal(h.requests[0].options.signal.aborted, true);
  h.requests[0].resolve(response(pack([hit("old")])));
  await flush();
  assert.equal(h.states.at(-1).status, "waiting");
  h.tick();
  h.requests[1].resolve(response(pack([hit("new")])));
  await flush();
  assert.equal(h.states.at(-1).results[0].id, "new");
});

test("a stale JSON body cannot overwrite a newer response", async () => {
  const h = searchHarness();
  const body = deferred();
  h.search.request("旧"); h.tick();
  h.requests[0].resolve({ ok: true, json: () => body.promise });
  await flush();
  h.search.request("新"); h.tick();
  h.requests[1].resolve(response(pack([hit("new")])));
  await flush();
  body.resolve(pack([hit("old")]));
  await flush();
  assert.equal(h.states.at(-1).query, "新");
  assert.equal(h.states.at(-1).results[0].id, "new");
});

test("HTTP, network, JSON, and scope failures retain the query and allow immediate retry", async () => {
  for (const failure of ["http", "network", "json", "scope"]) {
    const h = searchHarness();
    h.search.request("原输入", true);
    const req = h.requests[0];
    if (failure === "http") req.resolve(response({}, false));
    if (failure === "network") req.reject(new Error("offline"));
    if (failure === "json") req.resolve({ ok: true, json: async () => { throw new Error("bad json"); } });
    if (failure === "scope") req.resolve(response({ ...pack(), scope: "local" }));
    await flush();
    assert.equal(h.states.at(-1).status, "error");
    assert.equal(h.states.at(-1).query, "原输入");
    h.search.request("原输入", true);
    h.requests[1].resolve(response(pack([])));
    await flush();
    assert.equal(h.states.at(-1).status, "ready");
    assert.equal(h.states.at(-1).results.length, 0);
  }
});

test("cancel suppresses late success and failure without a false error", async () => {
  for (const fail of [false, true]) {
    const h = searchHarness();
    h.search.request("输入", true);
    h.search.cancel();
    const count = h.states.length;
    assert.equal(h.requests[0].options.signal.aborted, true);
    if (fail) h.requests[0].reject(new Error("aborted"));
    else h.requests[0].resolve(response(pack()));
    await flush();
    assert.equal(h.states.length, count);
  }
});

test("Arrow keys select and wrap without assuming a selected first item", () => {
  assert.equal(nextOption(-1, "ArrowDown", 3), 0);
  assert.equal(nextOption(-1, "ArrowUp", 3), 2);
  assert.equal(nextOption(2, "ArrowDown", 3), 0);
  assert.equal(nextOption(0, "ArrowUp", 3), 2);
  assert.equal(nextOption(-1, "ArrowDown", 0), -1);
  assert.equal(nextOption(1, "Enter", 3), 1);
});

function graphNodes() {
  return new Map([
    ["law-a", { kind: "law", id: "law-a" }], ["law-b", { kind: "law", id: "law-b" }],
    ["a", { kind: "article", law: "law-a" }], ["b", { kind: "article", law: "law-a" }],
    ["c", { kind: "article", law: "law-b" }],
  ]);
}

test("actual [src,dst] edges preserve reverse and self citations; missing endpoints are not fabricated", () => {
  const nodes = graphNodes();
  const seen = new Set();
  const pairs = [["a", "b"], ["b", "a"], ["a", "b"], ["a", "a"], ["a", "c"], ["a", "missing"], ["law-a", "a"], { src_id: "a", dst_id: "b" }, ["a"]];
  const edges = directedCites(pairs, (id) => nodes.get(id), seen);
  assert.deepEqual(edges, [["a", "b"], ["b", "a"], ["a", "a"], ["a", "c"]]);
  assert.deepEqual(directedCites(pairs, (id) => nodes.get(id), seen), []);
  assert.deepEqual(citationLinks(edges, "a").map((edge) => edge.direction), ["outgoing", "incoming", "self", "outgoing"]);
  assert.deepEqual(citationLinks(edges, "b").map((edge) => [edge.src, edge.dst, edge.direction]), [["a", "b", "incoming"], ["b", "a", "outgoing"]]);
});

test("a question with no associated laws or articles never fetches a default law", async () => {
  const nodes = graphNodes();
  let calls = 0;
  const question = { arts: [], laws: [] };
  assert.equal(await resolveQuestionHost(question, (id) => nodes.get(id), async () => { calls += 1; }), "");
  assert.equal(calls, 0);
  assert.equal(questionHost({ arts: ["missing", "law-a"] }, (id) => nodes.get(id)), "");
});

test("unloaded question law hints are loaded before verifying actual associations", async () => {
  const nodes = graphNodes();
  const question = { arts: [], laws: ["law-b"] };
  const calls = [];
  const host = await resolveQuestionHost(question, (id) => nodes.get(id), async (id) => {
    calls.push(id); question.arts.push("c");
  });
  assert.equal(host, "law-b");
  assert.deepEqual(calls, ["law-b"]);
  assert.equal(await resolveQuestionHost({ arts: [], laws: ["law-a"] }, (id) => nodes.get(id), async () => {}), "");
  await assert.rejects(resolveQuestionHost(question, (id) => nodes.get(id), async () => { throw new Error("failed"); }));
});

test("host ranking counts only distinct real linked articles", () => {
  const nodes = graphNodes();
  assert.equal(questionHost({ arts: ["a", "b", "c", "c", "c", "missing"] }, (id) => nodes.get(id)), "law-a");
});

// Lightweight DOM/canvas fixture: exercise the real entry point without dependencies
// or changing viewer.py. This is not a substitute for real-device layout testing.
function browserFixture(width = 390, { height = 700, data: mapData, hash = "" } = {}) {
  const ids = new Map();
  let document;
  class Element {
    constructor(tag) {
      this.tagName = tag.toUpperCase(); this.children = []; this.listeners = new Map();
      this.attributes = new Map(); this.style = {}; this.dataset = {}; this.hidden = false;
      this.textContent = ""; this.value = ""; this.clientWidth = 0; this.clientHeight = 0;
      this.classes = new Set();
      this.classList = { toggle: (key, on) => { if (on) this.classes.add(key); else this.classes.delete(key); } };
    }
    set id(value) { this._id = value; ids.set(value, this); }
    get id() { return this._id || ""; }
    set innerHTML(value) { this.htmlWrites = (this.htmlWrites || 0) + 1; this._html = value; }
    setAttribute(key, value) { this.attributes.set(key, String(value)); }
    getAttribute(key) { return this.attributes.get(key) ?? null; }
    removeAttribute(key) { this.attributes.delete(key); }
    appendChild(child) {
      if (child.parentNode) child.parentNode.children = child.parentNode.children.filter((x) => x !== child);
      child.parentNode = this; this.children.push(child); return child;
    }
    append(...children) { children.forEach((child) => this.appendChild(child)); }
    insertBefore(child, before) {
      this.appendChild(child); this.children.pop(); this.children.splice(this.children.indexOf(before), 0, child);
    }
    replaceChildren(...children) { this.children.forEach((child) => { child.parentNode = null; }); this.children = []; this.append(...children); }
    get firstChild() { return this.children[0] || null; }
    addEventListener(type, fn) { if (!this.listeners.has(type)) this.listeners.set(type, []); this.listeners.get(type).push(fn); }
    dispatch(type, values = {}) {
      const event = { target: this, key: "", preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; }, ...values };
      (this.listeners.get(type) || []).forEach((fn) => fn(event));
      if (!event.stopped && type === "keydown" && this !== window) window.dispatch(type, event);
      if (type === "click" && this.tagName === "A" && !event.defaultPrevented && this.href) location.href = this.href;
      return event;
    }
    contains(target) { return target === this || this.children.some((child) => child.contains(target)); }
    querySelectorAll(selector) {
      const all = this.children.flatMap((child) => [child, ...child.querySelectorAll("*")]);
      if (selector === "*") return all;
      if (selector === "button") return all.filter((child) => child.tagName === "BUTTON");
      if (selector === "[data-view]") return all.filter((child) => child.dataset.view);
      return [];
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    focus() { document.activeElement = this; }
    scrollIntoView() {}
    matches() { return false; }
    setPointerCapture() {}
    get offsetWidth() { return this.id === "map-tools" ? (width <= 720 ? width - 24 : 262) : this.clientWidth || 280; }
    get offsetHeight() {
      if (this.hidden) return 0;
      if (this._offsetHeight !== undefined) return this._offsetHeight;
      if (this.id === "map-tools") return Math.min(height - 78, 12 + this.children.reduce((sum, child) => sum + child.offsetHeight, 0));
      if (this.tagName === "DETAILS") return 32 + (this.open ? this.children.slice(1).reduce((sum, child) => sum + child.offsetHeight, 0) : 0);
      if (this.tagName === "BUTTON" || this.id === "map-tool-nav") return 44;
      if (this.tagName === "SUMMARY") return 32;
      if (this.clientHeight) return this.clientHeight;
      return this.children.length ? this.children.reduce((sum, child) => sum + child.offsetHeight, 0) : this.textContent ? 24 : 0;
    }
    getBoundingClientRect() { return { width: this.offsetWidth, height: this.offsetHeight, left: 0, top: 0 }; }
  }
  document = new Element("document");
  document.documentElement = { lang: "zh" };
  document.head = new Element("head"); document.body = new Element("body");
  document.append(document.head, document.body);
  document.createElement = (tag) => new Element(tag);
  document.getElementById = (id) => ids.get(id) || null;
  const make = (tag, id, parent = document.body) => { const element = new Element(tag); element.id = id; parent.appendChild(element); return element; };
  const form = make("form", "form");
  const input = make("input", "q", form); input.focus();
  make("div", "suggest", form);
  const stage = make("div", "stage");
  for (const id of ["c", "caption", "back", "back-label", "switch", "more", "legend", "legend-note", "zoom", "count", "zin", "zout", "tip", "tip-title", "tip-meta", "tip-gloss", "tip-open"]) {
    make(id === "c" ? "canvas" : id === "tip-open" ? "a" : ["back", "more", "zin", "zout"].includes(id) ? "button" : "div", id, stage);
  }
  stage.clientWidth = width; stage.clientHeight = height;
  ids.get("c").clientWidth = width; ids.get("c").clientHeight = height;
  ids.get("back").appendChild(ids.get("back-label"));
  const canvasCalls = [];
  const ctx = new Proxy({}, { get: (_, key) => key === "measureText" ? (text) => ({ width: String(text).length * 7 }) : (...args) => {
    assert.ok(args.filter((arg) => typeof arg === "number").every(Number.isFinite), "non-finite canvas call: " + key);
    canvasCalls.push([key, ...args]);
  }, set: (_, key, value) => { canvasCalls.push(['style', key, value]); return true; } });
  ids.get("c").getContext = () => ctx;
  const data = make("script", "map-data");
  data.textContent = JSON.stringify(mapData || {
    laws: [{ id: "cn-company", side: "cn", face: "公司法", title: "中国公司法", n: 2 }, { id: "us-law", side: "us", face: "美国法", title: "美国法", n: 2 }],
    questions: [{ id: "q1", text: "关联问题", laws: ["cn-company"] }, { id: "q2", text: "空问题", laws: [] }],
  });
  const window = new Element("window");
  window.devicePixelRatio = 1;
  window.matchMedia = () => ({ matches: width <= 720 });
  const requests = [], timers = new Map(); let nextTimer = 0;
  const location = { hash, origin, href: "" };
  const frames = new Map(); let nextFrame = 0, now = 0;
  const context = {
    document, window, location, history: { replaceState: (_, __, hash) => { location.hash = hash; } },
    requestAnimationFrame: (run) => { frames.set(++nextFrame, run); return nextFrame; },
    performance: { now: () => now }, URL, URLSearchParams, AbortController,
    setTimeout: (run) => { timers.set(++nextTimer, run); return nextTimer; }, clearTimeout: (id) => timers.delete(id),
    fetch: (url, options) => { const task = deferred(); requests.push({ url, options, ...task }); return task.promise; },
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../app/map.js"), "utf8"), context);
  const tick = () => { const tasks = [...timers.values()]; timers.clear(); tasks.forEach((run) => run()); };
  const query = (value) => { input.value = value; input.dispatch("input"); tick(); };
  const frame = (elapsed = 400) => {
    now += elapsed;
    const jobs = [...frames.values()]; frames.clear(); jobs.forEach((run) => run(now));
  };
  const settleFrames = () => {
    let count = 0;
    while (frames.size && count++ < 20) frame();
    assert.equal(frames.size, 0, "animation/refit must settle without a redraw loop");
  };
  settleFrames();
  return { ids, document, window, input, requests, query, tick, location, canvasCalls, frames, frame, settleFrames };
}

test("model relations default off, keep source evidence as text, and persist within the same law", async () => {
  const h = browserFixture(1200, { hash: "#cn-company" });
  const proof = { provision_id: "cn-company-1", start: 0, end: 12, quote: '<img src=x onerror="bad()">' };
  h.requests[0].resolve(response({ articles: [{ id: "cn-company-1", n: 1, label: "第一条" }, { id: "cn-company-2", n: 2, label: "第二条" }], cites: [["cn-company-1", "cn-company-2"]], model_relations: [{ src: "cn-company-1", dst: "cn-company-2", label: "定义适用", reason: "只作草稿", evidence: [proof] }] }));
  await flush(); h.settleFrames();
  const toggle = h.ids.get("map-model-relations");
  assert.equal(toggle.hidden, false);
  assert.equal(toggle.getAttribute("aria-pressed"), "false");
  toggle.dispatch("click");
  assert.equal(toggle.getAttribute("aria-pressed"), "true");
  const list = h.ids.get("map-node-list");
  list.children.find(row => row.children[0].textContent.includes("第一条")).children[0].dispatch("click");
  await flush(); h.settleFrames();
  assert.equal(toggle.getAttribute("aria-pressed"), "true");
  const evidence = h.ids.get("map-model-proofs");
  assert.equal(evidence.hidden, false);
  assert.ok(evidence.children.some(child => child.textContent === proof.quote));
  assert.equal(evidence.htmlWrites, undefined);
  toggle.dispatch("click");
  assert.equal(evidence.hidden, true);
});

test("a graph without model dependencies keeps the model toggle hidden", async () => {
  const h = browserFixture(1200, { hash: "#cn-company" });
  h.requests[0].resolve(response({ articles: [{ id: "cn-company-1", n: 1, label: "第一条" }], model_relations: [{ src: "cn-company-1", dst: "missing", label: "定义适用", reason: "bad", evidence: [] }] }));
  await flush(); h.settleFrames();
  assert.equal(h.ids.get("map-model-relations").hidden, true);
  assert.equal(h.ids.get("map-model-relations").getAttribute("aria-pressed"), "false");
});

test("real combobox uses text nodes, keyboard selection, ARIA, and no-association feedback without fallback", async () => {
  const h = browserFixture();
  assert.equal(h.input.getAttribute("role"), "combobox");
  assert.equal(h.input.getAttribute("aria-controls"), "suggest");
  h.query('<script>alert(1)</script>');
  assert.equal(h.input.getAttribute("aria-busy"), "true");
  const title = '<img src=x onerror="alert(1)">';
  h.requests[0].resolve(response(pack([{ id: "q2", type: "question", title, url: "/q/q2" }])));
  await flush();
  const suggest = h.ids.get("suggest");
  assert.equal(suggest.htmlWrites, undefined);
  assert.equal(suggest.children[0].textContent, "问题 · " + title);
  assert.equal(h.input.getAttribute("aria-expanded"), "true");
  assert.match(h.ids.get("map-search-status").textContent, /全局目录/);
  h.input.dispatch("keydown", { key: "ArrowUp" });
  assert.equal(h.input.getAttribute("aria-activedescendant"), "map-option-0");
  assert.equal(suggest.children[0].getAttribute("aria-selected"), "true");
  h.input.dispatch("keydown", { key: "Enter" });
  await flush();
  assert.equal(h.requests.length, 1);
  assert.equal(h.location.hash, "#all");
  assert.match(h.ids.get("map-message").textContent, /没有关联条文/);
  assert.equal(h.input.value, title);
  assert.equal(h.input.getAttribute("aria-expanded"), "false");
  assert.equal(h.input.getAttribute("aria-activedescendant"), null);
});

test("mouse click and touch-compatible click load unloaded article graphs with both citation directions", async () => {
  const h = browserFixture(1200);
  h.query("美国");
  h.requests[0].resolve(response(pack([hit("us-law-1", "美国第一条")])));
  await flush();
  const button = h.ids.get("suggest").children[0];
  assert.equal(button.dispatch("mousedown").defaultPrevented, true);
  assert.equal(h.requests.length, 1); // mousedown only preserves focus
  button.dispatch("click");
  assert.equal(h.requests[1].url, "/map/law/us-law");
  h.requests[1].resolve(response({ articles: [{ id: "us-law-1", n: 1, label: "第一条" }, { id: "us-law-2", n: 2, label: "第二条" }], cites: [["us-law-1", "us-law-2"], ["us-law-2", "us-law-1"]] }));
  await flush();
  assert.equal(h.location.hash, "#us-law-1");
  assert.match(h.ids.get("tip-meta").textContent, /引用其他条文 1 条 · 被引用 1 条/);
  assert.ok(h.ids.get("map-node-list").children.some((row) => row.children[0].textContent.includes("相互引用")));
  h.input.dispatch("keydown", { key: "Escape" });
  assert.equal(h.location.hash, "#us-law-1");
  assert.equal(h.ids.get("map-controls").open, true);
});

test("lazy question hints are checked and no-association is distinguished from load failure", async () => {
  for (const mode of ["empty", "linked", "failed"]) {
    const h = browserFixture();
    h.query("问题");
    h.requests[0].resolve(response(pack([{ id: "q1", type: "q", title: "关联问题", url: "/q/q1" }])));
    await flush();
    h.ids.get("suggest").children[0].dispatch("click");
    assert.equal(h.requests[1].url, "/map/law/cn-company");
    if (mode === "failed") h.requests[1].reject(new Error("offline"));
    else h.requests[1].resolve(response({ articles: [{ id: "cn-company-1", n: 1, label: "第一条" }], questions: [{ id: "q1", arts: mode === "linked" ? ["cn-company-1"] : [] }] }));
    await flush();
    if (mode === "linked") assert.equal(h.location.hash, "#cn-company/q1");
    else {
      assert.equal(h.location.hash, "#all");
      assert.match(h.ids.get("map-message").textContent, mode === "failed" ? /加载失败，尚不能判断/ : /没有关联条文/);
    }
  }
});

test("Escape and blur suppress late popup reopening, and search errors preserve the editable query", async () => {
  const h = browserFixture();
  h.query("保留输入");
  h.input.dispatch("keydown", { key: "Escape" });
  assert.equal(h.requests[0].options.signal.aborted, true);
  h.requests[0].resolve(response(pack()));
  await flush();
  assert.equal(h.ids.get("suggest").hidden, true);
  assert.equal(h.input.value, "保留输入");
  assert.equal(h.location.hash, "#all");
  h.query("失败输入"); h.requests[1].reject(new Error("offline")); await flush();
  assert.match(h.ids.get("map-search-status").textContent, /检索失败/);
  assert.equal(h.input.value, "失败输入");
  h.input.dispatch("keydown", { key: "Enter" });
  assert.equal(h.requests.length, 3);
  h.input.dispatch("blur", { relatedTarget: h.ids.get("zin") });
  h.requests[2].resolve(response(pack())); await flush();
  assert.equal(h.input.getAttribute("aria-expanded"), "false");
});

test("safe case navigation and unsafe URL filtering never send the reader off-site", async () => {
  const h = browserFixture();
  h.query("案例");
  h.requests[0].resolve(response(pack([{ id: "cn-1", type: "case", title: "案例", url: "/c/cn-1" }, { id: "cn-2", type: "case", title: "恶意", url: "https://evil.test/c/cn-2" }])));
  await flush();
  assert.equal(h.ids.get("suggest").children.length, 1);
  h.ids.get("suggest").children[0].dispatch("click");
  await flush();
  assert.equal(h.location.href, "/c/cn-1");
});

test("real graph reader anchors navigate to exact encoded law, question and article IDs", async () => {
  const lawId = "cn-company.公司#?", questionId = "q.问#?", articleId = lawId + "-1#part?";
  const h = browserFixture(1200, { data: {
    laws: [{ id: lawId, side: "cn", face: "公司法", title: "公司法", n: 1 }],
    questions: [{ id: questionId, text: "问题", laws: [lawId] }],
  } });
  h.ids.get("map-node-list").children[0].children[0].dispatch("click");
  h.settleFrames();
  const lawRow = h.ids.get("map-node-list").children.find((row) => row.children[0].textContent === "法律 · 公司法");
  assert.ok(lawRow);
  lawRow.children[1].dispatch("click");
  assert.equal(h.location.href, "/law/" + encodeURIComponent(lawId));
  lawRow.children[0].dispatch("click");
  assert.equal(h.requests[0].url, "/map/law/" + encodeURIComponent(lawId));
  h.requests[0].resolve(response({
    articles: [{ id: articleId, n: 1, label: "第一条" }],
    questions: [{ id: questionId, arts: [articleId] }],
  }));
  await flush(); h.settleFrames();
  for (const [label, id, route] of [["问题 · 问题", questionId, "q"], ["条文 · 公司法 第一条", articleId, "p"]]) {
    const row = h.ids.get("map-node-list").children.find((row) => row.children[0].textContent === label);
    assert.ok(row, label);
    row.children[1].dispatch("click");
    const url = new URL(h.location.href, origin);
    assert.equal(url.origin, origin);
    assert.equal(url.hash, ""); assert.equal(url.search, "");
    assert.equal(url.pathname, "/" + route + "/" + encodeURIComponent(id));
    assert.equal(decodeURIComponent(url.pathname.split("/").at(-1)), id);
  }
  h.query("第一条");
  h.requests[1].resolve(response(pack([{ id: articleId, title: "第一条", type: "provision", url: "/p/" + encodeURIComponent(articleId) }])));
  await flush();
  h.ids.get("suggest").children[0].dispatch("click");
  await flush(); h.settleFrames();
  h.ids.get("tip-open").dispatch("click");
  assert.equal(h.location.href, "/p/" + encodeURIComponent(articleId));
});

test("real search navigation accepts encoded case IDs and filters decoded slash or control targets", async () => {
  const h = browserFixture();
  const id = "案例.甲#?";
  h.query("案例");
  h.requests[0].resolve(response(pack([
    { id, type: "case", title: "合法案例", url: "/c/" + encodeURIComponent(id) + "?return=//evil.test" },
    { id: "a/b", type: "case", title: "斜线", url: "/c/a%2Fb" },
    { id: "a\\b", type: "case", title: "反斜线", url: "/c/a%5Cb" },
    { id: "a\nb", type: "case", title: "控制字符", url: "/c/a%0Ab" },
    { id: "%ZZ", type: "case", title: "坏编码", url: "/c/%ZZ" },
    { id, type: "case", title: "外部目标", url: "https://evil.test/c/" + encodeURIComponent(id) },
  ])));
  await flush();
  assert.equal(h.ids.get("suggest").children.length, 1);
  h.input.dispatch("keydown", { key: "ArrowDown" });
  h.input.dispatch("keydown", { key: "Enter" });
  await flush();
  assert.equal(h.location.href, "/c/" + encodeURIComponent(id));
  assert.equal(new URL(h.location.href, origin).hash, "");
  assert.equal(new URL(h.location.href, origin).search, "");
});

test("IME composition waits for committed input and does not leak Enter into graph navigation", async () => {
  const h = browserFixture();
  h.input.dispatch("compositionstart");
  h.input.value = "未完成";
  h.input.dispatch("input"); h.tick();
  h.input.dispatch("keydown", { key: "Enter", isComposing: true });
  assert.equal(h.requests.length, 0);
  h.input.value = "公司法";
  h.input.dispatch("compositionend"); h.tick();
  assert.equal(h.requests.length, 1);
  assert.match(h.requests[0].url, /%E5%85%AC%E5%8F%B8%E6%B3%95$/);
  h.requests[0].resolve(response(pack([]))); await flush();
  assert.match(h.ids.get("map-search-status").textContent, /未找到可用结果/);
  assert.equal(h.input.getAttribute("aria-expanded"), "false");
});

test("editing a query or switching view invalidates delayed graph activation", async () => {
  for (const action of ["edit", "view"]) {
    const h = browserFixture();
    h.query("美国");
    h.requests[0].resolve(response(pack([hit("us-law-1")]))); await flush();
    h.ids.get("suggest").children[0].dispatch("click");
    assert.equal(h.requests[1].url, "/map/law/us-law");
    if (action === "edit") {
      h.input.value = "新输入"; h.input.dispatch("input");
    } else {
      h.ids.get("map-node-list").children[0].children[0].dispatch("click");
    }
    h.requests[1].resolve(response({ articles: [{ id: "us-law-1", n: 1, label: "第一条" }] })); await flush();
    assert.equal(h.location.hash, action === "edit" ? "#all" : "#side/cn");
    assert.equal(h.location.href, "");
  }
});

test("narrow screen panels are collapsible and the alternative node list is keyboard-operable and paginated", async () => {
  const h = browserFixture();
  assert.equal(h.ids.get("map-controls").open, false);
  assert.equal(h.ids.get("map-tip-details").open, false);
  assert.equal(h.ids.get("map-nodes").tagName, "DETAILS");
  const countryRow = h.ids.get("map-node-list").children[0];
  countryRow.children[0].dispatch("click");
  assert.equal(h.location.hash, "#side/cn");
  assert.equal(h.document.activeElement.tagName, "SUMMARY");
  h.ids.get("map-node-list").children[0].children[0].dispatch("click");
  h.requests[0].resolve(response({ articles: Array.from({ length: 85 }, (_, i) => ({ id: "cn-company-" + i, n: i, label: "第" + i + "条" })) }));
  await flush();
  assert.equal(h.ids.get("map-node-list").children.length, 10);
  assert.match(h.ids.get("map-scope").textContent, /另 77 个/);
  h.ids.get("map-scope").dispatch("click");
  assert.equal(h.ids.get("map-scope").getAttribute("aria-pressed"), "true");
  assert.equal(h.ids.get("map-node-list").children.length, 40);
  h.ids.get("map-node-more").dispatch("click");
  assert.equal(h.ids.get("map-node-list").children.length, 80);
  assert.equal(h.document.activeElement.tagName, "BUTTON");
  h.ids.get("map-node-more").dispatch("click");
  assert.equal(h.ids.get("map-node-list").children.length, 87);
  assert.equal(h.ids.get("map-node-more").hidden, true);
  h.settleFrames();
});

test("fit camera stays finite for empty, invalid, tiny and over-reserved viewports", () => {
  for (const viewport of [
    { width: 390, height: 700, padTop: 180, padBottom: 70 },
    { width: 1, height: 1, padLeft: 264, padTop: 900, padBottom: 70 },
    { width: 390, height: 100, padTop: 500, padLeft: 16, padRight: 16, padBottom: 70 },
    { width: NaN, height: Infinity, padTop: NaN },
  ]) {
    for (const bounds of [null, { minX: Infinity, minY: NaN, maxX: -Infinity, maxY: 0 }, { minX: -10000, minY: -50000, maxX: 10000, maxY: 50000 }]) {
      const camera = cameraForBounds(bounds, viewport);
      assert.ok(Object.values(camera).every(Number.isFinite));
      assert.ok(camera.k > 0);
    }
  }
});

test("zoom preserves its world anchor and reciprocal zoom restores every point", () => {
  for (const k of [0.002, 0.02, 0.34, 1.5]) {
    const original = {x: 315, y: -200, k};
    for (const [x,y] of [[720,400],[33,81]]) {
      const zoomed = zoomCamera(original, 1.15, x, y);
      assert.ok(Math.abs((x-zoomed.x)/zoomed.k-(x-original.x)/original.k)<1e-7);
      assert.ok(Math.abs((y-zoomed.y)/zoomed.k-(y-original.y)/original.k)<1e-7);
      const restored = zoomCamera(zoomed, 1/1.15, x, y);
      for (const key of ['x','y','k']) assert.ok(Math.abs(restored[key]-original[key])<1e-9);
      assert.ok(zoomCamera(original, 1/1.15, x, y).k <= k);
    }
  }
});

test("new and unknown topics are positioned deterministically across navigation and zoom", () => {
  const laws = Array.from({length: 5}, (_,i)=>({id:'th-law-'+i, side:'th', face:'法律'+i, n:1}));
  const data = {laws, topics:[{key:'contract',title:'合同',position:0}], questions: laws.map((law,i)=>({id:'q'+(133+i),text:'新增问题'+i,topic:i<3?'contract':'future',laws:[law.id]}))};
  const h = browserFixture(1440,{data,hash:'#side/th'});
  const positions = () => h.canvasCalls.slice(h.canvasCalls.findLastIndex(c=>c[0]==='clearRect')).filter(c=>c[0]==='arc').map(c=>c.slice(1,3));
  const before = positions();
  assert.equal(before.length, laws.length);
  assert.equal(new Set(before.map(p=>p.join(','))).size, laws.length);
  h.ids.get('zout').dispatch('click');h.ids.get('zin').dispatch('click');
  positions().forEach((p,i)=>p.forEach((v,j)=>assert.ok(Math.abs(v-before[i][j])<1e-7)));
  h.location.hash='#all';h.window.dispatch('hashchange');h.settleFrames();
  h.location.hash='#side/th';h.window.dispatch('hashchange');h.settleFrames();
  positions().forEach((p,i)=>p.forEach((v,j)=>assert.ok(Math.abs(v-before[i][j])<1e-7)));
});

test("sparse article nodes have readable labels and retain detail access on selection", async () => {
  const law = {id: 'ca-arbitration', side: 'ca', face: '加拿大商事仲裁法', title: '加拿大商事仲裁法', n: 14};
  for (const width of [390, 1440]) {
    const h = browserFixture(width, {height: 1000, data: {laws: [law], questions: []}, hash: '#' + law.id});
    h.requests[0].resolve(response({articles: Array.from({length: 14}, (_, i) => ({id: law.id + '-' + (i + 1), n: i + 1, label: '第' + (i + 1) + '条'}))}));
    await flush(); h.settleFrames();
    const frame = () => h.canvasCalls.slice(h.canvasCalls.findLastIndex(call => call[0] === 'clearRect'));
    const count = width === 390 ? 8 : 14;
    const circles = frame().filter(call => call[0] === 'arc').slice(-count);
    assert.ok(circles.every(call => call[3] >= 5.2));
    assert.ok(frame().some(call => call[0] === 'style' && call[1] === 'fillStyle' && call[2] === '#718b7e'));
    for (let i = 1; i <= count; i++) assert.ok(frame().some(call => call[0] === 'fillText' && call[1] === '第' + i + '条'));
    assert.equal(h.ids.get('map-citations').hidden, true);
    const [, x, y] = circles[0];
    h.ids.get('c').dispatch('pointermove', {clientX: x, clientY: y});
    assert.equal(h.ids.get('tip-title').textContent, '第1条');
    assert.ok(frame().some(call => call[0] === 'fillText' && call[1] === '第1条'));
    h.ids.get('c').dispatch('pointerdown', {clientX: x, clientY: y, pointerId: 1});
    h.ids.get('c').dispatch('pointerup', {pointerId: 1});
    assert.equal(h.ids.get('tip').hidden, false);
    assert.match(h.ids.get('tip-meta').textContent, /加拿大商事仲裁法/);
    assert.equal(h.ids.get('tip-open').href, '/p/ca-arbitration-1');
    assert.match(h.ids.get('map-message').textContent, /没有此条文的引用或问题关联/);
  }
});

test("expanded dense laws scale ordinary nodes apart and retain focused article labels", async () => {
  const law = {id: 'cn-company', side: 'cn', face: '公司法', n: 98};
  const articles = Array.from({length: 98}, (_, i) => ({id: 'cn-company-' + (i + 1), n: i + 1, label: '第' + (i + 1) + '条'}));
  const questions = Array.from({length: 6}, (_, i) => ({id: 'q' + (i + 1), text: '问题' + (i + 1), laws: [law.id]}));
  for (const width of [320, 390, 1440]) {
    const h = browserFixture(width, {height: 1000, data: {laws: [law], questions}, hash: '#' + law.id});
    h.requests[0].resolve(response({articles, questions: questions.map((q, i) => ({id: q.id, arts: [articles[i].id]}))}));
    await flush(); h.settleFrames();
    h.ids.get('map-scope').dispatch('click'); h.settleFrames();
    const frame = () => h.canvasCalls.slice(h.canvasCalls.findLastIndex(call => call[0] === 'clearRect'));
    const circles = () => frame().filter(call => call[0] === 'arc').slice(2);
    for (let zoom = 0; zoom < 3; zoom++) {
      const nodes = circles();
      assert.equal(nodes.length, 104);
      for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {
        assert.ok(Math.hypot(nodes[i][1] - nodes[j][1], nodes[i][2] - nodes[j][2]) > nodes[i][3] + nodes[j][3]);
      }
      h.ids.get('zout').dispatch('click'); h.settleFrames();
    }
    const [, x, y] = circles()[30];
    h.ids.get('c').dispatch('pointermove', {clientX: x, clientY: y});
    const title = h.ids.get('tip-title').textContent;
    assert.match(title, /^第\d+条$/);
    assert.ok(frame().some(call => call[0] === 'fillText' && call[1] === title));
    assert.ok(circles().some(call => call[1] === x && call[2] === y && call[3] >= 8));
    h.ids.get('c').dispatch('pointerleave');
    assert.equal(circles().length, 104);
  }
});

test("citation display and hover preserve layout while exposing real directional edges", async () => {
  const law = {id: 'cn-company', side: 'cn', face: '公司法', n: 4};
  const h = browserFixture(1440, {height: 1000, data: {laws: [law], questions: []}, hash: '#cn-company'});
  const articles = Array.from({length: 4}, (_, i) => ({id: 'cn-company-' + (i + 1), n: i + 1, label: '第' + (i + 1) + '条'}));
  h.requests[0].resolve(response({articles, cites: [['cn-company-1', 'cn-company-2'], ['cn-company-2', 'cn-company-1'], ['cn-company-2', 'cn-company-3'], ['cn-company-3', 'cn-company-4'], ['cn-company-4', 'cn-company-4']]}));
  await flush(); h.settleFrames();
  const frame = () => h.canvasCalls.slice(h.canvasCalls.findLastIndex(call => call[0] === 'clearRect'));
  const positions = () => frame().filter(call => call[0] === 'arc').slice(-4).map(call => call.slice(1, 3));
  const hasCitationInk = () => frame().some(call => call[0] === 'style' && call[1] === 'strokeStyle' && call[2] === '#315c74');
  const hasSelfLoop = () => frame().some(call => call[0] === 'arc' && call[3] === 8 && call[4] > 0);
  const before = positions();
  const toggle = h.ids.get('map-citations');
  assert.equal(toggle.hidden, false);
  assert.match(toggle.textContent, /5/);
  assert.equal(hasCitationInk(), false);
  assert.equal(hasSelfLoop(), false);
  toggle.dispatch('click');
  assert.equal(toggle.getAttribute('aria-pressed'), 'true');
  assert.equal(hasCitationInk(), true);
  assert.equal(hasSelfLoop(), true);
  assert.equal(frame().filter(call => call[0] === 'quadraticCurveTo').length, 2);
  assert.deepEqual(positions(), before);
  assert.match(h.ids.get('legend-note').textContent, /5 条已解析引用/);
  toggle.dispatch('click');
  assert.equal(hasCitationInk(), false);
  assert.deepEqual(positions(), before);
  const articleLabel = frame().find(call => call[0] === 'fillText' && call[1] === '第1条');
  const circle = frame().filter(call => call[0] === 'arc').find(call => call[1] === articleLabel[2] && call[2] > articleLabel[3] && call[2] - articleLabel[3] < 30);
  assert.ok(circle);
  h.ids.get('c').dispatch('pointermove', {clientX: circle[1], clientY: circle[2]});
  assert.equal(hasCitationInk(), true);
  assert.equal(hasSelfLoop(), false);
  assert.equal(frame().filter(call => call[0] === 'quadraticCurveTo').length, 2);
  assert.match(h.ids.get('tip-meta').textContent, /引用其他条文 1 条 · 被引用 1 条/);
  h.ids.get('c').dispatch('pointerleave');
  assert.equal(hasCitationInk(), false);
  assert.deepEqual(positions(), before);
  assert.equal(h.requests.length, 1);
  for (const number of [1, 4]) {
    h.ids.get('map-node-list').children.find(row => row.children[0].textContent.includes('第' + number + '条')).children[0].dispatch('click');
    h.settleFrames();
    assert.equal(h.ids.get('map-citations').hidden, true);
    assert.equal(h.ids.get('tip-open').href, '/p/cn-company-' + number);
    if (number === 1) assert.equal(frame().filter(call => call[0] === 'quadraticCurveTo').length, 2);
    else assert.equal(hasSelfLoop(), true);
    h.ids.get('back').dispatch('click'); h.settleFrames();
  }
});

test("country comparison labels remain visible beside their own collision bounds", () => {
  const sides = ['th', 'cn', 'kr', 'in', 'vn', 'sa', 'mm'];
  const laws = sides.map(side => ({id: side + '-law', side, face: side + '法律', n: 1}));
  const data = {laws, topics: [{key: 'company', title: '公司', position: 0}],
    questions: [{id: 'q1', text: '研究问题', topic: 'company', laws: laws.map(law => law.id)}]};
  for (const width of [390, 1440]) {
    const h = browserFixture(width, {height: 1000, data, hash: '#side/th'});
    const paint = h.canvasCalls.slice(h.canvasCalls.findLastIndex(call => call[0] === 'clearRect'));
    const labels = paint.filter(call => call[0] === 'fillText').map(call => call[1]);
    for (const name of ['中国', '韩国', '印度', '越南', '沙特', '缅甸']) assert.ok(labels.includes(name), width + ': ' + name);
  }
});

test("foreign question partners retain world positions while zooming and panning, including expansion", async () => {
  const h=browserFixture(1440,{hash:'#cn-company/q1'});
  const others=Array.from({length:12},(_,i)=>({id:'us-law-'+(i+1),law:'us-law',n:i+1,label:'条文'+(i+1)}));
  h.requests[0].resolve(response({articles:[{id:'cn-company-1',n:1,label:'第一条'}],others,
    questions:[{id:'q1',arts:['cn-company-1',...others.map(a=>a.id)]}]}));
  await flush();h.settleFrames();
  const positions=()=>h.canvasCalls.slice(h.canvasCalls.findLastIndex(c=>c[0]==='clearRect')).filter(c=>c[0]==='arc').map(c=>c.slice(1,3));
  for(const expand of [false,true]){
    if(expand){h.ids.get('more').dispatch('click');h.settleFrames();assert.equal(h.ids.get('more').hidden,true)}
    const before=positions(),anchor=[920,350];
    h.ids.get('c').dispatch('wheel',{clientX:anchor[0],clientY:anchor[1],deltaY:-100});
    positions().forEach((p,i)=>p.forEach((v,j)=>assert.ok(Math.abs(v-(anchor[j]+(before[i][j]-anchor[j])*1.08))<1e-7)));
    h.ids.get('c').dispatch('wheel',{clientX:anchor[0],clientY:anchor[1],deltaY:100});
    positions().forEach((p,i)=>p.forEach((v,j)=>assert.ok(Math.abs(v-before[i][j])<1e-7)));
    h.ids.get('c').dispatch('pointerdown',{clientX:1400,clientY:20,pointerId:1});
    h.ids.get('c').dispatch('pointermove',{clientX:1430,clientY:60,pointerId:1});
    h.ids.get('c').dispatch('pointerup',{pointerId:1});
    positions().forEach((p,i)=>p.forEach((v,j)=>assert.ok(Math.abs(v-before[i][j]-[30,40][j])<1e-7)));
    const partners=positions().slice(-(expand?12:8));
    assert.equal(new Set(partners.map(p=>p.join(','))).size,expand?12:8);
  }
});

function collectionFixture(count, width = 1440) {
  const laws = Array.from({length: count}, (_, i) => ({id: 'sg-law-' + i, side: 'sg', face: '新加坡法律' + i, n: 1}));
  laws.push({id: 'th-law', side: 'th', face: '泰国法', n: 1});
  const h = browserFixture(width, {data: {laws, questions: []}, hash: '#side/sg'});
  const paint = h.canvasCalls.slice(h.canvasCalls.findLastIndex(c => c[0] === 'clearRect'));
  const dash = paint.findIndex(c => c[0] === 'setLineDash' && c[1].join(',') === '5,5');
  assert.ok(dash > 0);
  const path = paint.slice(paint.findLastIndex((c, i) => i < dash && c[0] === 'beginPath'), dash);
  const lines = path.flatMap(([op, x, y], i) => op === 'lineTo' ? [[...path[i - 1].slice(1), x, y]] : []);
  const circles = paint.filter(c => c[0] === 'arc').map(c => c.slice(1, 4));
  assert.equal(circles.length, count + 1);
  return {h, paint, lines, country: circles.pop(), laws: circles};
}

test("unassociated laws connect only to their jurisdiction in one dashed path", () => {
  const {h, paint, lines} = collectionFixture(16);
  assert.equal(paint.filter(c => c[0] === 'setLineDash' && c[1].join(',') === '5,5').length, 1);
  assert.equal(lines.length, 16 + 2 + 2);
  assert.match(h.ids.get('caption').textContent, /尚未建立问题关联/);
  assert.match(h.ids.get('legend-note').textContent, /不替代问题标注或正文引用/);
  assert.equal(h.requests.length, 0);
});

test("single laws connect directly and single rows drop vertically above each law", () => {
  for (const count of [1, 2, 3, 4]) {
    const {lines, country: [cx, cy, radius], laws} = collectionFixture(count);
    assert.equal(lines.length, count === 1 ? 1 : count + 2);
    assert.deepEqual(lines[0].slice(0, 3), [cx, cy + radius + 3, cx]);
    for (const [x, y, r] of laws) {
      assert.ok(lines.some(([x1, , x2, y2]) => x1 === x && x2 === x && y2 === y - r - 3));
    }
  }
});

test("multi-row collections share centered trunks between column pairs, including partial rows", () => {
  for (const [width, count] of [[1440, 8], [1440, 5], [390, 5]]) {
    const {lines, country: [cx], laws} = collectionFixture(count, width);
    const vertical = lines.filter(([x1, , x2]) => x1 === x2);
    assert.equal(vertical.length, width === 390 ? 1 : 3);
    const columns = [...new Set(laws.map(([x]) => x))].sort((a, b) => a - b);
    for (let i = 0; i < columns.length; i += 2) {
      const pair = laws.filter(([x]) => x === columns[i] || x === columns[i + 1]);
      const mid = (columns[i] + columns[i + 1]) / 2;
      const trunk = vertical.find(([x]) => Math.abs(x - mid) < 1e-6);
      assert.equal(trunk[3], Math.max(...pair.map(([, y]) => y)));
      if (width === 390) assert.equal(trunk[0], cx);
      for (const [x, y, r] of pair) {
        assert.ok(lines.some(([x1, y1, x2, y2]) => x1 === trunk[0] && y1 === y && y2 === y &&
          Math.abs(x2 - (x + Math.sign(mid - x) * (r + 3))) < 1e-6));
      }
    }
  }
});

test("fit includes every focus-boundary corner without enforcing interactive zoom floors", () => {
  const bounds = { minX: -5000, minY: -10000, maxX: 5000, maxY: 10000 };
  for (const viewport of [
    { width: 390, height: 700, padLeft: 16, padRight: 16, padTop: 240, padBottom: 70 },
    { width: 1200, height: 700, padLeft: 264, padRight: 24, padTop: 118, padBottom: 150 },
  ]) {
    const camera = cameraForBounds(bounds, viewport);
    assert.ok(camera.k < 0.08);
    for (const x of [bounds.minX, bounds.maxX]) for (const y of [bounds.minY, bounds.maxY]) {
      const sx = x * camera.k + camera.x, sy = y * camera.k + camera.y;
      assert.ok(sx >= viewport.padLeft - 1e-8 && sx <= viewport.width - viewport.padRight + 1e-8);
      assert.ok(sy >= viewport.padTop - 1e-8 && sy <= viewport.height - viewport.padBottom + 1e-8);
    }
  }
});

test("a tall real graph fits painted circles inside the available narrow-screen area", () => {
  const sides = ["cn", "us", "kr", "jp", "vn", "ru", "de", "au", "my", "br", "id", "in", "th", "sg", "nl", "mx", "sa", "ae", "gb", "ca", "fr", "mm"];
  const laws = sides.map((side) => ({ id: side + "-law", side, face: side, n: 1 }));
  const h = browserFixture(390, { data: { laws, questions: [{ id: "q1", text: "同一问题", laws: laws.map((law) => law.id) }] } });
  const lastPaint = h.canvasCalls.slice(h.canvasCalls.findLastIndex((call) => call[0] === "clearRect"));
  const circles = lastPaint.filter((call) => call[0] === "arc" && call[3] === 14);
  assert.equal(circles.length, sides.length);
  for (const [, x, y, r] of circles) {
    assert.ok(x - r >= 16 && x + r <= 390 - 16);
    assert.ok(y - r >= h.ids.get("map-tools").offsetHeight + 24 && y + r <= 700 - 70);
  }
});

test("overview fits collected and comparison jurisdictions without overlapping country circles", () => {
  const sides = ['cn','kr','vn','in','th','sa','mm','us','jp','ru','de','au','my','br','id','sg','nl','ae','gb','ca','fr'];
  const laws = sides.map(side => ({id: side + '-law', side, face: side, n: 1}));
  const data = {laws, questions: [{id:'q1', text:'同一问题', laws:laws.slice(0,7).map(law=>law.id)}]};
  for (const [width,height] of [[320,640],[390,700],[1440,780]]) {
    const h = browserFixture(width,{height,data});
    h.ids.get('map-reset').dispatch('click'); h.settleFrames();
    const paint = h.canvasCalls.slice(h.canvasCalls.findLastIndex(call=>call[0]==='clearRect'));
    const codes = paint.filter(call=>call[0]==='fillText' && /^[A-Z]{2}$/.test(call[1]));
    assert.equal(codes.length,sides.length);
    const circles = codes.map(([,code,x,y])=>paint.find(call=>call[0]==='arc' && call[1]===x && call[2]===y));
    circles.forEach(([,x,y,r],index)=>{
      assert.ok(x-r>=16 && x+r<=width-16);
      assert.ok(y-r>= (width<=720?h.ids.get('map-tools').offsetHeight+24:118));
      assert.ok(y+r<=height-70);
      circles.slice(index+1).forEach(([,otherX,otherY,otherR])=>assert.ok(Math.hypot(x-otherX,y-otherY)>r+otherR));
    });
  }
});

test("empty graph boots with a finite camera, explicit empty state and usable search", async () => {
  const h = browserFixture(390, { data: { laws: [], questions: [] } });
  assert.equal(h.location.hash, "#all");
  assert.match(h.ids.get("map-message").textContent, /没有可显示.*继续搜索/);
  assert.equal(h.ids.get("map-node-list").children.length, 0);
  h.window.dispatch("resize"); h.settleFrames();
  h.ids.get("zin").dispatch("click");
  h.query("目录");
  assert.equal(h.requests.length, 1);
  h.requests[0].resolve(response(pack([]))); await flush();
  h.settleFrames();
  assert.match(h.ids.get("map-search-status").textContent, /未找到可用结果/);
});

test("malformed percent-encoded hashes fall back to all with notice and allow continued search", async () => {
  for (const hash of ["#%", "#%E0%A4%A", "#%FF", "#side/%ZZ"]) {
    const h = browserFixture(390, { hash });
    assert.equal(h.location.hash, "#all");
    assert.match(h.ids.get("map-message").textContent, /编码无效.*继续搜索/);
    assert.equal(h.requests.length, 0);
    h.query("仍能搜索");
    h.requests[0].resolve(response(pack([]))); await flush(); h.settleFrames();
    assert.match(h.ids.get("map-search-status").textContent, /未找到可用结果/);
    assert.equal(h.input.value, "仍能搜索");
  }
});

test("unrecognized hash targets report fallback instead of silently dropping parts", async () => {
  for (const hash of ["#unknown", "#side/unknown", "#side/cn/extra", "#cn-company/unknown", "#cn-company/", "#cn-company/q1/extra", "#cn-company-1/q1"]) {
    const h = browserFixture(390, { hash });
    assert.equal(h.location.hash, "#all");
    assert.match(h.ids.get("map-message").textContent, /无法对应.*继续搜索/);
    assert.equal(h.requests.length, 0);
    h.query("继续查找");
    h.requests[0].resolve(response(pack([]))); await flush(); h.settleFrames();
    assert.equal(h.input.value, "继续查找");
  }
});

test("same-page hash navigation loads laws and ignores superseded lazy responses", async () => {
  const h = browserFixture(1200);
  h.location.hash = "#cn-company";
  h.window.dispatch("hashchange");
  assert.equal(h.requests[0].url, "/map/law/cn-company");
  h.location.hash = "#side/us";
  h.window.dispatch("hashchange");
  h.requests[0].resolve(response({ articles: [{ id: "cn-company-1", n: 1, label: "第一条" }] }));
  await flush(); h.settleFrames();
  assert.equal(h.location.hash, "#side/us");
  assert.equal(h.ids.get("map-scope").hidden, true);
  h.location.hash = "#cn-company";
  h.window.dispatch("hashchange");
  h.settleFrames();
  assert.equal(h.requests.length, 1);
  assert.equal(h.ids.get("map-scope").hidden, false);
  assert.equal(h.ids.get("count").textContent, "节点 3 · 全部显示");
  h.location.hash = "#%";
  h.window.dispatch("hashchange"); h.settleFrames();
  assert.equal(h.location.hash, "#all");
  assert.match(h.ids.get("map-message").textContent, /编码无效/);
});

test("country circle inner edges hit the actual painted radius and open safe realm links", () => {
  for (const width of [390, 1200]) {
    const options = width === 390 ? { data: {
      laws: [{ id: "cn-company", side: "cn", face: "公司法", n: 1 }, { id: "us-law", side: "us", face: "美国法", n: 1 }],
      questions: [{ id: "q1", text: "同一问题", laws: ["cn-company", "us-law"] }],
    } } : {};
    const h = browserFixture(width, options);
    const lastPaint = h.canvasCalls.slice(h.canvasCalls.findLastIndex((call) => call[0] === "clearRect"));
    const circle = lastPaint.find((call) => call[0] === "arc");
    const [, x, y, radius] = circle;
    assert.ok(radius >= (width === 390 ? 14 : 22) && radius <= 30);
    h.ids.get("c").dispatch("pointermove", { clientX: x + radius - 0.5, clientY: y });
    assert.equal(h.ids.get("tip").hidden, false);
    assert.equal(h.ids.get("tip-open").href, "/realm/cn");
    assert.equal(h.ids.get("tip-open").textContent, "进入该法域");
    assert.equal(h.ids.get("map-node-list").children[0].children[1].href, "/realm/cn");
    h.ids.get("c").dispatch("pointerdown", { clientX: x + radius - 0.5, clientY: y, pointerId: 1 });
    h.ids.get("c").dispatch("pointerup", { pointerId: 1 });
    h.settleFrames();
    assert.equal(h.location.hash, "#side/cn");
  }
});

test("satellite country cards and node-list readers keep their realm routes", () => {
  const h = browserFixture(390, { data: {
    laws: [{ id: "cn-company", side: "cn", face: "公司法", n: 1 }, { id: "us-law", side: "us", face: "美国法", n: 1 }],
    questions: [{ id: "q1", text: "同一问题", laws: ["cn-company", "us-law"] }],
  } });
  h.ids.get("map-node-list").children[0].children[0].dispatch("click"); h.settleFrames();
  const satellite = h.ids.get("map-node-list").children.find((row) => row.children[0].textContent === "法域 · 美国");
  assert.ok(satellite);
  assert.equal(satellite.children[1].href, "/realm/us");
  satellite.children[0].dispatch("click"); h.settleFrames();
  assert.equal(h.location.hash, "#side/us");
  assert.equal(h.ids.get("tip-open").href, "/realm/us");
  assert.equal(h.ids.get("tip-open").textContent, "进入该法域");
});

test("back is in a separate visible static tool row and remains focusable on narrow screens", () => {
  for (const width of [320, 390, 1200]) {
    const h = browserFixture(width);
    const back = h.ids.get("back"), nav = h.ids.get("map-tool-nav"), tools = h.ids.get("map-tools");
    assert.equal(back.parentNode, nav);
    assert.equal(nav.parentNode, tools);
    assert.equal(tools.firstChild, nav);
    assert.equal(back.style.position, "static");
    assert.equal(back.hidden, true);
    h.ids.get("map-node-list").children[0].children[0].dispatch("click"); h.settleFrames();
    assert.equal(back.hidden, false);
    assert.equal(h.ids.get("back-label").textContent, "返回总览");
    h.ids.get("map-nodes").open = true;
    h.ids.get("map-nodes").dispatch("toggle"); h.settleFrames();
    assert.ok(back.offsetHeight >= 44);
    back.focus(); assert.equal(h.document.activeElement, back);
    back.dispatch("click"); h.settleFrames();
    assert.equal(h.location.hash, "#all");
  }
});

test("all three detail toggles coalesce into one size-aware refit without redraw loops", () => {
  const h = browserFixture();
  const tools = h.ids.get("map-tools");
  const before = h.canvasCalls.filter((call) => call[0] === "arc").at(-3);
  assert.ok(Number.isFinite(tools.offsetHeight) && tools.offsetHeight > 0);
  tools._offsetHeight = 400;
  for (const id of ["map-controls", "map-notes", "map-nodes"]) {
    const details = h.ids.get(id);
    assert.equal(details.listeners.get("toggle").length, 1);
    details.open = true; details.dispatch("toggle");
  }
  assert.equal(h.frames.size, 1);
  h.canvasCalls.length = 0; h.frame();
  const circle = h.canvasCalls.find((call) => call[0] === "arc");
  assert.notEqual(circle[2], before[2]);
  assert.ok(circle[2] - circle[3] >= tools.offsetHeight + 24);
  assert.ok(circle[2] + circle[3] <= 700 - 70);
  assert.equal(h.frames.size, 0);
  tools._offsetHeight = 130;
  h.ids.get("map-nodes").open = false;
  h.ids.get("map-nodes").dispatch("toggle"); h.settleFrames();
  assert.equal(h.frames.size, 0);
});

test("isolated article activation invalidates delayed law, question and search-article successes and failures", async () => {
  for (const kind of ["law", "question", "article"]) for (const failed of [false, true]) {
    const h = browserFixture(390, { hash: "#us-law" });
    h.requests[0].resolve(response({ articles: [{ id: "us-law-1", n: 1, label: "孤立条文" }] }));
    await flush(); h.settleFrames();
    const item = kind === "question" ? { id: "q1", type: "q", title: "关联问题", url: "/q/q1" }
      : kind === "law" ? { id: "cn-company", type: "law", title: "公司法", url: "/law/cn-company" } : hit();
    h.query("新目标"); h.requests[1].resolve(response(pack([item]))); await flush();
    h.ids.get("suggest").children[0].dispatch("click");
    assert.equal(h.requests[2].url, "/map/law/cn-company");
    const isolated = h.ids.get("map-node-list").children.find((row) => row.children[0].textContent.includes("孤立条文"));
    isolated.children[0].dispatch("click");
    const message = h.ids.get("map-message").textContent;
    assert.match(message, /没有此条文的引用或问题关联/);
    assert.equal(h.ids.get("tip-open").href, "/p/us-law-1");
    assert.equal(h.ids.get("count").textContent, "节点 2 · 全部显示");
    if (failed) h.requests[2].reject(new Error("late failure"));
    else h.requests[2].resolve(response({ articles: [{ id: "cn-company-1", n: 1, label: "第一条" }], questions: [{ id: "q1", arts: ["cn-company-1"] }] }));
    await flush(); h.settleFrames();
    assert.equal(h.location.hash, "#us-law", kind + ": stale view must not win");
    assert.equal(h.ids.get("tip-title").textContent, "孤立条文");
    assert.equal(h.ids.get("map-message").textContent, message);
    assert.equal(h.location.href, "");
    // The token guard must still allow a fresh activation after cancellation.
    h.query("重选"); h.requests[3].resolve(response(pack([item]))); await flush();
    h.ids.get("suggest").children[0].dispatch("click");
    if (failed) h.requests[4].resolve(response({ articles: [{ id: "cn-company-1", n: 1, label: "第一条" }], questions: [{ id: "q1", arts: ["cn-company-1"] }] }));
    await flush(); h.settleFrames();
    assert.equal(h.location.hash, kind === "law" ? "#cn-company" : kind === "question" ? "#cn-company/q1" : "#cn-company-1");
  }
});

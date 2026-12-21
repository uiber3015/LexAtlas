(function (root) {
  "use strict";

  const SCHEMA_VERSION = 1;
  const STORAGE_KEY = "law-graph.research";
  // Sizes are UTF-16 code units, matching localStorage/JSON string accounting.
  const LIMITS = Object.freeze({ items: 100, quote: 200000, entry: 240000, storage: 1000000, contexts: 20, context: 64000, contextCollection: 160000, contextNodes: 4000, contextArray: 200 });
  const CONTEXT_DISCLAIMER = "未经复核的本地快照（unreviewed local snapshot）。原问题、研究条件及材料计数仅保留页面原值，不是已核验的法律适用范围或结论；context unknown 表示未记录上下文，不推断任务、法域或覆盖。";
  const CONTEXT_FIELDS = ["snapshot_kind", "original_question", "company_type", "research_date", "explicit_scope", "scope", "outcome", "message", "gaps", "material_coverage", "scope_coverage", "overviews"];
  const DISCLAIMER = "研究草稿；资料版本未知；非法律意见。加入或导出不会改变原记录审核状态。本清单是页面证据的本地快照，未重新核验原文、哈希、时效、适用条件或完整性，请交主管或当地专业人员复核。";
  const FIELDS = ["id", "question_id", "provision_id", "jurisdiction", "title", "quote", "start", "end", "status", "status_label", "source_url", "in_force_label", "limitation", "body_sha256"];
  const ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
  const STATUS_LABELS = Object.freeze({ draft: "待审核", accepted: "已审定（原记录标记，未重新核验）", rejected: "已排除", unknown: "状态未知", source: "原文资料（不代表解释已审定）", original: "原文资料（不代表解释已审定）" });
  const own = (object, key) => Object.prototype.hasOwnProperty.call(object, key);
  const record = value => value !== null && typeof value === "object" && !Array.isArray(value);

  function fail(message) { throw new Error(message); }
  function text(value, field, max, required) {
    if (typeof value !== "string" || value.length > max || (required && !value.trim())) fail(field + "为空、类型错误或超长。");
    if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value)) fail(field + "含非法控制字符。");
    // Reject lone surrogates without normalizing or replacing any text.
    for (let i = 0; i < value.length; i++) {
      const code = value.charCodeAt(i);
      if (code >= 0xd800 && code <= 0xdbff) {
        const next = value.charCodeAt(++i);
        if (!(next >= 0xdc00 && next <= 0xdfff)) fail(field + "含损坏的 Unicode 字符。");
      } else if (code >= 0xdc00 && code <= 0xdfff) fail(field + "含损坏的 Unicode 字符。");
    }
    return value;
  }

  function sourceURL(value, provisionId, start, end, origin) {
    text(value, "source_url", 2048, true);
    if (/[\s\\]/u.test(value) || /%0[0-9a-f]|%1[0-9a-f]|%7f/i.test(value)) fail("来源链接含空白或控制字符。");
    if (!(value.startsWith("/p/") || /^https?:\/\/[^/]+\/p\//i.test(value))) fail("来源必须是本站 /p/ 原文链接。");
    let url;
    let base;
    try { base = new URL(origin); url = new URL(value, base.origin); } catch (_) { fail("来源链接无效。"); }
    if (!/^https?:$/.test(base.protocol) || !/^https?:$/.test(url.protocol) || url.origin !== base.origin || url.username || url.password) fail("来源必须使用本站 HTTP(S)，不可含账户信息。");
    const rawPath = value.replace(/^https?:\/\/[^/]+/i, "").split(/[?#]/, 1)[0];
    if (url.pathname !== "/p/" + provisionId || rawPath !== "/p/" + provisionId) fail("来源条文与 provision_id 不一致，或路径未经规范化。");
    if (url.hash && url.hash !== "#quote") fail("来源锚点无效。");
    for (const [key, number] of url.searchParams) {
      if ((key !== "start" && key !== "end") || url.searchParams.getAll(key).length !== 1 || !/^(0|[1-9]\d*)$/.test(number) || Number(number) !== (key === "start" ? start : end)) fail("来源链接仅允许与证据一致的 start/end 参数。");
    }
    if (url.searchParams.has("start") !== url.searchParams.has("end")) fail("来源链接须同时提供 start/end。");
    return url;
  }

  function contextJSON(value, depth = 0, budget = { nodes: 0 }) {
    if (++budget.nodes > LIMITS.contextNodes || depth > 12) fail("研究上下文结构超限。");
    if (value === null || typeof value === "boolean") return value;
    if (typeof value === "string") return text(value, "研究上下文", LIMITS.context, false);
    if (typeof value === "number") {
      if (!Number.isSafeInteger(value) || value < 0) fail("研究上下文计数或坐标无效。");
      return value;
    }
    if (Array.isArray(value)) {
      if (value.length > LIMITS.contextArray) fail("研究上下文数组超限。");
      return Object.freeze(value.map(item => contextJSON(item, depth + 1, budget)));
    }
    if (!record(value) || Object.keys(value).length > 40) fail("研究上下文对象无效。");
    const out = {};
    for (const key of Object.keys(value).sort()) {
      text(key, "研究上下文字段", 128, true);
      if (["__proto__", "constructor", "prototype"].includes(key)) fail("研究上下文字段无效。");
      if (key.endsWith("_count") && value[key] !== null && (!Number.isSafeInteger(value[key]) || value[key] < 0)) fail("研究上下文材料计数无效。");
      out[key] = contextJSON(value[key], depth + 1, budget);
    }
    return Object.freeze(out);
  }
  function validateContext(value) {
    if (!record(value) || Object.keys(value).length !== CONTEXT_FIELDS.length || !CONTEXT_FIELDS.every(key => own(value, key))) fail("研究上下文字段不完整或含未知字段。");
    if (!["search_results", "incomplete"].includes(value.snapshot_kind)) fail("研究上下文快照类型无效。");
    for (const key of ["original_question", "company_type", "research_date", "outcome", "message"]) {
      if (value[key] !== null) text(value[key], key, LIMITS.context, false);
    }
    if (!record(value.explicit_scope) || Object.keys(value.explicit_scope).some(key => !["a", "b", "jurisdiction"].includes(key))) fail("显式研究范围无效。");
    for (const key of Object.keys(value.explicit_scope)) text(value.explicit_scope[key], key, LIMITS.context, false);
    for (const key of ["scope", "material_coverage"]) if (value[key] !== null && !record(value[key])) fail(key + "须为对象或 null（未知）。");
    for (const key of ["gaps", "scope_coverage", "overviews"]) if (value[key] !== null && (!Array.isArray(value[key]) || value[key].some(item => !record(item)))) fail(key + "须为对象数组或 null（未知）。");
    if (value.scope !== null) {
      for (const key of ["requested", "resolved", "unsupported", "excluded"]) {
        if (own(value.scope, key) && (!Array.isArray(value.scope[key]) || value.scope[key].some(item => typeof item !== "string"))) fail("范围须为字符串数组。");
      }
      if (own(value.scope, "conflicts") && (!Array.isArray(value.scope.conflicts) || value.scope.conflicts.some(item => !record(item)))) fail("范围冲突须为对象数组。");
    }
    for (const overview of value.overviews || []) {
      if (!Array.isArray(overview.dimensions) || overview.dimensions.some(dimension => !record(dimension) || !Array.isArray(dimension.coverage) || dimension.coverage.some(item => !record(item)))) fail("维度材料覆盖结构无效。");
    }
    if (value.snapshot_kind === "incomplete" && ["scope", "outcome", "message", "gaps", "material_coverage", "scope_coverage", "overviews"].some(key => value[key] !== null)) fail("不完整快照不能声称已知检索覆盖。");
    const context = contextJSON(value);
    if (JSON.stringify(context).length > LIMITS.context) fail("单个研究上下文超过大小上限。");
    return context;
  }
  function validateContexts(values) {
    if (!Array.isArray(values) || values.length > LIMITS.contexts) fail("研究上下文集合无效或超限。");
    const contexts = [], seen = new Set();
    for (const value of values) {
      const context = validateContext(value), key = JSON.stringify(context);
      if (!seen.has(key)) { contexts.push(context); seen.add(key); }
    }
    if (JSON.stringify(contexts).length > LIMITS.contextCollection) fail("研究上下文集合超过大小上限。");
    return Object.freeze(contexts);
  }
  function parseContext(raw) {
    if (typeof raw !== "string" || raw.length > LIMITS.context) fail("研究上下文 JSON 缺失或超长。");
    let value;
    try { value = JSON.parse(raw); } catch (_) { fail("研究上下文 JSON 无法读取。"); }
    return validateContext(value);
  }

  function validateEvidence(value, origin) {
    if (!record(value) || !FIELDS.every(key => own(value, key)) || Object.keys(value).some(key => !FIELDS.includes(key) && key !== "research_contexts")) fail("证据字段不完整或含未知字段。");
    const item = {};
    for (const field of FIELDS) item[field] = value[field];
    text(item.id, "id", 420, true);
    text(item.provision_id, "provision_id", 128, true);
    if (!ID.test(item.provision_id)) fail("条文 ID 无效。");
    if (item.question_id !== null && !(typeof item.question_id === "string" && ID.test(item.question_id))) fail("question_id 须为有效 ID 或 null。");
    text(item.jurisdiction, "jurisdiction", 64, true);
    text(item.title, "title", 2000, true);
    text(item.quote, "quote", LIMITS.quote, true);
    if (!Number.isSafeInteger(item.start) || !Number.isSafeInteger(item.end) || item.start < 0 || item.end <= item.start || item.end - item.start !== Array.from(item.quote).length) fail("引文坐标须为 Unicode 码点的非负半开区间，长度须与引文一致。");
    if (item.id.startsWith("finding:")) {
      if (!ID.test(item.id.slice(8)) || item.question_id === null) fail("finding 须有有效 ID 和 question_id。");
    } else if (item.id !== "provision:" + item.provision_id + ":" + item.start + ":" + item.end) fail("证据 ID 与条文坐标不一致。");
    if (item.status !== null && !(typeof item.status === "string" && own(STATUS_LABELS, item.status))) fail("审核状态无效。");
    if (item.status_label !== null) text(item.status_label, "status_label", 200, false);
    text(item.in_force_label, "in_force_label", 2000, false);
    text(item.limitation, "limitation", 8000, false);
    if (item.body_sha256 !== null && !(typeof item.body_sha256 === "string" && (item.body_sha256 === "" || /^[a-f0-9]{64}$/i.test(item.body_sha256)))) fail("body_sha256 须为 64 位十六进制或空值（未知）。");
    sourceURL(item.source_url, item.provision_id, item.start, item.end, origin);
    if (own(value, "research_contexts")) item.research_contexts = validateContexts(value.research_contexts);
    if (JSON.stringify(item).length > LIMITS.entry) fail("单条证据超过大小上限。");
    return Object.freeze(item);
  }

  function parseEvidence(raw, origin) {
    if (typeof raw !== "string" || raw.length > LIMITS.entry) fail("证据 JSON 缺失或超长。");
    let value;
    try { value = JSON.parse(raw); } catch (_) { fail("证据 JSON 无法读取。"); }
    return validateEvidence(value, origin);
  }

  function serialize(items) {
    if (items.length > LIMITS.items) fail("最多保存 " + LIMITS.items + " 条证据。");
    const raw = JSON.stringify({ schema_version: SCHEMA_VERSION, items });
    if (raw.length > LIMITS.storage) fail("资料夹超过本地大小上限（" + LIMITS.storage + " 个 UTF-16 单元）。请先导出，再移除部分证据。");
    return raw;
  }

  function parseStorage(raw, origin) {
    const problem = (kind, message, recoverable = []) => ({ items: [], problem: { kind, message }, recoverable });
    if (raw === null) return { items: [], problem: null, recoverable: [] };
    if (typeof raw !== "string" || raw.length > LIMITS.storage) return problem("corrupt", "本地证据数据超长或类型错误，已暂停修改。请选择重新读取或确认清空。");
    let value;
    try { value = JSON.parse(raw); } catch (_) { return problem("corrupt", "本地证据 JSON 损坏，已暂停修改；不会自动覆盖。请选择重新读取或确认清空。"); }
    if (!record(value) || !own(value, "schema_version")) return problem("corrupt", "本地证据缺少 schema 版本，已暂停修改。");
    if (value.schema_version !== SCHEMA_VERSION) return problem("version", "本地证据 schema 版本不受支持，未迁移或覆盖。可重新读取；确认清空前请保留原数据。");
    if (Object.keys(value).length !== 2 || !own(value, "items") || !Array.isArray(value.items) || value.items.length > LIMITS.items) return problem("corrupt", "本地清单结构错误或条数超限，已暂停修改。");
    const valid = [];
    const seen = new Map();
    let invalid = 0;
    for (const input of value.items) {
      try {
        const item = validateEvidence(input, origin);
        if (seen.has(item.id)) {
          const index = seen.get(item.id);
          valid[index] = mergeEvidence(valid[index], item);
        } else {
          seen.set(item.id, valid.length);
          valid.push(item);
        }
      } catch (_) { invalid++; }
    }
    if (invalid) return problem("corrupt", "发现 " + invalid + " 条无效或重复证据，已暂停修改。可恢复 " + valid.length + " 条有效证据（放弃无效条目），或确认清空。", valid);
    return { items: valid, problem: null, recoverable: [] };
  }

  function mergeEvidence(first, incoming) {
    // Retain the first quote, coordinates, status and all evidence metadata.
    const before = first.research_contexts || [];
    const contexts = before.slice();
    const seen = new Set(before.map(context => JSON.stringify(context)));
    for (const context of incoming.research_contexts || []) {
      const key = JSON.stringify(context);
      if (!seen.has(key)) { contexts.push(context); seen.add(key); }
    }
    if (contexts.length === before.length) return first;
    const next = Object.freeze({ ...first, research_contexts: validateContexts(contexts) });
    if (JSON.stringify(next).length > LIMITS.entry) fail("合并研究上下文后单条证据超过大小上限。");
    return next;
  }
  function apply(items, operation) {
    if (operation.type === "clear") return [];
    if (operation.type === "remove") return items.filter(item => item.id !== operation.id);
    const index = items.findIndex(item => item.id === operation.item.id);
    if (index < 0) return items.concat(operation.item);
    const next = items.slice();
    next[index] = mergeEvidence(items[index], operation.item);
    return next;
  }

  function replay(items, operation) {
    if (operation.type !== "add") return apply(items, operation);
    const index = items.findIndex(item => item.id === operation.item.id);
    if (index < 0) return apply(items, operation);
    // Rebase remote contexts while retaining the first local evidence snapshot.
    const base = { ...operation.item };
    if (own(items[index], "research_contexts")) base.research_contexts = items[index].research_contexts;
    else delete base.research_contexts;
    const next = items.slice();
    next[index] = mergeEvidence(Object.freeze(base), operation.item);
    return next;
  }

  // Synchronous kernel; browser writers must use createCoordinatedStore.
  function createStore(getStorage, origin) {
    let items = [];
    let pending = [];
    let problem = null;
    let recoverable = [];
    let unavailable = false;
    let resetAuthorized = false;
    let warning = "";
    let lastReadRaw = null;
    function rawBackup() { return { raw: lastReadRaw, readable: !unavailable }; }
    function snapshot() { return { items: items.slice(), problem, recoverable: recoverable.slice(), unsaved: pending.length > 0 || resetAuthorized, warning }; }
    function refresh() {
      const wasUnavailable = unavailable;
      const previousRaw = lastReadRaw;
      let raw;
      try { raw = getStorage().getItem(STORAGE_KEY); lastReadRaw = raw; unavailable = false; }
      catch (_) { unavailable = true; warning = "无法读取浏览器存储。本页选择仅临时保留，离开前请导出；可重试保存。"; return snapshot(); }
      const parsed = parseStorage(raw, origin);
      if (resetAuthorized) {
        if (raw !== previousRaw) {
          problem = parsed.problem || { kind: "conflict", message: "保存失败后其他页面更新了清单，未覆盖新数据。请先导出本页临时清单，再恢复浏览器中的当前有效清单，或重新确认清空。" };
          recoverable = parsed.problem ? parsed.recoverable : parsed.items;
        }
        return snapshot();
      }
      problem = parsed.problem;
      recoverable = parsed.recoverable;
      if (problem) return snapshot();
      let merged;
      try { merged = pending.reduce(replay, parsed.items); serialize(merged); }
      catch (_) {
        problem = { kind: "conflict", message: "其他页面更新与本页未保存操作合并后超限。已保留本页清单；请先导出，再恢复浏览器中的有效清单（会放弃本页未保存操作）。" };
        recoverable = parsed.items;
        return snapshot();
      }
      items = merged;
      warning = pending.length ? (!wasUnavailable && warning ? warning : "有未写入浏览器的选择。本页临时保留，请重试保存或离开前导出。") : "";
      return snapshot();
    }
    function save() {
      if (unavailable && !resetAuthorized) return false;
      try {
        getStorage().setItem(STORAGE_KEY, serialize(items));
        pending = [];
        resetAuthorized = false;
        unavailable = false;
        problem = null;
        recoverable = [];
        warning = "";
        return true;
      } catch (error) {
        warning = error && error.code === "coordination_unavailable" ? error.message : "浏览器存储写入失败（可能已禁用或空间不足）。本页临时保留选择，离开前请导出，或重试保存。";
        return false;
      }
    }
    function mutate(operation) {
      refresh();
      if (problem) return { ok: false, message: problem.message };
      let next;
      try { next = apply(items, operation); serialize(next); } catch (error) { return { ok: false, message: error.message }; }
      if (operation.type === "add" && next.length === items.length && next.every((item, index) => item === items[index])) return { ok: true, duplicate: true, saved: pending.length === 0 && !unavailable };
      const contextAdded = operation.type === "add" && next.length === items.length;
      items = next;
      pending.push(operation.type === "add" ? { type: "add", item: next.find(item => item.id === operation.item.id) } : operation);
      return { ok: true, contextAdded, saved: save() };
    }
    function replace(next) {
      items = next.slice();
      pending = [];
      resetAuthorized = true; // Explicit recovery/clear can replace corrupt data.
      problem = null;
      recoverable = [];
      return { ok: true, saved: save() };
    }
    refresh();
    return {
      snapshot, refresh, rawBackup,
      add(value) {
        try { return mutate({ type: "add", item: validateEvidence(value, origin) }); }
        catch (error) { return { ok: false, message: error.message }; }
      },
      remove(id) { return mutate({ type: "remove", id }); },
      clear() { refresh(); return replace([]); },
      recover() {
        refresh(); // Recovery must use the current data, inside the writer's lock.
        if (!problem || (!recoverable.length && problem.kind !== "conflict")) return { ok: false, message: "没有可恢复的有效清单。" };
        return replace(recoverable);
      },
      retry() { refresh(); return problem ? { ok: false, message: problem.message } : { ok: true, saved: save() }; }
    };
  }

  function createCoordinatedStore(getStorage, origin, locks) {
    const coordinated = Boolean(locks && typeof locks.request === "function");
    const readonlyWarning = "不能协调多页面保存，本页临时保留，请导出。此浏览器环境未提供 Web Locks（需安全上下文）。";
    const readonly = {
      getItem(key) { return getStorage().getItem(key); },
      setItem() {
        const error = new Error(readonlyWarning);
        error.code = "coordination_unavailable";
        throw error;
      }
    };
    const core = createStore(coordinated ? getStorage : () => readonly, origin);
    let coordinationWarning = "";
    function snapshot() {
      const state = core.snapshot();
      return coordinationWarning ? { ...state, warning: coordinationWarning } : state;
    }
    const store = { snapshot, rawBackup: core.rawBackup, refresh() { core.refresh(); return snapshot(); } };
    for (const method of ["add", "remove", "clear", "recover", "retry"]) {
      store[method] = async (...args) => {
        try {
          const result = coordinated
            ? await locks.request(STORAGE_KEY + ".write", { mode: "exclusive" }, () => core[method](...args))
            : core[method](...args); // Read-only adapter retains exportable pending operations.
          coordinationWarning = !coordinated && result.ok && !result.saved ? readonlyWarning : "";
          return result;
        } catch (error) {
          coordinationWarning = "不能协调多页面保存：锁申请失败，共享存储未修改。请重试；本页已有临时选择可导出。";
          return { ok: false, saved: false, message: coordinationWarning };
        }
      };
    }
    return store;
  }

  function sourceLink(item, origin) {
    const url = sourceURL(item.source_url, item.provision_id, item.start, item.end, origin);
    url.searchParams.set("start", String(item.start));
    url.searchParams.set("end", String(item.end));
    return url.pathname + url.search + url.hash;
  }
  function statusText(item) { return item.status === null ? "状态未知" : STATUS_LABELS[item.status]; }
  function markdownText(value) {
    return String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/[\\`*_{}\[\]()#!|~+\-.]/g, "\\$&").replace(/\r?\n/g, " / ");
  }
  function quoteFence(value) {
    const runs = value.match(/`+/g) || [];
    const length = runs.reduce((max, run) => Math.max(max, run.length + 1), 3);
    return "`".repeat(length);
  }
  function hasNewContexts(first, incoming) {
    const known = new Set((first.research_contexts || []).map(context => JSON.stringify(context)));
    return (incoming.research_contexts || []).some(context => !known.has(JSON.stringify(context)));
  }
  function researchTasks(items) {
    const tasks = [], keys = new Map(), unknown = [];
    for (const item of items) {
      if (!(item.research_contexts || []).length) unknown.push(item.id);
      for (const context of item.research_contexts || []) {
        const key = JSON.stringify(context);
        if (!keys.has(key)) {
          keys.set(key, tasks.length);
          tasks.push({ task_id: "task:" + (tasks.length + 1), research_context: context, evidence_ids: [] });
        }
        tasks[keys.get(key)].evidence_ids.push(item.id);
      }
    }
    return { tasks, context_unknown_evidence_ids: unknown };
  }
  function contextPairs(context, english = false) {
    const label = (zh, en) => english ? en : zh;
    const unknown = label("未知（未记录；不推断覆盖）", "Unknown (not recorded)");
    const json = value => value === null ? unknown : JSON.stringify(value);
    const scope = context.scope;
    return [
      [label("原始完整问题", "Original question"), context.original_question || label("context unknown（原问题未记录）", "Original question not recorded")],
      [label("公司类型（未经复核）", "Company type (unverified)"), context.company_type || label("未知（未提供）", "Not provided")],
      [label("查明日期（不验证历史效力）", "Research date (does not verify historical validity)"), context.research_date || label("未知（未提供）", "Not provided")],
      [label("快照完整性", "Snapshot completeness"), context.snapshot_kind === "incomplete" ? label("不完整；检索结果及材料覆盖未知", "Incomplete; search results and coverage unknown") : label("页面检索结果；不表示法律任务完成", "Recorded search results; legal research remains unverified")],
      [label("显式筛选（原值，空值保留）", "Explicit filters (as recorded)"), json(context.explicit_scope)],
      ...["requested", "resolved", "unsupported", "excluded", "conflicts"].map((key, index) => [label(["请求范围", "识别范围", "未支持范围", "排除范围", "范围冲突"][index], ["Requested scope", "Recognized scope", "Unsupported scope", "Excluded scope", "Scope conflicts"][index]), scope && own(scope, key) ? json(scope[key]) : unknown]),
      [label("范围记录（完整原值）", "Full scope record"), json(scope)],
      [label("检索结果状态（非法律结论）", "Search outcome (not a legal conclusion)"), context.outcome === null ? unknown : context.outcome],
      [label("页面检索说明", "Recorded search message"), context.message === null ? unknown : context.message],
      [label("待补材料 / 缺口", "Outstanding materials and gaps"), json(context.gaps)],
      [label("完整检索材料计数（非任务完成）", "Full search material counts"), json(context.material_coverage)],
      [label("逐法域库内存储覆盖（非法律适用性）", "Collection coverage by jurisdiction (not legal applicability)"), json(context.scope_coverage)],
      [label("研究维度 / 材料计数 / 缺口（完整页面原值）", "Research issues, counts, and gaps (as recorded)"), json(context.overviews)]
    ];
  }
  function exportResearch(inputs, format, origin, date = new Date()) {
    const items = inputs.map(item => validateEvidence(item, origin));
    if (new Set(items.map(item => item.id)).size !== items.length) fail("导出清单含重复 ID。");
    serialize(items);
    const created = date.toISOString();
    const taskData = researchTasks(items);
    if (format === "json") return JSON.stringify({ schema_version: SCHEMA_VERSION, export_kind: "research_draft", generated_at: created, source_origin: new URL(origin).origin, version_status: "unknown", record_status_revalidated: false, research_context_revalidated: false, offset_unit: "unicode_code_point", offset_interval: "[start,end)", disclaimer: DISCLAIMER, research_context_disclaimer: CONTEXT_DISCLAIMER, ...taskData, items }, null, 2);
    if (format !== "markdown") fail("不支持此导出格式。");
    const lines = ["# 资料夹 · 证据清单（草稿）", "", DISCLAIMER, "", CONTEXT_DISCLAIMER, "", "导出时间：" + created, "来源站点：" + markdownText(new URL(origin).origin), "坐标：Unicode 码点，零基、左闭右开 [start,end)（end 不含）；哈希只保留原值，未重新计算或认证。", "证据数：" + items.length, "", "## 原始研究任务（未经复核）", ""];
    taskData.tasks.forEach(task => {
      lines.push("### " + task.task_id, "", "- 关联证据 ID：" + task.evidence_ids.map(markdownText).join("；"));
      contextPairs(task.research_context).forEach(([label, value]) => lines.push("- " + label + "：" + markdownText(value)));
      lines.push("");
    });
    if (taskData.context_unknown_evidence_ids.length) lines.push("- context unknown（研究上下文未知；不推断原任务）：" + taskData.context_unknown_evidence_ids.map(markdownText).join("；"), "");
    items.forEach((item, index) => {
      const fence = quoteFence(item.quote);
      const taskIds = taskData.tasks.filter(task => task.evidence_ids.includes(item.id)).map(task => task.task_id);
      lines.push("## " + (index + 1) + ". " + markdownText(item.title), "", "- 证据 ID：" + markdownText(item.id), "- 原始研究任务关联：" + (taskIds.join("；") || "context unknown（上下文未知）"), "- 问题 ID：" + markdownText(item.question_id === null ? "未关联" : item.question_id), "- 条文 ID：" + markdownText(item.provision_id), "- 法域：" + markdownText(item.jurisdiction), "- 原记录审核状态：" + markdownText(item.status === null ? "unknown" : item.status) + "；" + markdownText(statusText(item)), "- 页面状态标签（原值）：" + markdownText(item.status_label || "未知"), "- 资料版本：未知；须回源确认所问日期适用性", "- 原有效性标签（未经复核）：" + markdownText(item.in_force_label || "未知"), "- 已知限制：" + markdownText(item.limitation || "未提供；不代表没有限制"), "- 原文坐标：start=" + item.start + ", end=" + item.end + "（Unicode 码点）", "- 正文 SHA-256（原值，未验证）：" + markdownText(item.body_sha256 || "未知"), "- [查看原文及定位](" + new URL(sourceLink(item, origin), origin).href + ")", "- 来源 URL（原值）：" + markdownText(item.source_url), "", "### 原文引文", "", fence + "text", item.quote, fence, "");
    });
    lines.push("## 待复核", "", "- 核查官方来源、版本与所问日期。", "- 核查原文上下文、公司类型、适用条件、例外及材料缺口。", "- 记录专业复核人、时间与修改意见；本清单尚未完成这些复核。", "");
    return lines.join("\n");
  }

  function initBrowser(window) {
    const document = window.document;
    const english = document.documentElement?.lang === "en";
    const label = (zh, en) => english ? en : zh;
    const uiPath = path => english ? "/en" + path : path;
    const origin = window.location.origin;
    const store = createCoordinatedStore(() => window.localStorage, origin, window.navigator && window.navigator.locks);
    let busy = false;
    const savingMessage = label("保存中，请稍候；完成后可导出。", "Saving… You can export when it finishes.");
    const cache = new WeakMap();
    let workspace = null;
    let view = null;
    let confirmation = null;
    let feedback = null;
    let live = null;
    let addNote = null;
    let sequence = 0;
    let renderedState = null;
    let renderedView = null;
    let renderedBackup = null;
    const addSelector = "button.research-add[data-evidence]";
    function el(tag, className, content) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (content !== undefined) node.textContent = content;
      return node;
    }
    function button(label, action, key) {
      const node = el("button", "research-button", label);
      node.type = "button";
      node.addEventListener("click", event => {
        try {
          const result = action(event);
          if (result && typeof result.catch === "function") result.catch(reportOperationError);
        } catch (error) { reportOperationError(error); }
      });
      if (key) node.setAttribute("data-research-focus", key);
      return node;
    }
    function clearAddNote() {
      if (!addNote) return;
      addNote.node.remove();
      addNote.trigger.setAttribute("aria-describedby", addNote.previousDescription || "");
      addNote = null;
    }
    function announce(message, trigger) {
      if (busy) message = savingMessage;
      if (live) live.textContent = message;
      if (trigger && trigger.isConnected) {
        clearAddNote();
        const node = el("span", "research-add-note", message);
        node.id = "research-note-" + (++sequence);
        const previousDescription = trigger.getAttribute("aria-describedby");
        trigger.setAttribute("aria-describedby", (previousDescription ? previousDescription + " " : "") + node.id);
        trigger.insertAdjacentElement("afterend", node);
        addNote = { node, trigger, previousDescription };
      }
    }
    function evidence(node) {
      const raw = node.getAttribute("data-evidence");
      const container = node.closest("[data-research-context]");
      const contextRaw = container ? container.getAttribute("data-research-context") : null;
      const cached = cache.get(node);
      if (cached && cached.raw === raw && cached.contextRaw === contextRaw) return cached;
      let result;
      try {
        let item = parseEvidence(raw, origin);
        if (container) item = validateEvidence({ ...item, research_contexts: [...(item.research_contexts || []), parseContext(contextRaw)] }, origin);
        result = { raw, contextRaw, item };
      }
      catch (error) { result = { raw, contextRaw, error: error.message }; }
      cache.set(node, result);
      return result;
    }
    function mount() {
      const target = document.getElementById("research-workspace");
      if (target && target !== workspace) {
        workspace = target;
        workspace.classList.add("research-workspace");
        const header = el("header", "research-header sr-only");
        const heading = el("h2", "research-title", label("收藏的条文", "Saved provisions"));
        heading.tabIndex = -1;
        header.append(heading);
        const caution = el("details", "research-caution");
        caution.append(el("summary", "", label("关于收藏与导出", "About saving and exporting")), el("p", "", label("收藏仅保存在当前浏览器。导出文件包含来源坐标、原记录状态与研究条件，便于离线核对。", "Saved items stay in this browser. Exports include source positions, recorded status, and research conditions for offline verification.")));
        const toolbar = el("div", "research-toolbar");
        const count = el("p", "research-count");
        count.setAttribute("data-research-count", "");
        const actions = el("div", "research-toolbar-actions");
        const md = button(label("导出 Markdown 草稿", "Export Markdown draft"), () => download("markdown"), "export-markdown");
        const json = button(label("导出 JSON 草稿", "Export JSON draft"), () => download("json"), "export-json");
        const clear = button(label("清空资料夹", "Clear saved materials"), () => confirm("clear", clear), "clear");
        actions.append(md, json, clear);
        toolbar.append(count, actions);
        const clearSlot = el("div", "research-clear-slot");
        const storage = el("div", "research-storage");
        const list = el("ol", "research-list");
        list.setAttribute("aria-label", label("资料夹已选证据", "Saved evidence"));
        const empty = el("div", "research-empty");
        empty.append(el("h3", "", label("把有用的条文留在这里", "Keep useful provisions here")), el("p", "", label("在问题对照或原文页面点击“收藏资料”，就能在这里集中查看、回到出处和导出。", "Select “Save evidence” on a comparison or source page. You can review, reopen, and export the evidence here.")));
        const browse = el("a", "research-link", label("去找一个商事问题 →", "Browse research questions →"));
        browse.href = uiPath("/workspace");
        const library = el("a", "research-link", label("浏览法规原文 →", "Browse the source library →"));
        library.href = uiPath("/library");
        empty.append(browse, library);
        workspace.append(header, toolbar, clearSlot, storage, empty, list, caution);
        view = { heading, md, json, clear, clearSlot, storage, list, empty, actions, caution };
      }
      if (!feedback) {
        feedback = el("aside", "research-feedback");
        feedback.setAttribute("aria-label", label("资料夹提示", "Saved materials notifications"));
        const session = el("div", "research-session");
        session.hidden = Boolean(workspace);
        const link = el("a", "research-link", label("打开资料夹", "Open saved materials"));
        link.href = uiPath("/research");
        const count = el("span", "research-count");
        count.setAttribute("data-research-count", "");
        session.append(link, count);
        live = el("p", "research-live");
        live.setAttribute("role", "status");
        live.setAttribute("aria-live", "polite");
        live.setAttribute("aria-atomic", "true");
        const storage = el("div", "research-storage");
        feedback.append(session, live, storage);
        (document.querySelector("main") || document.body).append(feedback);
        feedback.storageSlot = storage;
      }
      // The feedback live region stays mounted, including during list updates.
      feedback.hidden = !workspace && !document.querySelector(addSelector) && !store.snapshot().problem && !store.snapshot().warning;
    }
    function restoreFocus(slot, key) {
      if (!key) return;
      const next = Array.from(slot.querySelectorAll("[data-research-focus]")).find(node => node.getAttribute("data-research-focus") === key);
      if (next) next.focus();
      else if (view) view.heading.focus();
      else if (feedback) feedback.querySelector("a").focus();
    }
    function renderStorage(slot, state) {
      const active = slot.contains(document.activeElement) ? document.activeElement.getAttribute("data-research-focus") : null;
      slot.replaceChildren();
      if (!state.problem && !state.warning && !state.unsaved) { restoreFocus(slot, active); return; }
      const box = el("div", "research-storage-warning");
      box.append(el("p", "", state.problem ? state.problem.message : state.warning || label("有未保存的本页选择。", "This page has unsaved selections.")));
      if (state.problem && state.items.length) box.append(el("p", "", label("当前展示上次有效或本页未保存清单；不会把损坏数据当作已选证据。可先导出。", "Only the last valid list or unsaved selections from this page are shown. Corrupt data is not treated as evidence. You can export first.")));
      const actions = el("div", "research-inline-actions");
      if (!view && state.items.length && (state.unsaved || state.warning)) {
        box.append(el("p", "", label("离开当前页（包括打开资料夹）会丢失未保存项；请先在此页下载临时清单。", "Leaving this page will lose unsaved items. Download the temporary list first.")));
        actions.append(button(label("导出 Markdown 草稿", "Export Markdown draft"), () => download("markdown"), "export-markdown"), button(label("导出 JSON 草稿", "Export JSON draft"), () => download("json"), "export-json"));
      }
      const backup = store.rawBackup();
      if (!backup.readable) box.append(el("p", "", label("无法读取浏览器存储，原始本地数据不可备份；请先重新读取。", "Browser storage could not be read. Reload it before backing up raw data.")));
      else if (state.problem && (state.problem.kind === "corrupt" || state.problem.kind === "version") && typeof backup.raw === "string") {
        box.append(el("p", "", label("原始文本备份未经验证，不是有效证据或草稿 JSON；不会解析为已选证据或写回浏览器。", "A raw text backup is unverified. It is not valid evidence or draft JSON and will not be restored to browser storage.")));
        actions.append(button(label("备份原始本地数据", "Back up raw data"), downloadRawBackup, "storage-backup"));
      }
      const retry = button(state.problem ? label("重新读取", "Reload saved materials") : label("重试保存", "Retry save"), async () => {
        const result = await operate(() => state.problem ? (store.refresh(), { ok: !store.snapshot().problem }) : store.retry());
        if (!result) return;
        announce(result.ok && !store.snapshot().warning ? label("本地证据已重新读取并保存。", "Local evidence was reloaded and saved.") : result.message || (store.snapshot().problem ? store.snapshot().problem.message : store.snapshot().warning));
      }, "storage-retry");
      actions.append(retry);
      if (state.problem && (state.recoverable.length || state.problem.kind === "conflict")) {
        const recover = button(label("恢复有效清单（", "Restore valid evidence (") + state.recoverable.length + label(" 条）", " items)"), () => confirm("recover", recover), "storage-recover");
        actions.append(recover);
      }
      const clear = button(label("确认清空选择…", "Clear selections…"), () => confirm("clear", clear), "storage-clear");
      actions.append(clear);
      box.append(actions);
      slot.append(box);
      restoreFocus(slot, active);
    }
    function renderList(state) {
      if (!view) return;
      const active = view.list.contains(document.activeElement) ? document.activeElement.getAttribute("data-research-focus") : null;
      view.md.disabled = view.json.disabled = state.items.length === 0;
      view.clear.disabled = !state.items.length && !state.problem && !state.unsaved;
      view.empty.hidden = state.items.length > 0 || Boolean(state.problem);
      view.actions.hidden = !state.items.length && !state.problem && !state.unsaved;
      view.caution.hidden = !state.items.length;
      view.list.hidden = !state.items.length;
      view.list.replaceChildren();
      state.items.forEach((item, index) => {
        const row = el("li", "research-evidence");
        const head = el("div", "research-evidence-heading");
        const title = el("h3", "research-evidence-title", (index + 1) + ". " + item.title);
        title.dir = "auto";
        head.append(title);
        const meta = el("dl", "research-meta");
        const pairs = [[label("法域 / 问题", "Jurisdiction / Question"), item.jurisdiction + " / " + (item.question_id || label("未关联", "Not linked"))], [label("证据 / 条文 ID", "Evidence / Provision ID"), item.id + " / " + item.provision_id], [label("原文坐标", "Source positions"), label("Unicode 码点 [", "Unicode code points [") + item.start + ", " + item.end + label(")，零基、end 不含", "), zero-based, end excluded")], [label("正文 SHA-256", "Body SHA-256"), item.body_sha256 || label("未记录", "Not recorded")]];
        pairs.forEach(([label, value]) => { const dd = el("dd", "", value); dd.dir = "auto"; meta.append(el("dt", "", label), dd); });
        const contexts = el("div");
        contexts.append(el("p", "source-note", label(CONTEXT_DISCLAIMER, "Unreviewed local snapshot. The original question, conditions, and counts are retained as recorded. They do not verify legal applicability or conclusions.")));
        if (!(item.research_contexts || []).length) contexts.append(el("p", "source-note", label("context unknown（研究上下文未知；原任务、条件与覆盖未记录）", "Research context unknown. No question, conditions, or coverage were recorded.")));
        (item.research_contexts || []).forEach((context, contextIndex) => {
          contexts.append(el("h4", "", label("原始研究任务 ", "Original research task ") + (contextIndex + 1)));
          const details = el("dl", "research-meta");
          contextPairs(context, english).forEach(([label, value]) => { const dd = el("dd", "", value); dd.dir = "auto"; details.append(el("dt", "", label), dd); });
          contexts.append(details);
        });
        const quote = el("blockquote", "research-quote", item.quote);
        quote.dir = "auto";
        const actions = el("div", "research-evidence-actions");
        const source = el("a", "research-link", label("查看原文与定位", "View source passage"));
        const target = new URL(sourceLink(item, origin), origin);
        target.searchParams.set("return", "/research");
        source.href = uiPath(target.pathname) + target.search + target.hash;
        source.setAttribute("aria-label", label("研究预览原文及定位（离开已审定视图）：", "Open source passage (leaves reviewed view): ") + item.title);
        source.setAttribute("data-research-focus", "source:" + item.id);
        const remove = button(label("移除证据", "Remove evidence"), () => confirm("remove", remove, item), "remove:" + item.id);
        remove.setAttribute("aria-label", label("移除证据：", "Remove evidence: ") + item.title);
        remove.setAttribute("aria-disabled", String(Boolean(state.problem)));
        actions.append(source, remove);
        const details = el("details", "research-details");
        details.append(el("summary", "", label("资料信息与检索条件", "Evidence details and search conditions")), meta, contexts);
        row.append(head, actions, el("h4", "research-quote-label", label("原文引文", "Original quotation")), quote, details);
        view.list.append(row);
      });
      restoreFocus(view.list, active);
    }
    function sync() {
      mount();
      const state = store.snapshot();
      const signature = JSON.stringify(state);
      const backup = store.rawBackup();
      const backupChanged = !renderedBackup || backup.raw !== renderedBackup.raw || backup.readable !== renderedBackup.readable;
      const changed = signature !== renderedState || (Boolean(state.problem) && backupChanged);
      const newView = view !== renderedView;
      const selected = new Map(state.items.map(item => [item.id, item]));
      document.querySelectorAll("[data-research-count]").forEach(node => { node.textContent = label("已选 ", "Saved: ") + state.items.length + label(" 条", " items") + (state.unsaved ? label("（未保存）", " (unsaved)") : ""); });
      document.querySelectorAll(addSelector).forEach(node => {
        const data = evidence(node);
        node.type = "button";
        node.setAttribute("aria-pressed", String(Boolean(data.item && selected.has(data.item.id))));
        node.setAttribute("aria-disabled", String(Boolean(data.error || state.problem)));
        node.textContent = data.error ? label("证据不可加入", "Evidence cannot be saved") : selected.has(data.item.id) ? (hasNewContexts(selected.get(data.item.id), data.item) ? label("关联当前研究任务", "Link current research task") : label("已收藏", "Saved")) : label("收藏资料", "Save evidence");
        node.title = data.error || (state.problem ? label("本地数据异常，请打开资料夹恢复或清空。", "Local data needs attention. Open saved materials to restore or clear it.") : label("仅存于此浏览器，不改变审核状态。", "Stored only in this browser. Review status is unchanged."));
      });
      // Unchanged lifecycle refreshes keep confirmations, rows and focus intact.
      // Actual data changes (including a different damaged raw value) invalidate them.
      if (changed) {
        clearAddNote();
        closeConfirmation(false);
      }
      if (changed || newView) {
        renderList(state);
        if (view) renderStorage(view.storage, state);
        renderStorage(feedback.storageSlot, view ? { ...state, problem: null, warning: "", unsaved: false } : state);
      }
      renderedState = signature;
      renderedView = view;
      renderedBackup = backup;
      document.querySelectorAll(addSelector).forEach(node => { node.disabled = busy; });
      document.querySelectorAll("button.research-button").forEach(node => {
        const key = node.getAttribute("data-research-focus");
        const emptyExport = (key === "export-markdown" || key === "export-json") && !state.items.length;
        const emptyClear = key === "clear" && !state.items.length && !state.problem && !state.unsaved;
        node.disabled = busy || emptyExport || emptyClear;
      });
      if (view) workspace.setAttribute("aria-busy", String(busy));
      feedback.setAttribute("aria-busy", String(busy));
    }
    function reportOperationError(error) {
      announce(label("操作失败：", "Action failed: ") + error.message + label("；本页清单仍可重试或导出。", ". You can retry or export this page’s list."));
    }
    async function operate(action) {
      if (busy) return null;
      const focused = document.activeElement;
      const focusKey = focused && focused.getAttribute("data-research-focus");
      const controlledFocus = focused && focused.matches("button.research-button, " + addSelector);
      busy = true;
      try {
        sync();
        announce(savingMessage);
        return await action();
      } catch (error) {
        return { ok: false, saved: false, message: label("操作失败：", "Action failed: ") + error.message + label("；请选择重试或导出本页清单。", ". Retry or export this page’s list.") };
      } finally {
        busy = false;
        sync();
        if (controlledFocus) {
          if (focused.isConnected && !focused.disabled) focused.focus();
          else restoreFocus(document.body, focusKey);
        }
      }
    }
    function closeConfirmation(returnFocus) {
      if (!confirmation) return;
      const previous = confirmation;
      confirmation = null;
      const hadFocus = previous.node.contains(document.activeElement);
      previous.node.remove();
      if ((returnFocus || hadFocus) && previous.trigger.isConnected) previous.trigger.focus();
      else if (hadFocus && view) view.heading.focus();
    }
    function confirm(type, trigger, item) {
      if (busy) return;
      const state = store.snapshot();
      if (type === "remove" && state.problem) { announce(state.problem.message); return; }
      closeConfirmation(false);
      const box = el("div", "research-confirm");
      box.setAttribute("role", "group");
      box.setAttribute("aria-label", label("确认", "Confirm: ") + (type === "remove" ? label("移除证据", "Remove evidence") : type === "recover" ? label("恢复有效清单", "Restore valid evidence") : label("清空资料夹", "Clear saved materials")));
      const message = type === "remove" ? label("移除此证据？原文及原记录不会改变。", "Remove this evidence? The source and original record will not change.") : type === "recover" ? label("恢复 ", "Restore ") + state.recoverable.length + label(" 条有效证据？无效条目及本页未保存操作将被放弃。", " valid items? Invalid items and unsaved changes will be discarded.") : label("清空资料夹及损坏的本地选择？此操作不可撤销，原记录不会改变。", "Clear saved materials and corrupt local data? This cannot be undone. Source records will not change.");
      const description = el("p", "", message);
      description.id = "research-confirm-" + (++sequence);
      box.setAttribute("aria-describedby", description.id);
      const actions = el("div", "research-inline-actions");
      const accept = button(type === "remove" ? label("确认移除", "Remove") : type === "recover" ? label("确认恢复", "Restore") : label("确认清空", "Clear"), async () => {
        if (busy) return;
        // The state was checked when opening; sync() cancels on tab changes.
        closeConfirmation(true);
        const result = await operate(() => type === "remove" ? store.remove(item.id) : type === "recover" ? store.recover() : store.clear());
        if (!result) return;
        if (result.ok) announce((type === "remove" ? label("证据已移除。", "Evidence removed.") : type === "recover" ? label("有效证据已恢复。", "Valid evidence restored.") : label("资料夹已清空。", "Saved materials cleared.")) + (result.saved ? "" : label("未写入浏览器；离开前请导出或重试保存。", " Not saved to browser storage. Export or retry before leaving.")));
        else announce(result.message);
        if (type === "clear" && view) view.heading.focus();
        else if (!trigger.isConnected && view) {
          const remove = view.list.querySelector("button[data-research-focus]");
          (remove || view.heading).focus();
        } else if (!trigger.isConnected && feedback) feedback.querySelector("a").focus();
      });
      const cancel = button(label("取消", "Cancel"), () => closeConfirmation(true));
      actions.append(accept, cancel);
      box.append(description, actions);
      if (view && type === "clear" && trigger === view.clear) view.clearSlot.append(box);
      else trigger.insertAdjacentElement("afterend", box);
      confirmation = { node: box, trigger };
      accept.focus();
    }
    function localDownload(content, type, prefix, extension) {
      const blob = new window.Blob([content], { type });
      const url = window.URL.createObjectURL(blob);
      const link = el("a");
      link.href = url;
      link.download = prefix + new Date().toISOString().replace(/[:.]/g, "-") + extension;
      document.body.append(link);
      try { link.click(); } finally { link.remove(); window.setTimeout(() => window.URL.revokeObjectURL(url), 1000); }
    }
    function download(format) {
      if (busy) return;
      try {
        const content = exportResearch(store.snapshot().items, format, origin);
        localDownload(content, format === "json" ? "application/json;charset=utf-8" : "text/markdown;charset=utf-8", "law-graph-research-draft-", format === "json" ? ".json" : ".md");
        announce(label("已发起本地草稿下载，请检查浏览器下载记录；未上传数据。", "Draft download started. No data was uploaded."));
      } catch (error) { announce(label("导出失败：", "Export failed: ") + error.message + label(" 选择仍保留，请重试。", " Your selections are still available. Try again.")); }
    }
    function downloadRawBackup() {
      if (busy) return;
      const backup = store.rawBackup();
      if (!backup.readable || typeof backup.raw !== "string") { announce(label("原始本地数据不可备份；请先重新读取浏览器存储。", "Raw data could not be backed up. Reload browser storage first.")); return; }
      try {
        let content = backup.raw;
        let type = "text/plain;charset=utf-8";
        // Blob strings replace lone surrogates. Preserve those UTF-16 units as
        // UTF-16LE bytes with a BOM instead; do not parse or normalize the raw data.
        if (/[\uD800-\uDFFF]/u.test(content)) {
          content = new Uint8Array(2 + backup.raw.length * 2);
          content[0] = 255; content[1] = 254;
          for (let i = 0; i < backup.raw.length; i++) {
            const code = backup.raw.charCodeAt(i);
            content[2 + i * 2] = code & 255;
            content[3 + i * 2] = code >> 8;
          }
          type = "text/plain;charset=utf-16le";
        }
        localDownload(content, type, "law-graph-research-raw-local-data-", ".txt");
        announce(label("已发起原始本地数据文本备份，请检查下载记录；不是有效证据或草稿 JSON，未解析或写回。", "Raw data backup started. It was not parsed or saved back to storage and is not valid evidence or draft JSON."));
      } catch (error) { announce(label("原始数据备份失败：", "Raw data backup failed: ") + error.message + label(" 本地数据未修改。", " Local data was not changed.")); }
    }
    document.addEventListener("click", event => { addFromClick(event).catch(reportOperationError); });
    async function addFromClick(event) {
      const target = event.target && event.target.closest ? event.target.closest(addSelector) : null;
      if (!target) return;
      event.preventDefault();
      if (busy) return;
      const data = evidence(target);
      if (data.error) { announce(label("无法加入证据：", "Could not save evidence: ") + data.error, target); return; }
      // Read-only toggle decision; add() re-reads inside the exclusive lock.
      store.refresh();
      sync();
      const state = store.snapshot();
      if (state.problem) { announce(state.problem.message + label(" 请打开资料夹处理。", " Open saved materials to resolve this."), target); return; }
      const existing = state.items.find(item => item.id === data.item.id);
      if (existing && !hasNewContexts(existing, data.item)) { confirm("remove", target, data.item); return; }
      const result = await operate(() => store.add(data.item));
      if (!result) return;
      announce(result.ok ? (result.duplicate ? label("证据已在资料夹中，未重复加入。", "This evidence is already saved.") : result.contextAdded ? label("已关联当前研究任务；保留首次引文与审核状态。", "Research task linked. The first quotation and recorded review status were preserved.") : label("证据已加入资料夹，当前 ", "Evidence saved. Total: ") + store.snapshot().items.length + label(" 条。", " items.")) + (result.saved ? "" : label("未写入浏览器，离开前请导出。", " Not written to browser storage. Export before leaving.")) : label("无法加入证据：", "Could not save evidence: ") + result.message, target);
    }
    document.addEventListener("keydown", event => { if (event.key === "Escape" && confirmation) { event.preventDefault(); closeConfirmation(true); } });
    function reload(message) { store.refresh(); sync(); announce(store.snapshot().problem ? store.snapshot().problem.message : store.snapshot().warning || message); }
    window.addEventListener("storage", event => {
      if (event.key !== STORAGE_KEY && event.key !== null) return;
      try { if (event.storageArea && event.storageArea !== window.localStorage) return; } catch (_) { /* storage getter may be blocked */ }
      store.refresh();
      sync();
      const state = store.snapshot();
      announce(state.problem ? state.problem.message : state.warning || label("资料夹已从其他页面同步，共 ", "Synced from another page. Total: ") + state.items.length + label(" 条。", " items."));
    });
    window.addEventListener("pageshow", () => reload(""));
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") reload(""); });
    if (window.MutationObserver) {
      new window.MutationObserver(changes => {
        const relevant = changes.some(change => change.type === "attributes" || Array.from(change.addedNodes).some(node => node.nodeType === 1 && (node.matches(addSelector + ", #research-workspace") || node.querySelector(addSelector + ", #research-workspace"))));
        if (relevant) sync();
      }).observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["data-evidence", "data-research-context"] });
    }
    sync();
    const initial = store.snapshot();
    if (initial.problem || initial.warning) announce(initial.problem ? initial.problem.message : initial.warning);
    return { refresh: () => reload(label("资料夹已重新读取。", "Saved materials reloaded.")) };
  }

  const api = Object.freeze({ SCHEMA_VERSION, STORAGE_KEY, LIMITS, DISCLAIMER, CONTEXT_DISCLAIMER, validateContext, parseContext, validateEvidence, parseEvidence, parseStorage, createStore, createCoordinatedStore, sourceLink, exportResearch });
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (root && root.document && !root.LawGraphResearch) {
    root.LawGraphResearch = api;
    const start = () => initBrowser(root);
    if (root.document.readyState === "loading") root.document.addEventListener("DOMContentLoaded", start, { once: true });
    else start();
  }
})(typeof window !== "undefined" ? window : null);

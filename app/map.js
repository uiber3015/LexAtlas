// Helpers are DOM-free so the search and relationship rules can be regression-tested.
function resultKind(type) {
  return ({ law: "law", instrument: "law", question: "q", q: "q", article: "article", provision: "article", p: "article", case: "case", c: "case", country: "country", realm: "country" })[type] || "";
}

function readerPath(kind, id) {
  const route = { law: "law", article: "p", q: "q", case: "c", country: "realm" }[kind];
  if (typeof route !== "string" || typeof id !== "string" || !id || id === "." || id === ".."
      || /[/\\\u0000-\u001f\u007f]/.test(id)) return "";
  try {
    return "/" + route + "/" + encodeURIComponent(id);
  } catch {
    return "";
  }
}

function nodeReaderUrl(node, origin) {
  const id = node.kind === "country" ? node.side : node.id;
  return safeResultUrl(readerPath(node.kind, id), origin, id, node.kind);
}

function safeResultUrl(raw, origin, id, kind) {
  if (typeof raw !== "string" || /[\\\s\u0000-\u001f\u007f]/.test(raw) || raw.startsWith("//")) return "";
  try {
    const url = new URL(raw, origin);
    if (url.origin !== origin || !/^https?:$/.test(url.protocol) || url.username || url.password) return "";
    // Match the original path too: URL normalization must not conceal traversal.
    const path = raw.replace(/^https?:\/\/[^/]+/, "").split(/[?#]/)[0];
    const match = /^(\/read)?\/(law|p|q|c|realm)\/([^/]+)$/.exec(path);
    if (!match || url.pathname !== path || (match[1] && match[2] !== "q")) return "";
    const decodedId = decodeURIComponent(match[3]);
    const routeKind = { law: "law", p: "article", q: "q", c: "case", realm: "country" }[match[2]];
    const reader = readerPath(routeKind, decodedId);
    if (routeKind !== kind || decodedId !== id || !reader) return "";
    // Only known reader parameters; discard return/redirect URLs and unknown keys.
    const params = new URLSearchParams();
    for (const [key, value] of url.searchParams) {
      if ((key === "a" || key === "b") && /^[a-z]{2}$/.test(value)) params.set(key, value);
      if ((key === "start" || key === "end") && /^\d+$/.test(value)) params.set(key, value);
    }
    return (match[1] || "") + reader + (params.size ? "?" + params.toString() : "");
  } catch {
    return "";
  }
}

function catalogResults(pack, origin) {
  if (!pack || pack.scope !== "catalog" || !Array.isArray(pack.results)
      || !Number.isSafeInteger(pack.total) || pack.total < pack.results.length) {
    throw new Error("invalid catalog response");
  }
  const seen = new Set();
  const results = [];
  for (const raw of pack.results) {
    if (!raw || typeof raw.id !== "string" || typeof raw.title !== "string") continue;
    const kind = resultKind(raw.type);
    const url = safeResultUrl(raw.url, origin, raw.id, kind);
    const key = kind + ":" + raw.id;
    if (!url || seen.has(key)) continue;
    seen.add(key);
    results.push({ id: raw.id, kind, title: raw.title, url });
  }
  return { results, total: pack.total, omitted: pack.results.length - results.length, scope: "catalog" };
}

function nextOption(index, key, count) {
  if (!count) return -1;
  if (key === "ArrowDown") return (index + 1) % count;
  if (key === "ArrowUp") return index < 0 ? count - 1 : (index + count - 1) % count;
  return index;
}

function createCatalogSearch({ fetcher, origin, publish, delay = 250, schedule = setTimeout, unschedule = clearTimeout }) {
  let sequence = 0;
  let timer = null;
  let controller = null;
  function cancel() {
    sequence += 1;
    if (timer !== null) unschedule(timer);
    timer = null;
    if (controller) controller.abort();
    controller = null;
  }
  function request(value, immediate = false) {
    cancel();
    const query = value.trim();
    const token = sequence;
    if (!query) {
      publish({ status: "idle", query });
      return;
    }
    publish({ status: "waiting", query });
    async function run() {
      timer = null;
      const abort = new AbortController();
      controller = abort;
      publish({ status: "loading", query });
      try {
        const response = await fetcher("/api/search?q=" + encodeURIComponent(query), { signal: abort.signal, cache: "no-store" });
        if (token !== sequence) return;
        if (!response.ok) throw new Error(String(response.status));
        const pack = await response.json();
        if (token !== sequence) return;
        publish({ status: "ready", query, ...catalogResults(pack, origin) });
      } catch (error) {
        if (token === sequence) publish({ status: "error", query });
      } finally {
        if (token === sequence) controller = null;
      }
    }
    if (immediate) return run();
    timer = schedule(run, delay);
  }
  return { request, cancel };
}

// /map/law emits cites as [src_id, dst_id], not edge objects or direction flags.
function directedCites(pairs, getNode, seen = new Set()) {
  const edges = [];
  for (const pair of pairs || []) {
    if (!Array.isArray(pair) || pair.length !== 2) continue;
    const [src, dst] = pair;
    const a = getNode(src);
    const b = getNode(dst);
    if (!a || !b || a.kind !== "article" || b.kind !== "article") continue;
    const key = JSON.stringify([src, dst]);
    if (seen.has(key)) continue;
    seen.add(key);
    edges.push([src, dst]);
  }
  return edges;
}

function citationLinks(pairs, center = "") {
  return pairs.filter(([src, dst]) => !center || src === center || dst === center)
    .map(([src, dst]) => ({ src, dst, direction: !center ? "forward" : src === dst ? "self" : src === center ? "outgoing" : "incoming" }));
}

function questionHost(question, getNode) {
  const hosts = new Map();
  for (const id of new Set(question.arts || [])) {
    const article = getNode(id);
    if (article?.kind === "article" && getNode(article.law)?.kind === "law") {
      hosts.set(article.law, (hosts.get(article.law) || 0) + 1);
    }
  }
  return [...hosts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))[0]?.[0] || "";
}

async function resolveQuestionHost(question, getNode, ensure) {
  const candidate = questionHost(question, getNode)
    || (question.laws || []).find((id) => getNode(id)?.kind === "law");
  if (!candidate) return "";
  await ensure(candidate);
  // The law list is a loading hint, never evidence of a linked article.
  return questionHost(question, getNode);
}

function cameraForBounds(bounds, { width, height, padTop = 0, padLeft = 0, padRight = 0, padBottom = 0, maxZoom = 2.2 }) {
  width = Number.isFinite(width) && width > 0 ? width : 800;
  height = Number.isFinite(height) && height > 0 ? height : 600;
  const padding = (value, limit) => Math.min(Number.isFinite(value) ? Math.max(0, value) : 0, limit);
  padRight = padding(padRight, Math.max(0, width - 1));
  padLeft = padding(padLeft, Math.max(0, width - padRight - 1));
  padBottom = padding(padBottom, Math.max(0, height - 1));
  padTop = padding(padTop, Math.max(0, height - padBottom - 1));
  const availableW = width - padLeft - padRight;
  const availableH = height - padTop - padBottom;
  const centerX = padLeft + availableW / 2;
  const centerY = padTop + availableH / 2;
  const fallback = { k: 1, x: centerX, y: centerY };
  if (!bounds || !Object.values(bounds).every(Number.isFinite)) return fallback;
  const { minX, minY, maxX, maxY } = bounds;
  const boxW = Math.max(maxX - minX, 40);
  const boxH = Math.max(maxY - minY, 40);
  if (!Number.isFinite(boxW) || !Number.isFinite(boxH)) return fallback;
  // Fitting is not interactive zoom: a lower zoom floor would crop large graphs.
  const k = Math.min(availableW / boxW, availableH / boxH, maxZoom);
  const camera = { k, x: centerX - (minX / 2 + maxX / 2) * k, y: centerY - (minY / 2 + maxY / 2) * k };
  return k > 0 && Object.values(camera).every(Number.isFinite) ? camera : fallback;
}

function zoomCamera(camera, factor, x, y) {
  const k = Math.min(3.4, Math.max(Math.min(0.000001, camera.k), camera.k * factor));
  const scale = k / camera.k;
  return { k, x: x - (x - camera.x) * scale, y: y - (y - camera.y) * scale };
}

function initMap() {
const english = document.documentElement.lang === "en";
const label = (zh, en) => english ? en : zh;
const uiPath = path => english && path ? "/en" + path : path;
const DATA = JSON.parse(document.getElementById("map-data").textContent);
const canvas = document.getElementById("c");
const ctx = canvas.getContext("2d");
const tip = document.getElementById("tip");
const tipTitle = document.getElementById("tip-title");
const tipMeta = document.getElementById("tip-meta");
const tipGloss = document.getElementById("tip-gloss");
const tipOpen = document.getElementById("tip-open");
const suggest = document.getElementById("suggest");
const search = document.getElementById("q");
const legend = document.getElementById("legend");
const caption = document.getElementById("caption");
legend.innerHTML = [
  '<div class="key" data-for="all"><i class="dot law"></i><span>' + label("法域", "Jurisdiction") + '</span></div>',
  '<div class="key" data-for="all country"><i class="ln share"></i><span>' + label("同一问题", "Shared question") + '</span></div>',
  '<div class="key" data-for="all country"><span style="min-width:18px;font-weight:600;color:#1a1a19">39</span><span>' + label("共同问题题数", "Shared question count") + '</span></div>',
  '<div class="key" data-for="country"><i class="dot law"></i><span>' + label("已收录的法律", "Laws in the collection") + '</span></div>',
  '<div class="key" data-for="country"><i class="ln collection"></i><span>' + label("法域收录法律", "Jurisdiction contains instrument") + '</span></div>',
  '<div class="key" data-for="detail"><i class="dot q"></i><span>' + label("对照问题", "Comparison question") + '</span></div>',
  '<div class="key" data-for="detail"><i class="dot art"></i><span>' + label("已引用或已摘录", "Cited or excerpted") + '</span></div>',
  '<div class="key" data-for="detail"><i class="dot idle"></i><span>' + label("未引用且未摘录", "No citation or excerpt") + '</span></div>',
  '<div class="key" data-for="detail"><i class="dot other"></i><span>' + label("其他法域同问条文", "Provisions for the same question in other jurisdictions") + '</span></div>',
  '<div class="key" data-for="detail"><i class="ln has"></i><span>' + label("包含关系", "Contains") + '</span></div>',
  '<div class="key" data-for="detail"><i class="ln cite"></i><span>' + label("条文载明的引用", "Citation in the source text") + '</span></div>',
  '<div class="key" data-for="detail"><i class="ln ask"></i><span>' + label("关联至问题", "Linked to a question") + '</span></div>',
  '<p id="legend-note"></p>',
].join("");
const legendNote = document.getElementById("legend-note");
const countEl = document.getElementById("count");
const stage = document.getElementById("stage");

function element(tag, text, id) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (id) node.id = id;
  return node;
}
function panel(parent, title, id) {
  const details = element("details", "", id);
  const summary = element("summary", title);
  details.appendChild(summary);
  parent.appendChild(details);
  return { details, summary };
}
const narrow = () => window.matchMedia("(max-width: 720px)").matches;
const mapStyle = element("style");
mapStyle.textContent = `
  #q:focus-visible, #suggest [role=option].active, #stage button:focus-visible,
  #stage a:focus-visible, #stage summary:focus-visible { outline: 2px solid #8f2d2d; outline-offset: 2px; }
  #suggest { max-height: min(50vh, 420px); overflow-y: auto; overflow-wrap: anywhere; }
  #suggest [role=option].active { background: #f3f1ec; }
  #map-search-status { margin: 4px 0 0; font-size: 12px; line-height: 1.4; color: #6f6962; overflow-wrap: anywhere; }
  #map-tools { position: absolute; z-index: 5; left: 0; top: 0; bottom: 0; width: 252px;
    max-height: 100%; overflow-y: auto; background: #fff;
    border: 0; border-right: 1px solid #dce6df; border-radius: 0; padding: 18px; font-size: 13px; }
  #map-tools > details { margin: 12px 0; }
  #map-tools summary { color: #365e50; font-weight: 600; }
  #map-tools #switch { max-height: none; display: grid; grid-template-columns: 1fr 1fr; gap: 5px; padding: 6px 0; }
  #switch .family, #switch #more { grid-column: 1 / -1; }
  #switch button { border-radius: 5px; min-height: 34px; font-size: 12px; background: #f6f8f6; border-color: #e4eae4; color: #425d50; }
  #switch button.on { color: #fff; background: #246c63; border-color: #246c63; }
  #map-tools #map-node-list { padding: 0; list-style: none; }
  #map-tools #map-node-list button { border: 0; border-left: 2px solid #aecbbb; border-radius: 0; background: #f4f8f4; color: #254d3c; }
  #map-tools #map-node-list a { font-size: 11px; color: #577566; }
  #map-scope, #map-citations, #map-model-relations { margin: 8px 0; width: 100%; padding: 9px; border: 1px solid #c4d8ca; border-radius: 5px; background: #edf5ee; color: #295b46; cursor: pointer; }
  #map-model-relations { color: #6d4a80; border-color: #d8c7e0; background: #f6f0f8; }
  #map-model-proofs { font-size: 12px; line-height: 1.6; }
  #map-model-proofs blockquote { margin: 5px 0; padding: 6px; background: #f6f0f8; }
  #tip #map-model-proofs a { color: #6d4a80; background: transparent; padding: 0; border: 0; border-radius: 0; text-decoration: underline; }
  #tip { border: 1px solid #cfdfd3; border-radius: 10px; box-shadow: 0 8px 32px #193c2420; background: #fff; padding: 18px; }
  #tip-title { color: #244d3d; }
  #tip-open { background: #246c63; }
  #zoom { padding: 7px 10px; border: 1px solid #d9e3db; border-radius: 8px; background: #ffffffed; }
  #zoom button { border-radius: 4px; color: #315849; }
  #stage { background: #f3f7f3; }
  #legend .ln.ask { background: #709e8b; }
  #legend .ln.cite { background: #315c74; }
  #legend .ln.has { background: #b5c8bd; }
  #legend .dot.art { background: #315c53; }
  #legend .dot.idle { background: #718b7e; }
  #legend .ln.collection { background: transparent; border-top: 2px dashed #8a9c96; }
  #legend .ln.share { background: #43755e; }
  #map-tool-nav { display: flex; align-items: center; min-height: 44px; position: sticky;
    top: 0; z-index: 1; background: rgba(255,255,255,.96); }
  #map-tools #back { position: static; max-width: 100%; min-height: 44px; white-space: normal; }
  #map-tools summary, #tip summary { cursor: pointer; padding: 8px 2px; }
  #map-tools details + details { border-top: 1px solid #e6e6e4; }
  #switch { position: static; width: auto; max-height: 30vh; margin-bottom: 6px; }
  #caption, #legend { position: static; max-width: none; width: auto; margin: 0; padding: 6px 0;
    pointer-events: auto; background: transparent; border: 0; grid-template-columns: 1fr; }
  #map-node-list { padding-left: 20px; margin: 4px 0; }
  #map-node-list li { margin: 8px 0; overflow-wrap: anywhere; }
  #map-node-list button { text-align: left; font: inherit; color: #1a1a19; border: 1px solid #e1e1de;
    background: #fafafa; border-radius: 6px; padding: 8px; width: 100%; cursor: pointer; }
  #map-node-list a { display: inline-block; padding: 6px 2px; }
  #map-node-count, #map-message { font-size: 12px; line-height: 1.5; overflow-wrap: anywhere; }
  #map-node-more { padding: 8px; font: inherit; cursor: pointer; }
  #tip { max-width: calc(100% - 24px); max-height: 50%; overflow-y: auto; }
  #tip-close { float: right; font: inherit; padding: 4px 8px; cursor: pointer; }
  @media (max-width: 720px) {
    header { gap: 8px; padding: 8px 12px; } nav { flex-wrap: wrap; gap: 12px; }
    #map-tools { left: 10px; right: 10px; top: 10px; bottom: auto; width: auto; max-height: 46%; padding: 6px 12px; border: 1px solid #dce6df; border-radius: 8px; }
    #map-tools > details { margin: 0; }
    #map-tools #switch { max-height: 28vh; display: grid; grid-template-columns: 1fr 1fr 1fr; }
    #switch .family { grid-column: 1 / -1; }
    #legend { grid-template-columns: 1fr 1fr; }
    #tip { width: calc(100% - 24px); max-height: 45%; }
    #zoom { left: 12px; right: 12px; justify-content: flex-end; }
    #count { min-width: 0; overflow-wrap: anywhere; }
  }
`;
document.head.appendChild(mapStyle);
const tools = element("div", "", "map-tools");
stage.appendChild(tools);
const toolNav = element("div", "", "map-tool-nav");
tools.appendChild(toolNav);
const backControl = document.getElementById("back");
backControl.style.position = "static";
toolNav.appendChild(backControl);
const resetView = element("button", label("适应画布", "Fit to view"), "map-reset");
resetView.type = "button";
resetView.addEventListener("click", () => applyCam(fitOf(visibleNodes(), true), true));
document.getElementById("zoom").appendChild(resetView);
const controlPanel = panel(tools, label("选择法域", "Choose a jurisdiction"), "map-controls");
controlPanel.details.appendChild(document.getElementById("switch"));
controlPanel.details.open = !narrow();
const notesPanel = panel(tools, label("图谱说明与图例", "Map help and legend"), "map-notes");
if (caption) notesPanel.details.appendChild(caption);
notesPanel.details.appendChild(legend);
const scopeToggle = element("button", label("展开全部节点", "Show all nodes"), "map-scope");
scopeToggle.type = "button";
scopeToggle.hidden = true;
tools.appendChild(scopeToggle);
scopeToggle.addEventListener("click", () => {
  state.full = !state.full;
  layout();
  syncChrome();
  applyCam(fitOf(visibleNodes(), true), true);
});
const citationToggle = element("button", label("显示全部引用", "Show all citations"), "map-citations");
citationToggle.type = "button";
citationToggle.hidden = true;
citationToggle.setAttribute("aria-pressed", "false");
tools.appendChild(citationToggle);
citationToggle.addEventListener("click", () => {
  state.citations = !state.citations;
  syncChrome();
  draw();
});
const modelToggle = element("button", label("显示模型关系", "Show model-inferred links"), "map-model-relations");
modelToggle.type = "button";
modelToggle.hidden = true;
modelToggle.setAttribute("aria-pressed", "false");
tools.appendChild(modelToggle);
modelToggle.addEventListener("click", () => {
  state.model = !state.model;
  layout();
  syncChrome();
  if (selectedId) fillTip(byId.get(selectedId));
  applyCam(fitOf(visibleNodes(), true), true);
});
const nodePanel = panel(tools, label("节点列表（支持键盘）", "Node list (keyboard accessible)"), "map-nodes");
const nodeCount = element("p", "", "map-node-count");
const nodeList = element("ol", "", "map-node-list");
const nodeMore = element("button", label("显示后续节点", "Show more nodes"), "map-node-more");
nodeMore.type = "button";
nodePanel.details.append(nodeCount, nodeList, nodeMore);
const mapMessage = element("p", "", "map-message");
mapMessage.setAttribute("role", "status");
tools.appendChild(mapMessage);
const tipClose = element("button", label("关闭", "Close"), "tip-close");
tipClose.type = "button";
tipClose.setAttribute("aria-label", label("关闭节点详情", "Close node details"));
tip.insertBefore(tipClose, tip.firstChild);
const tipPanel = panel(tip, label("详情说明", "Details"), "map-tip-details");
tipPanel.details.appendChild(tipGloss);
const modelProofs = element("details", "", "map-model-proofs");
modelProofs.hidden = true;
tipPanel.details.appendChild(modelProofs);
tipPanel.details.open = !narrow();
tipClose.addEventListener("click", () => {
  pinnedId = "";
  hoverId = "";
  selectedId = state.type === "ego" ? state.id : "";
  tip.hidden = true;
  draw();
  nodePanel.summary.focus();
});
let listedNodes = 0;

const byId = new Map();
const laws = DATA.laws.map((law) => {
  const node = { ...law, kind: "law", x: 0, y: 0, rMax: 80 };
  byId.set(law.id, node);
  return node;
});
const articles = [];
const byLaw = new Map(laws.map((law) => [law.id, []]));
const citePairs = [];
const citesByLaw = new Map(laws.map((law) => [law.id, []]));
const modelByLaw = new Map(laws.map((law) => [law.id, []]));
const loadedLaws = new Set();
const loadingLaws = new Map();
const questions = DATA.questions.map((question, index) => {
  const lawsOfQuestion = question.laws || [];
  const node = {
    ...question,
    kind: "q",
    index,
    laws: lawsOfQuestion,
    lawSet: new Set(lawsOfQuestion),
    arts: [],
    artSet: new Set(),
    x: 0,
    y: 0,
    ang: 0,
  };
  byId.set(question.id, node);
  return node;
});

const seenCites = new Set();
function rememberCites(pairs) {
  directedCites(pairs, (id) => byId.get(id), seenCites).forEach((pair) => {
    const [src, dst] = pair;
    const a = byId.get(src);
    const b = byId.get(dst);
    a.cite += 1;
    if (a !== b) b.cite += 1;
    citePairs.push(pair);
    const bucket = citesByLaw.get(a.law);
    if (bucket) bucket.push(pair);
  });
}

function ingestLaw(lawId, pack) {
  const list = byLaw.get(lawId);
  (pack.articles || []).forEach((raw) => {
    if (byId.has(raw.id)) return;
    const node = { ...raw, law: lawId, kind: "article", x: 0, y: 0, cite: 0, qs: [] };
    byId.set(raw.id, node);
    articles.push(node);
    if (list) list.push(node);
  });
  (pack.others || []).forEach((raw) => {
    if (byId.has(raw.id)) return;
    const node = {
      id: raw.id,
      law: raw.law,
      n: raw.n,
      label: raw.label,
      gloss: raw.gloss || "",
      kind: "article",
      x: 0,
      y: 0,
      cite: 0,
      qs: [],
    };
    byId.set(raw.id, node);
    articles.push(node);
    const bucket = byLaw.get(raw.law);
    if (bucket) bucket.push(node);
  });
  rememberCites(pack.cites);
  modelByLaw.set(lawId, (Array.isArray(pack.model_relations) ? pack.model_relations : []).filter(item =>
    item && byId.has(item.src) && byId.has(item.dst) && item.src !== item.dst
    && typeof item.label === "string" && typeof item.reason === "string" && Array.isArray(item.evidence)));
  (pack.questions || []).forEach((item) => {
    const question = byId.get(item.id);
    if (!question) return;
    (item.arts || []).forEach((id) => {
      if (!question.artSet.has(id)) {
        question.arts.push(id);
        question.artSet.add(id);
      }
      const article = byId.get(id);
      if (article && article.qs.indexOf(question.id) < 0) article.qs.push(question.id);
    });
  });
  if (list) {
    list.sort((a, b) => (a.cite * 2 + a.qs.length) - (b.cite * 2 + b.qs.length) || a.n - b.n);
  }
  loadedLaws.add(lawId);
}

function ensureLaw(lawId) {
  if (!lawId || loadedLaws.has(lawId)) return Promise.resolve();
  if (loadingLaws.has(lawId)) return loadingLaws.get(lawId);
  const task = fetch("/map/law/" + encodeURIComponent(lawId), { cache: "no-store" })
    .then((response) => {
      if (!response.ok) throw new Error(String(response.status));
      return response.json();
    })
    .then((pack) => ingestLaw(lawId, pack))
    .catch((error) => {
      loadingLaws.delete(lawId);
      throw error;
    });
  loadingLaws.set(lawId, task);
  return task;
}

const SIDE_ORDER = ["cn", "us", "kr", "jp", "vn", "ru", "de", "au", "my", "br", "id", "in", "th", "sg", "nl", "mx", "sa", "ae", "gb", "ca", "fr", "mm"];
const SIDE_NAME = {
  cn: label("中国", "China"), us: label("美国", "United States"), kr: label("韩国", "South Korea"), jp: label("日本", "Japan"), vn: label("越南", "Vietnam"), ru: label("俄罗斯", "Russia"),
  de: label("德国", "Germany"), au: label("澳大利亚", "Australia"), my: label("马来西亚", "Malaysia"), br: label("巴西", "Brazil"), id: label("印度尼西亚", "Indonesia"),
  in: label("印度", "India"), th: label("泰国", "Thailand"), sg: label("新加坡", "Singapore"), nl: label("荷兰", "Netherlands"), mx: label("墨西哥", "Mexico"), sa: label("沙特", "Saudi Arabia"),
  ae: label("阿联酋", "United Arab Emirates"), gb: label("英国", "United Kingdom"), ca: label("加拿大", "Canada"), fr: label("法国", "France"), mm: label("缅甸", "Myanmar"),
};
const SIDE_CODE = {
  cn: "CN", us: "US", kr: "KR", jp: "JP", vn: "VN", ru: "RU", de: "DE", au: "AU",
  my: "MY", br: "BR", id: "ID", in: "IN", th: "TH", sg: "SG", nl: "NL", mx: "MX",
  sa: "SA", ae: "AE", gb: "GB", ca: "CA", fr: "FR", mm: "MM",
};
const SIDE_COLOR = {
  cn: "#8f2d2d", us: "#1e3a5f", kr: "#1f4e79", jp: "#8a3d4b", vn: "#8a5a12",
  ru: "#3d4c5c", de: "#3e4a3a", au: "#1f4d3a", my: "#1f5c4d", br: "#3f6b3a",
  id: "#8a4b2f", in: "#6b4a1b", th: "#7a3e5c", sg: "#1d4e4a", nl: "#2f4f6f",
  mx: "#6b3a3a", sa: "#0f6b4c", ae: "#6a5420", gb: "#243044", ca: "#8f3d3d",
  fr: "#3d4a78", mm: "#5c4a32",
};
const lawSide = new Map(laws.map((law) => [law.id, law.side]));
const lawsBySide = new Map();
laws.forEach((law) => {
  if (!lawsBySide.has(law.side)) lawsBySide.set(law.side, []);
  lawsBySide.get(law.side).push(law);
});
const sideOrder = SIDE_ORDER.filter((side) => lawsBySide.has(side));
lawsBySide.forEach((_list, side) => {
  if (!sideOrder.includes(side)) sideOrder.push(side);
});
const countries = sideOrder.map((side) => {
  const node = {
    id: "side:" + side,
    kind: "country",
    side,
    name: SIDE_NAME[side] || side,
    code: SIDE_CODE[side] || String(side || "").slice(0, 2).toUpperCase(),
    color: SIDE_COLOR[side] || "#243044",
    x: 0,
    y: 0,
  };
  byId.set(node.id, node);
  return node;
});
const countryBySide = new Map(countries.map((node) => [node.side, node]));
const countryEdges = [];
const countryShare = new Map();
const lawShare = [];
const UNLINKED = "unlinked";
const topics = new Map((DATA.topics || []).map(topic => [topic.key, topic]));
const topicTitle = key => key === UNLINKED ? label("已收录 · 尚未关联问题", "In collection · No questions linked") : topics.get(key)?.title || label("其他研究问题", "Other research questions");
questions.forEach((question) => {
  const ids = [];
  const seenLaw = new Set();
  (question.laws || []).forEach((lawId) => {
    if (!lawSide.has(lawId) || seenLaw.has(lawId)) return;
    seenLaw.add(lawId);
    ids.push(lawId);
  });
  const sides = [];
  ids.forEach((lawId) => {
    const side = lawSide.get(lawId);
    if (side && !sides.includes(side)) sides.push(side);
  });
  sides.sort();
  for (let i = 0; i < sides.length; i += 1) {
    for (let j = i + 1; j < sides.length; j += 1) {
      countryShare.set(sides[i] + "|" + sides[j], (countryShare.get(sides[i] + "|" + sides[j]) || 0) + 1);
    }
  }
  ids.sort();
  for (let i = 0; i < ids.length; i += 1) {
    for (let j = i + 1; j < ids.length; j += 1) {
      if (lawSide.get(ids[i]) === lawSide.get(ids[j])) lawShare.push([ids[i], ids[j]]);
    }
  }
});
countryShare.forEach((count, key) => {
  const [left, right] = key.split("|");
  countryEdges.push([left, right, count]);
});
const lawWeight = new Map();
lawShare.forEach(([left, right]) => {
  const key = left < right ? left + "|" + right : right + "|" + left;
  lawWeight.set(key, (lawWeight.get(key) || 0) + 1);
});
let state = { type: "all", law: "cn-company", side: "cn", q: null, id: null };
let cam = { x: 0, y: 0, k: 1 };
let hoverId = "";
let selectedId = "";
let pinnedId = "";
let drag = null;
let panning = false;
let tweenToken = 0;
let matches = [];

function shareCount(a, b) {
  if (!a || !b || a === b) return 0;
  const key = a < b ? a + "|" + b : b + "|" + a;
  return countryShare.get(key) || 0;
}

function focusCountry() {
  const hovered = hoverId ? byId.get(hoverId) : null;
  if (hovered && hovered.kind === "country" && !hovered.satellite && hovered.hot) return hovered;
  const home = countryBySide.get("cn");
  if (home && home.hot) return home;
  return countries.find((item) => item.hot) || null;
}

function roundRect(x, y, w, h, r) {
  const radius = Math.max(0, Math.min(r, w / 2, h / 2));
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.arcTo(x + w, y, x + w, y + h, radius);
  ctx.arcTo(x + w, y + h, x, y + h, radius);
  ctx.arcTo(x, y + h, x, y, radius);
  ctx.arcTo(x, y, x + w, y, radius);
  ctx.closePath();
}

function importance(article) {
  return article.cite * 2 + article.qs.length;
}

function questionsFor(lawId) {
  return questions.filter((question) => question.lawSet && question.lawSet.has(lawId));
}

function citeNeighbors(id) {
  const found = new Set();
  citationLinks(citePairs, id).forEach(({ src, dst }) => {
    const other = src === id ? dst : src;
    if (other !== id) found.add(other);
  });
  if (state.model) {
    (modelByLaw.get((byId.get(id) || {}).law) || []).forEach(edge => {
      if (edge.src === id) found.add(edge.dst);
      if (edge.dst === id) found.add(edge.src);
    });
  }
  return [...found];
}

function graphCitations(pairs, center = "") {
  return citationLinks(pairs, center).map(({ src, dst, direction }) => ({
    s: byId.get(src), t: byId.get(dst), kind: "cite", direction,
  }));
}

function placeRing(nodes, radius, start, end) {
  const count = nodes.length;
  nodes.forEach((node, index) => {
    const t = count === 1 ? (start + end) / 2 : start + ((end - start) * index) / (count - 1);
    node.x = Math.cos(t) * radius;
    node.y = Math.sin(t) * radius;
    node.ang = t;
  });
}

function displayedArticles(lawId) {
  const list = byLaw.get(lawId) || [];
  if (state.full) return list;
  const ranked = rankNodes(list);
  if (state.model) {
    const degree = new Map();
    (modelByLaw.get(lawId) || []).forEach(edge => [edge.src, edge.dst].forEach(id => degree.set(id, (degree.get(id) || 0) + 1)));
    ranked.sort((a, b) => (degree.get(b.id) || 0) - (degree.get(a.id) || 0));
  }
  const shown = state.q ? ranked.filter(node => node.qs.includes(state.q)) : ranked.slice(0, narrow() ? 8 : 24);
  const selected = byId.get(selectedId);
  if (selected && selected.kind === "article" && selected.law === lawId && !shown.includes(selected)) shown.push(selected);
  return shown;
}

function displayedQuestions(lawId) {
  const related = questionsFor(lawId);
  return state.q ? related.filter(node => node.id === state.q) : state.full ? related : related.slice(0, narrow() ? 4 : 10);
}

function topicName(question) {
  return question.topic || "unclassified";
}

function primaryTopic(law) {
  const tally = new Map();
  questionsFor(law.id).forEach((question) => {
    const name = topicName(question);
    tally.set(name, (tally.get(name) || 0) + 1);
  });
  let best = "";
  let count = 0;
  tally.forEach((value, name) => {
    if (value > count) {
      count = value;
      best = name;
    }
  });
  return best;
}

function layoutAll() {
  countries.forEach(country => {
    country.hot = country.side === "cn" || shareCount("cn", country.side) > 0;
    country.family = country.hot ? label("问题对照", "Question comparisons") : label("原文资料", "Source library");
    country.color = country.hot ? "#246c63" : "#667d77";
  });
  const home = countryBySide.get("cn");
  if (home) { home.x = 0; home.y = 0; }
  const peers = countries.filter(country => country.hot && country !== home);
  peers.forEach((country, index) => {
    const angle = -Math.PI / 2 + index * Math.PI * 2 / peers.length;
    country.x = Math.cos(angle) * 300;
    country.y = Math.sin(angle) * 300;
  });
  countries.filter(country => !country.hot).forEach((country, index) => {
    country.x = 850 + (index % 4) * 205;
    country.y = -300 + Math.floor(index / 4) * 205;
  });
  if (canvas.clientWidth <= 1100) {
    const columns = narrow() ? 3 : 4;
    [...countries.filter(node => node.hot), ...countries.filter(node => !node.hot)].forEach((country, index) => {
      country.x = (index % columns) * 300;
      country.y = Math.floor(index / columns) * 310;
    });
  }
}

let satellites = [];

function lawPartners(lawId) {
  const tally = new Map();
  const home = lawSide.get(lawId);
  questionsFor(lawId).forEach((question) => {
    const sides = new Set();
    (question.laws || []).forEach((id) => {
      const side = lawSide.get(id);
      if (side && side !== home) sides.add(side);
    });
    sides.forEach((side) => {
      if (!tally.has(side)) tally.set(side, []);
      tally.get(side).push(question.text);
    });
  });
  return Array.from(tally.entries())
    .map(([side, texts]) => ({ side, weight: texts.length, notes: texts }))
    .sort((a, b) => b.weight - a.weight || a.side.localeCompare(b.side));
}

let countryGroups = [];

function layoutCountry(side) {
  satellites = [];
  countryGroups = [];
  const members = lawsBySide.get(side) || [];
  const groups = new Map();
  members.forEach((law) => {
    law.group = primaryTopic(law) || UNLINKED;
    if (!groups.has(law.group)) groups.set(law.group, []);
    groups.get(law.group).push(law);
  });
  const ordered = [...groups].sort(([a], [b]) => (a === UNLINKED) - (b === UNLINKED)
    || (topics.get(a)?.position ?? 999) - (topics.get(b)?.position ?? 999) || a.localeCompare(b));
  let y = 0;
  ordered.forEach(([key, list]) => {
    const start = y;
    list.sort((a, b) => a.id.localeCompare(b.id));
    const points = list.slice();
    if (key === UNLINKED) {
      const cols = Math.min(narrow() ? 2 : 4, list.length);
      list.forEach((law, index) => {
        law.x = (index % cols) * 320;
        law.y = start + 240 + Math.floor(index / cols) * 190;
      });
      const country = countryBySide.get(side);
      country.x = (cols - 1) * 160;
      country.y = start;
      points.push(country);
      y = list[list.length - 1].y;
    } else {
      list.forEach((law) => {
        const partners = lawPartners(law.id);
        const rows = narrow() ? Math.max(1, Math.ceil(partners.length / 3)) : 1;
        law.x = narrow() ? 220 : 0;
        law.y = y;
        partners.forEach((partner, index) => {
          const country = countryBySide.get(partner.side);
          if (!country) return;
          const node = {
            id: "sat:" + law.id + ":" + partner.side,
            kind: "country", satellite: true, host: law.id, side: partner.side,
            name: country.name, code: country.code, color: country.color,
            weight: partner.weight, notes: partner.notes,
            x: narrow() ? (index % 3) * 220 : 280 + index * 188,
            y: y + (narrow() ? 110 + Math.floor(index / 3) * 140 : 0),
          };
          satellites.push(node);
          points.push(node);
        });
        y += narrow() ? rows * 140 + 150 : 220;
      });
      y = Math.max(...points.map(node => node.y));
    }
    countryGroups.push({ key, points, minX: key === UNLINKED || narrow() ? -150 : -420, minY: start - 125,
      maxX: Math.max(...points.map(node => node.x)) + 180, maxY: y + 125 });
    y += 360;
  });
}

function layoutLaw(lawId) {
  const law = byId.get(lawId);
  const compact = narrow();
  law.x = compact ? -480 : -340;
  law.y = 0;
  const list = displayedArticles(lawId);
  const columns = compact ? (state.full ? 3 : 1) : 4;
  const rowGap = compact && !state.full ? 220 : 135;
  const rows = Math.ceil(list.length / columns);
  list.forEach((node, index) => {
    node.x = 60 + (index % columns) * 320;
    node.y = (Math.floor(index / columns) - (rows - 1) / 2) * rowGap;
    node.ang = Math.PI / 2;
  });
  const related = displayedQuestions(lawId);
  related.forEach((question, index) => {
    question.ring = index + 1;
    question.x = compact ? 900 : 1440;
    question.y = (index - (related.length - 1) / 2) * (compact && !state.full ? 220 : 110);
    question.ang = 0;
  });
  law.rMax = 650;
  if (state.q) {
    const question = byId.get(state.q);
    const partners = capped(foreignPartners(question, lawId)).shown;
    partners.forEach((node, index) => {
      node.partner = true;
      node.x = question.x + 560;
      node.y = (index - (partners.length - 1) / 2) * 150;
      node.ang = 0;
    });
  }
}

function layoutEgo(id) {
  const article = byId.get(id);
  const law = byId.get(article.law);
  article.x = 0;
  article.y = 0;
  const neighborIds = citeNeighbors(id);
  const neighbors = neighborIds.map((item) => byId.get(item));
  const ring = [law, ...neighbors];
  placeRing(ring, 168, -Math.PI / 2, Math.PI * 1.5 - 0.35);
  const related = article.qs.map((qid) => byId.get(qid));
  if (related.length) placeRing(related, 300, -Math.PI / 2, Math.PI * 1.5 - 0.2);
  const seen = new Set([id, law.id, ...neighborIds]);
  const pool = [];
  related.forEach((question) => {
    if (state.q && state.q !== question.id) return;
    question.arts.forEach((pid) => {
      const node = byId.get(pid);
      if (!node || seen.has(pid) || pool.some((item) => item.id === pid)) return;
      pool.push(node);
    });
  });
  const partners = capped(pool).shown;
  if (partners.length) placeRing(partners, 470, -Math.PI * 0.85, Math.PI * 0.85);
}

function layout() {
  articles.forEach((article) => {
    article.partner = false;
  });
  if (state.type === "all") layoutAll();
  else if (state.type === "country") layoutCountry(state.side);
  else if (state.type === "law") layoutLaw(state.law);
  else layoutEgo(state.id);
}

function visibleNodes() {
  if (state.type === "all") return countries;
  if (state.type === "country") {
    const members = lawsBySide.get(state.side) || [];
    return members.concat(satellites, members.some(law => law.group === UNLINKED) ? [countryBySide.get(state.side)] : []);
  }
  if (state.type === "law") {
    const list = [byId.get(state.law)].concat(displayedArticles(state.law), displayedQuestions(state.law));
    if (state.q) {
      capped(foreignPartners(byId.get(state.q), state.law)).shown.forEach((node) => list.push(node));
    }
    return list;
  }
  const article = byId.get(state.id);
  const law = byId.get(article.law);
  const neighborIds = citeNeighbors(state.id);
  const related = article.qs.map((qid) => byId.get(qid));
  const seen = new Set([article.id, law.id, ...neighborIds]);
  const pool = [];
  related.forEach((question) => {
    if (state.q && state.q !== question.id) return;
    question.arts.forEach((pid) => {
      const node = byId.get(pid);
      if (!node || seen.has(pid) || pool.some((item) => item.id === pid)) return;
      pool.push(node);
    });
  });
  return [article, law].concat(neighborIds.map((item) => byId.get(item)), related, capped(pool).shown);
}

function visibleLinks() {
  const links = [];
  if (state.type === "all") {
    countryEdges.forEach(([left, right, count]) => {
      const a = countryBySide.get(left);
      const b = countryBySide.get(right);
      if (a && b) links.push({ s: a, t: b, kind: "share", weight: count });
    });
    return links;
  }
  if (state.type === "country") {
    const members = lawsBySide.get(state.side) || [];
    members.filter(law => law.group === UNLINKED).forEach(law => {
      links.push({ s: countryBySide.get(law.side), t: law, kind: "collection" });
    });
    const mine = new Set(members.map((law) => law.id));
    lawWeight.forEach((count, key) => {
      const [left, right] = key.split("|");
      if (mine.has(left) && mine.has(right)) {
        links.push({ s: byId.get(left), t: byId.get(right), kind: "share", weight: count });
      }
    });
    const byHost = new Map();
    satellites.forEach((node) => {
      if (!byHost.has(node.host)) byHost.set(node.host, []);
      byHost.get(node.host).push(node);
    });
    byHost.forEach((list, hostId) => {
      list.sort((a, b) => a.x - b.x);
      const host = byId.get(hostId);
      list.forEach((node) => {
        if (host) links.push({ s: host, t: node, kind: "share", weight: node.weight });
      });
    });
    return links;
  }
  if (state.type === "law") {
    const shown = [byId.get(state.law)];
    shown.forEach((law) => {
      byLaw.get(law.id).forEach((article) => links.push({ s: law, t: article, kind: "has" }));
      links.push(...graphCitations(citesByLaw.get(law.id)));
      if (state.model) (modelByLaw.get(law.id) || []).forEach(edge => links.push({ s: byId.get(edge.src), t: byId.get(edge.dst), kind: "model" }));
    });
    if (state.type === "law") {
      questionsFor(state.law).forEach((question) => {
        links.push({ s: byId.get(state.law), t: question, kind: "ask" });
      });
      if (state.q) {
        const question = byId.get(state.q);
        question.arts.forEach((id) => {
          links.push({ s: question, t: byId.get(id), kind: "ask" });
        });
      }
    }
    return links;
  }
  const article = byId.get(state.id);
  const law = byId.get(article.law);
  links.push({ s: law, t: article, kind: "has" });
  links.push(...graphCitations(citePairs, state.id));
  if (state.model) (modelByLaw.get(article.law) || []).filter(edge => edge.src === article.id || edge.dst === article.id)
    .forEach(edge => links.push({ s: byId.get(edge.src), t: byId.get(edge.dst), kind: "model" }));
  article.qs.forEach((qid) => {
    const question = byId.get(qid);
    links.push({ s: article, t: question, kind: "ask" });
    if (state.q && state.q !== qid) return;
    question.arts.forEach((id) => {
      if (id !== article.id) links.push({ s: question, t: byId.get(id), kind: "ask" });
    });
  });
  return links;
}

function nodeRadius(node) {
  if (node.kind === "country") return 32;
  if (node.kind === "law") return state.type === "country" ? 8 : 16;
  if (node.kind === "q") return 6;
  let radius = 3.15;
  if (node.partner) radius += 2.4;
  if (node.qs.length) radius += 1.35;
  radius += Math.min(node.cite, 5) * 0.58;
  if (node.id === hoverId || node.id === selectedId) radius += 1.6;
  return radius;
}

function memberOfActive(node) {
  if (!state.q) return false;
  const question = byId.get(state.q);
  if (!question) return false;
  if (node.id === state.q || node.kind === "law") return true;
  return question.artSet.has(node.id);
}

function faded(node) {
  if (!state.q) return false;
  return !memberOfActive(node);
}

function fitOf(nodes, allNodes = false) {
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  let pool = nodes.filter((node) => Number.isFinite(node.x) && Number.isFinite(node.y));
  if (state.type === "country" && !allNodes) {
    const laws = pool.filter((node) => node.kind === "law" && node.group && node.group !== UNLINKED);
    if (laws.length) {
      const weightByGroup = new Map();
      lawWeight.forEach((count, key) => {
        const [left, right] = key.split("|");
        const a = byId.get(left);
        const b = byId.get(right);
        if (!a || !b || a.side !== state.side || a.group !== b.group) return;
        weightByGroup.set(a.group, (weightByGroup.get(a.group) || 0) + count);
      });
      let focus = laws[0].group;
      let best = -1;
      weightByGroup.forEach((value, name) => {
        if (value > best) {
          best = value;
          focus = name;
        }
      });
      const ids = new Set(laws.filter((law) => law.group === focus).map((law) => law.id));
      pool = pool.filter((node) => ids.has(node.id) || (node.satellite && ids.has(node.host)));
    }
  }
  pool.forEach((node) => {
    let margin = 28;
    if (node.satellite) margin = 110;
    else if (node.kind === "country") margin = state.type === "all" ? (narrow() ? 100 : 180) : 130;
    else if (node.kind === "law" && state.type === "country") margin = node.group === UNLINKED ? 210 : 280;
    else if (node.kind === "law") margin = 78;
    else if (node.kind === "q") margin = 300;
    else if (node.partner) margin = 210;
    else if (state.type === "law" && node.kind === "article") margin = 110;
    else if (importance(node) >= 2) margin = 96;
    if (state.type === "country") margin = 0;
    minX = Math.min(minX, node.x - margin);
    minY = Math.min(minY, node.y - margin);
    maxX = Math.max(maxX, node.x + margin);
    maxY = Math.max(maxY, node.y + margin);
  });
  if (state.type === "country") {
    const ids = new Set(pool.map(node => node.id));
    countryGroups.filter(group => group.points.some(node => ids.has(node.id))).forEach(group => {
      minX = Math.min(minX, group.minX);
      minY = Math.min(minY, group.minY);
      maxX = Math.max(maxX, group.maxX);
      maxY = Math.max(maxY, group.maxY);
    });
  }
  const width = canvas.clientWidth || stage.clientWidth || 800;
  const height = canvas.clientHeight || stage.clientHeight || 600;
  const compact = narrow();
  const padTop = compact ? Math.min(tools.offsetHeight + 24, height * 0.48) : 44;
  const padLeft = compact ? 16 : 284;
  const padRight = compact ? 16 : 32;
  const padBottom = compact ? 70 : 70;
  if (!pool.length) mapMessage.textContent = label("当前视图没有可显示的图谱节点；仍可继续搜索目录。", "No nodes in this view. You can still search the catalog.");
  // Circles retain a screen-space minimum radius even when the world bounds shrink.
  const rimPad = !pool.length || state.type === "country" ? 0 : pool.some((node) => node.kind === "country") ? (state.type === "all" ? 34 : 44) : 26;
  return cameraForBounds(pool.length ? { minX, minY, maxX, maxY } : null, {
    width, height, padTop: padTop + rimPad, padLeft: padLeft + rimPad,
    padRight: padRight + rimPad, padBottom: padBottom + rimPad,
    maxZoom: state.type === "country" ? 1.25 : 2.2,
  });
}

function applyCam(target, animate) {
  tweenToken += 1;
  const token = tweenToken;
  if (!animate) {
    cam = target;
    draw();
    return;
  }
  const start = { ...cam };
  const t0 = performance.now();
  function step(now) {
    if (token !== tweenToken) return;
    const u = Math.min(1, (now - t0) / 320);
    const e = 1 - (1 - u) ** 3;
    cam = {
      k: start.k + (target.k - start.k) * e,
      x: start.x + (target.x - start.x) * e,
      y: start.y + (target.y - start.y) * e,
    };
    draw();
    if (u < 1) requestAnimationFrame(step);
    else if (pinnedId) fillTip(byId.get(pinnedId));
  }
  requestAnimationFrame(step);
}

function hrefOf(node) {
  return uiPath(nodeReaderUrl(node, location.origin));
}

function nodeLabel(node) {
  if (node.kind === "country") return label("法域 · ", "Jurisdiction · ") + node.name;
  if (node.kind === "law") return label("法律 · ", "Instrument · ") + node.face;
  if (node.kind === "q") return label("问题 · ", "Question · ") + node.text;
  const law = byId.get(node.law);
  let relation = "";
  if (state.type === "ego" && node.id !== state.id) {
    const edges = citationLinks(citePairs, state.id);
    const outgoing = edges.some((edge) => edge.src === state.id && edge.dst === node.id);
    const incoming = edges.some((edge) => edge.dst === state.id && edge.src === node.id);
    relation = outgoing && incoming ? label(" · 与中心条文相互引用", " · Cites and is cited by the focal provision") : outgoing ? label(" · 被中心条文引用", " · Cited by the focal provision") : incoming ? label(" · 引用中心条文", " · Cites the focal provision") : "";
  }
  if (citePairs.some(([src, dst]) => src === node.id && dst === node.id)) relation += label(" · 本条自引", " · Self-citation");
  return label("条文 · ", "Provision · ") + (law ? law.face + " " : "") + node.label + relation;
}

function appendNodeRows() {
  const nodes = visibleNodes();
  const end = Math.min(listedNodes + 40, nodes.length);
  nodes.slice(listedNodes, end).forEach((node) => {
    const row = element("li");
    const button = element("button", nodeLabel(node));
    button.type = "button";
    button.addEventListener("click", () => {
      activate(node);
      nodePanel.summary.focus();
    });
    const reader = element("a", label("打开阅读页", "Open reader"));
    reader.href = hrefOf(node);
    reader.setAttribute("aria-label", nodeLabel(node) + label("：打开阅读页", ": open reader"));
    row.append(button, reader);
    nodeList.appendChild(row);
  });
  listedNodes = end;
  nodeCount.textContent = label("当前视图 ", "Current view: ") + nodes.length + label(" 个节点，已列出 ", " nodes; showing ") + end + label(" 个。按钮查看图谱，链接打开阅读页。", ". Use buttons to explore the map or links to open the reader.");
  nodeMore.hidden = end >= nodes.length;
}

function syncNodeList() {
  nodeList.replaceChildren();
  listedNodes = 0;
  appendNodeRows();
}
nodeMore.addEventListener("click", () => {
  const first = listedNodes;
  appendNodeRows();
  nodeList.children[first]?.querySelector("button")?.focus();
});

function shortText(text, size) {
  const value = text || "";
  return value.length > size ? value.slice(0, size) + "…" : value;
}

function syncChrome() {
  const activeSide = state.type === "country"
    ? state.side
    : state.type === "all" ? "" : (byId.get(state.law) || {}).side;
  const layer = state.type === "all" ? "all" : state.type === "country" ? "country" : "detail";
  legend.querySelectorAll("[data-for]").forEach((item) => {
    item.hidden = item.dataset.for.split(" ").indexOf(layer) < 0;
  });
  document.querySelectorAll("[data-view]").forEach((button) => {
    const on = (button.dataset.view === "all" && state.type === "all")
      || (button.dataset.view === activeSide && state.type !== "all");
    button.classList.toggle("on", on);
  });
  const nodes = visibleNodes();
  if (state.type === "all") countEl.textContent = countries.length + label(" 个法域", " jurisdictions");
  else if (state.type === "country") countEl.textContent = (lawsBySide.get(state.side) || []).length + label(" 部法律", " instruments");
  else countEl.textContent = label("节点 ", "Nodes: ") + nodes.length;
  const modelCount = (modelByLaw.get(state.law) || []).length;
  modelToggle.hidden = !["law", "ego"].includes(state.type) || !modelCount;
  modelToggle.textContent = (state.model ? label("隐藏", "Hide") : label("显示", "Show")) + label("模型关系（", " model links (") + modelCount + label("）", ")");
  modelToggle.setAttribute("aria-pressed", String(!!state.model));
  scopeToggle.hidden = state.type !== "law";
  if (state.type === "law") {
    const hidden = (byLaw.get(state.law) || []).length + questionsFor(state.law).length
      - displayedArticles(state.law).length - displayedQuestions(state.law).length;
    scopeToggle.textContent = state.full ? label("只看重点关联", "Show key links only") : label("展开全部节点", "Show all nodes") + (hidden ? label("（另 ", " (") + hidden + label(" 个）", " more)") : "");
    scopeToggle.setAttribute("aria-pressed", String(state.full));
    countEl.textContent += hidden ? label(" · 已折叠 ", " · Hidden: ") + hidden : label(" · 全部显示", " · All visible");
  }
  const citeCount = state.type === "law" || state.type === "ego"
    ? (citesByLaw.get(state.law) || []).length
    : 0;
  citationToggle.hidden = state.type !== "law" || !citeCount;
  citationToggle.textContent = state.citations ? label("按条文查看引用", "Show citations by provision") : label("显示全部引用（", "Show all citations (") + citeCount + label("）", ")");
  citationToggle.setAttribute("aria-pressed", String(!!state.citations));
  const back = document.getElementById("back");
  const backLabel = document.getElementById("back-label");
  if (back && backLabel) {
    if (state.type === "all") {
      back.hidden = true;
    } else if (state.type === "country") {
      back.hidden = false;
      backLabel.textContent = label("返回总览", "Back to overview");
    } else if (state.type === "law" && !state.q) {
      const country = countryBySide.get((byId.get(state.law) || {}).side || state.side);
      back.hidden = false;
      backLabel.textContent = label("返回", "Back to ") + (country ? country.name : label("上一级", "previous level"));
    } else {
      back.hidden = false;
      backLabel.textContent = label("返回这部法律", "Back to this instrument");
    }
  }
  if (state.type === "all") {
    const focus = focusCountry();
    const name = focus ? focus.name : label("中国", "China");
    if (caption) caption.textContent = name + label("为当前参照法域。连线表示两个法域在同一问题下收录了材料，节点下方标注共同题数，不表示规则等同。点一个圆点浏览该法域的法律。", " is the reference jurisdiction. Links and counts show shared questions, not equivalent rules. Select a node to browse its laws.");
    legendNote.textContent = label("问题对照区展示已有共同问题的法域；原文资料区可继续浏览其他法域。", "Question comparisons show jurisdictions with shared questions. Browse the source library for other jurisdictions.");
  } else if (state.type === "country") {
    const country = countryBySide.get(state.side);
    const name = country ? country.name : state.side;
    const count = (lawsBySide.get(state.side) || []).length;
    const compared = (lawsBySide.get(state.side) || []).filter((law) => law.group && law.group !== UNLINKED).length;
    if (caption) {
      caption.textContent = compared
        ? name + label("的法律按研究主题排列，彩色法域节点表示共同问题。虚线仅表示本法域收录了该法律，不表示引用或法律规则关联。", ": instruments are grouped by research topic. Colored jurisdiction nodes indicate shared questions. Dotted lines denote collection membership only.")
        : name + label("已收录 ", ": ") + count + label(" 部法律，尚未建立问题关联。虚线连接法域与其收录法律；点法律节点可继续查看条文。", " instruments with no questions linked. Select an instrument to see its provisions.");
    }
    legendNote.textContent = label(`${name}共 ${count} 部法律，其中 ${compared} 部已关联研究问题。未关联不代表没有相关规则；法域收录关系不替代问题标注或正文引用。`, `${name}: ${count} instruments, ${compared} linked to research questions. An unlinked instrument may still contain relevant rules. Collection links do not represent citations or question annotations.`);
  } else if (state.type === "ego") {
    const article = byId.get(state.id);
    const law = byId.get(article.law);
    const seen = new Set([article.id, law.id, ...citeNeighbors(article.id)]);
    const pool = [];
    article.qs.forEach((qid) => {
      if (state.q && state.q !== qid) return;
      byId.get(qid).arts.forEach((pid) => {
        const node = byId.get(pid);
        if (node && !seen.has(pid) && !pool.some((item) => item.id === pid)) pool.push(node);
      });
    });
    const hidden = capped(pool).hidden;
    const shown = state.cap || EXPAND;
    const more = hidden ? label(`外圈先显示关联最多的 ${shown} 条，还有 ${hidden} 条。`, ` Showing up to ${shown} highly linked provisions; ${hidden} more are hidden.`) : "";
    if (caption) caption.textContent = law.face + " " + article.label + label("。深色箭头从引用条文指向被引用条文，包含本条引用和引用本条两种方向。", ". Dark arrows point from the citing provision to the cited one.");
    legendNote.textContent = label("箭头表示正文引用方向；浅灰线表示法律包含条文，绿色线表示问题关联。", "Arrows show citation direction. Light gray lines link instruments to provisions; green lines link provisions to questions.") + more + label("当前接口仅提供已解析引用；未解析目标未返回，不补猜。拖动平移，滚轮缩放。", " Only resolved citations are shown. Drag to pan or scroll to zoom.");
  } else {
    const law = byId.get(state.law);
    const related = questionsFor(state.law).length;
    if (state.q) {
      const question = byId.get(state.q);
      const hidden = capped(foreignPartners(question, state.law)).hidden;
      const shown = state.cap || EXPAND;
      const more = hidden ? label(`按关联多少先显示 ${shown} 条，还有 ${hidden} 条。`, ` Showing up to ${shown} highly linked provisions; ${hidden} more are hidden.`) : "";
      if (caption) caption.textContent = label("这一问：", "Question: ") + question.text + label("。右侧是其他国家被摘进同一问的条文。工具栏返回这部法律。", " Related provisions from other jurisdictions appear on the right. Use the toolbar to return to this instrument.");
      legendNote.textContent = label("本问题：", "Question: ") + question.text + label(" 右侧为其他法域纳入同一问题的条文。", " Related foreign provisions appear on the right.") + more + label("绿色连线指向该问题。", " Green links point to the question.");
    } else {
      const country = countryBySide.get(law.side);
      const parent = country ? country.name : label("上一级", "the previous level");
      if (caption) caption.textContent = label(`从左至右：法律、条文、对照问题。悬停查看条文说明与直接引用，点击聚焦；可展开全部节点。工具栏返回${parent}。`, `From left to right: instrument, provisions, and comparison questions. Hover for notes and direct citations; select a node to focus it. Use the toolbar to return to ${parent}.`);
      legendNote.textContent = label(`${law.face}共 ${law.n} 条，关联 ${related} 个问题、${citeCount} 条已解析引用。`, `${law.face}: ${law.n} provisions, ${related} linked questions, ${citeCount} resolved citations.`)
        + (state.citations ? label("已显示当前节点间的全部引用；悬停条文可突出直接关系。", " All citations between visible nodes are shown. Hover a provision to highlight direct links.") : label("默认按条文查看引用，也可切换显示全部引用。", " View citations by provision or show all citations."))
        + label("箭头从引用条文指向被引用条文，未解析目标不补猜。", " Arrows point from the citing provision to the cited one. Unresolved targets are not shown.");
    }
  }
  const moreButton = document.getElementById("more");
  let hidden = 0;
  if (state.q && state.type === "law") hidden = capped(foreignPartners(byId.get(state.q), state.law)).hidden;
  else if (state.type === "ego") {
    const article = byId.get(state.id);
    const seen = new Set([article.id, article.law, ...citeNeighbors(article.id)]);
    const pool = [];
    article.qs.forEach((qid) => {
      if (state.q && state.q !== qid) return;
      byId.get(qid).arts.forEach((pid) => {
        const node = byId.get(pid);
        if (!seen.has(pid) && node && !pool.some((item) => item.id === pid)) pool.push(node);
      });
    });
    hidden = capped(pool).hidden;
  }
  moreButton.hidden = hidden === 0;
  moreButton.textContent = label("再展开 ", "Show another ") + Math.min(EXPAND, hidden) + label(" 条", " provisions");
  const hash = state.type === "all" ? "#all"
    : state.type === "country" ? "#side/" + state.side
    : state.type === "ego" ? "#" + state.id
    : "#" + state.law + (state.q ? "/" + state.q : "");
  if (location.hash !== hash) history.replaceState(null, "", hash);
  syncNodeList();
}

let viewToken = 0;

function applyView(next, animate) {
  const law = next.law || state.law;
  const lawNode = byId.get(law);
  const side = next.side || (lawNode && lawNode.side) || state.side || "cn";
  const model = (next.type === "law" || next.type === "ego") && law === state.law && !!state.model;
  const citations = (next.type === "law" || next.type === "ego") && law === state.law && !!state.citations;
  state = { type: next.type, law, side, q: next.q || null, id: next.id || null, cap: next.cap || null, full: !!next.full, model, citations };
  if (state.type !== "ego") selectedId = next.select || "";
  else selectedId = state.id;
  hoverId = "";
  pinnedId = "";
  mapMessage.textContent = next.notice || "";
  layout();
  syncChrome();
  applyCam(fitOf(visibleNodes()), animate);
  tip.hidden = true;
}

function setView(next, animate) {
  const lawId = next.type === "law" || next.type === "ego" ? (next.law || "") : "";
  if (lawId && !loadedLaws.has(lawId)) {
    const token = ++viewToken;
    countEl.textContent = label("正在打开这部法律…", "Loading the instrument…");
    ensureLaw(lawId).then(() => {
      if (token !== viewToken) return;
      if (next.type === "ego") {
        const article = byId.get(next.id);
        if (!article || (!article.cite && !article.qs.length)) {
          applyView({ type: "law", law: lawId, select: article ? article.id : "" }, animate);
          return;
        }
      }
      applyView(next, animate);
    }).catch(() => {
      if (token === viewToken) {
        countEl.textContent = label("这部法律没有打开，请再点一次", "The instrument did not open. Select it again.");
        mapMessage.textContent = label("法律图谱加载失败，请重新选择；原输入已保留。", "The instrument map could not load. Try selecting it again; your search was kept.");
      }
    });
    return;
  }
  viewToken += 1;
  applyView(next, animate);
}

function screenOf(node) {
  return [node.x * cam.k + cam.x, node.y * cam.k + cam.y];
}

function localPoint(event) {
  const rect = canvas.getBoundingClientRect();
  return [event.clientX - rect.left, event.clientY - rect.top];
}

function hit(mx, my) {
  let best = null;
  let bestD = Infinity;
  visibleNodes().forEach((node) => {
    const [sx, sy] = screenOf(node);
    const reach = Math.max(22, paintedRadius(node) + 5);
    const dist = Math.hypot(mx - sx, my - sy);
    if (dist <= reach && dist < bestD) {
      best = node;
      bestD = dist;
    }
  });
  return best;
}

function fillModelProofs(node) {
  modelProofs.replaceChildren();
  const edges = state.model && node.kind === "article"
    ? (modelByLaw.get(node.law) || []).filter(edge => edge.src === node.id || edge.dst === node.id) : [];
  modelProofs.hidden = !edges.length;
  if (!edges.length) return;
  modelProofs.appendChild(element("summary", "模型推断 · " + edges.length + " 条（紫色有向线）"));
  edges.forEach(edge => {
    modelProofs.appendChild(element("p", edge.label + "：" + edge.reason));
    edge.evidence.forEach(proof => {
      const route = readerPath("article", proof.provision_id);
      if (!route || !Number.isInteger(proof.start) || !Number.isInteger(proof.end) || typeof proof.quote !== "string") return;
      const link = element("a", (byId.get(proof.provision_id) || {}).label || label("查看证据条文", "View supporting provision"));
      link.href = uiPath(route) + "?" + new URLSearchParams({ start: proof.start, end: proof.end, return: "/map#" + encodeURIComponent(node.id) });
      modelProofs.appendChild(link);
      modelProofs.appendChild(element("blockquote", proof.quote));
    });
  });
}

function fillTip(node) {
  if (!node) {
    tip.hidden = true;
    return;
  }
  tip.hidden = false;
  fillModelProofs(node);
  tip.classList.toggle("pin", node.id === pinnedId);
  tipOpen.href = hrefOf(node);
  if (node.kind === "country") {
    const count = (lawsBySide.get(node.side) || []).length;
    tipTitle.textContent = node.name;
    if (node.satellite) {
      const host = byId.get(node.host);
      const notes = node.notes || [];
      const instrument = host ? host.face : label("这部法律", "This instrument");
      tipMeta.textContent = label(`${instrument}与${node.name}共同回答 ${node.weight} 个问题`, `${instrument} and ${node.name}: ${node.weight} shared questions`);
      tipGloss.textContent = notes.length ? notes.slice(0, 6).join(label("；", "; ")) : label("连线表示双方把同一道题对上了。", "The link indicates a shared question.");
      tipOpen.href = hrefOf(node);
      tipOpen.textContent = label("进入该法域", "Open jurisdiction");
    } else {
      tipMeta.textContent = node.code + " · " + count + label(" 部法律", " instruments");
      tipGloss.textContent = label("点法律可查看条文。法域之间的实线表示共同问题；法域到法律的虚线仅表示收录关系。", "Select an instrument to see provisions. Solid lines between jurisdictions show shared questions. Dotted lines show collection membership only.");
      tipOpen.textContent = label("进入该法域", "Open jurisdiction");
    }
  } else if (node.kind === "law") {
    const asked = questionsFor(node.id).length;
    const cites = (citesByLaw.get(node.id) || []).length;
    tipTitle.textContent = node.face;
    tipMeta.textContent = loadedLaws.has(node.id)
      ? label(`法律 · ${node.n} 条 · 进入 ${asked} 道题 · 正文写明的引用 ${cites} 条`, `Instrument · ${node.n} provisions · ${asked} linked questions · ${cites} citations`)
      : label(`法律 · ${node.n} 条 · 进入 ${asked} 道题。点一下看条文。`, `Instrument · ${node.n} provisions · ${asked} linked questions. Select to see provisions.`);
    tipGloss.textContent = node.title + label("。点一下进入条文图，卡片上的按钮打开逐条正文。", ". Select the node to explore the map or use the link to open the source text.");
    tipOpen.textContent = label("查阅目录", "Open instrument contents");
  } else if (node.kind === "q") {
    const counts = {};
    node.arts.forEach((id) => {
      const article = byId.get(id);
      if (!article) return;
      const side = lawSide.get(article.law) || "";
      counts[side] = (counts[side] || 0) + 1;
    });
    const bits = ["cn", "kr", "in", "sa", "mm", "th", "vn"].filter((side) => counts[side]).map((side) => SIDE_NAME[side] + " " + counts[side] + label(" 条", " provisions"));
    tipTitle.textContent = node.text;
    tipMeta.textContent = label("对照问题", "Comparison question") + (bits.length ? " · " + bits.join(" · ") : "");
    tipGloss.textContent = node.arts.length
      ? label("点一下，其他国家被摘进这一问的条文分开显示。国家之间不画上下位。", "Select to see other jurisdictions’ provisions for this question. The map does not rank jurisdictions.")
      : node.laws.length ? label("关联条文尚未加载，选择此问题后按其关联法律加载。", "Select the question to load the linked provisions.") : label("此问题没有关联条文；可以打开问题阅读页。不会改跳默认法律。", "No provisions are linked. You can still open the question page.");
    tipOpen.textContent = label("查阅对照", "Open comparison");
  } else {
    const law = byId.get(node.law);
    tipTitle.textContent = node.label;
    const edges = citationLinks(citePairs, node.id);
    const outgoing = edges.filter((edge) => edge.src === node.id).length;
    const incoming = edges.filter((edge) => edge.dst === node.id).length;
    tipMeta.textContent = label(`${law.face} · 引用其他条文 ${outgoing} 条 · 被引用 ${incoming} 条 · 进入 ${node.qs.length} 个对照问题`, `${law.face} · Cites ${outgoing} · Cited by ${incoming} · ${node.qs.length} linked questions`);
    tipGloss.textContent = (!node.cite && !node.qs.length
      ? label("当前图谱没有此条文的引用或问题关联；可以打开正文。 ", "No citations or questions are linked. You can still open the original text. ") : "")
      + (node.gloss || label("这一条还没有对得上原文的释义。", "No annotation matched to the source is available."));
    tipOpen.textContent = label("查阅正文", "Read original text");
  }
  if (!narrow() || node.id === pinnedId) {
    tip.style.left = "auto";
    tip.style.top = "auto";
    tip.style.right = "16px";
    tip.style.bottom = "58px";
    return;
  }
  tip.style.right = "auto";
  tip.style.bottom = "auto";
  const [sx, sy] = screenOf(node);
  const rect = stage.getBoundingClientRect();
  const width = tip.offsetWidth || 280;
  const height = tip.offsetHeight || 140;
  let left = sx + 18;
  let top = sy + 14;
  if (left + width > rect.width - 12) left = sx - width - 16;
  if (top + height > rect.height - 12) top = Math.max(8, sy - height - 10);
  tip.style.left = Math.max(8, left) + "px";
  tip.style.top = Math.max(8, top) + "px";
}

function drawLabel(text, sx, sy, align, size, color, weight) {
  ctx.font = (weight || "500") + " " + size + "px \"Segoe UI\", \"PingFang SC\", \"Microsoft YaHei UI\", \"Noto Sans CJK SC\", sans-serif";
  ctx.fillStyle = color;
  ctx.textAlign = align;
  ctx.textBaseline = "middle";
  ctx.fillText(text, sx, sy);
}

function labelBox(text, sx, sy, align, size, weight = "500") {
  ctx.font = weight + " " + size + "px \"Segoe UI\", \"PingFang SC\", \"Microsoft YaHei UI\", \"Noto Sans CJK SC\", sans-serif";
  const width = ctx.measureText(text).width;
  const x = align === "right" ? sx - width : align === "center" ? sx - width / 2 : sx;
  return { x, y: sy - size * 0.7, w: width, h: size * 1.35 };
}

function fittedLabel(text, width, size, weight = "500") {
  if (width < size * 3) return "";
  if (labelBox(text, 0, 0, "left", size, weight).w <= width) return text;
  const chars = Array.from(text);
  while (chars.length && labelBox(chars.join("") + "…", 0, 0, "left", size, weight).w > width) chars.pop();
  return chars.length ? chars.join("") + "…" : "";
}

function overlaps(box, taken) {
  return taken.some((item) => box.x < item.x + item.w + 4 && box.x + box.w + 4 > item.x && box.y < item.y + item.h && box.y + box.h > item.y);
}

const EXPAND = 8;

function rankNodes(nodes) {
  return nodes.slice().sort((a, b) => (b.cite * 2 + b.qs.length) - (a.cite * 2 + a.qs.length) || a.n - b.n);
}

function capped(nodes) {
  const cap = state.cap || EXPAND;
  const ranked = rankNodes(nodes);
  return { shown: ranked.slice(0, cap), hidden: Math.max(0, ranked.length - cap) };
}

function foreignPartners(question, lawId) {
  return question.arts.map((id) => byId.get(id)).filter((node) => node && node.law !== lawId);
}

function strokePlate(nodes, pad) {
  if (!nodes.length) return;
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  nodes.forEach((node) => {
    minX = Math.min(minX, node.x);
    maxX = Math.max(maxX, node.x);
    minY = Math.min(minY, node.y);
    maxY = Math.max(maxY, node.y);
  });
  const [x1, y1] = screenOf({ x: minX - pad.left, y: minY - pad.top });
  const [x2, y2] = screenOf({ x: maxX + pad.right, y: maxY + pad.bottom });
  const radius = Math.max(10, Math.min(18, 12 * cam.k));
  roundRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1), radius);
  ctx.fillStyle = "rgba(255,255,255,0.94)";
  ctx.fill();
  ctx.strokeStyle = "rgba(210,206,198,0.95)";
  ctx.lineWidth = 1;
  ctx.stroke();
}

function drawBackdrop() {
  if (state.type === "country") {
    countryGroups.forEach(group => {
      strokePlate([{ x: group.minX, y: group.minY }, { x: group.maxX, y: group.maxY }],
        { left: 0, right: 0, top: 0, bottom: 0 });
    });
  }
  if (state.type === "all" && canvas.clientWidth > 1100) {
    const seenPlate = new Set();
    countries.forEach((country) => {
      if (!country.family || seenPlate.has(country.family + (country.hot ? ":hot" : ":cold"))) return;
      const key = country.family + (country.hot ? ":hot" : ":cold");
      seenPlate.add(key);
      const members = countries.filter((item) => item.family === country.family && item.hot === country.hot && item.side !== "cn");
      if (!members.length) return;
      strokePlate(members, country.hot
        ? { left: 120, right: 120, top: 180, bottom: Math.max(220, 66 / cam.k) }
        : { left: 130, right: 130, top: 160, bottom: Math.max(170, 50 / cam.k) });
    });
  }
}

function paintedRadius(node) {
  let minScreen = 3.2;
  let maxScreen = 22;
  if (state.type === "country") {
    const radius = node.satellite ? 32 : node.kind === "country" ? 52 : 22;
    return Math.min(node.satellite ? 22 : node.kind === "country" ? 40 : 14, Math.max(1.2, radius * cam.k));
  }
  if (node.satellite) {
    minScreen = 18;
    maxScreen = 22;
  } else if (node.kind === "country") {
    minScreen = state.type === "all" ? (narrow() ? 14 : 22) : 28;
    maxScreen = state.type === "all" ? 30 : 40;
  } else if (node.kind === "law") {
    if (state.type === "country") {
      minScreen = 11;
      maxScreen = 14;
    } else {
      minScreen = state.type === "ego" ? 8 : 15;
      maxScreen = state.type === "ego" ? 11 : 20;
    }
  } else if (node.kind === "q") minScreen = 8;
  else if (node.partner) minScreen = 8;
  else if (node.id === state.id || node.id === selectedId || node.id === hoverId) minScreen = 8;
  else minScreen = ((node.qs && node.qs.length) || node.cite) ? 6 : 5.2;
  if (state.type === "law" && state.full && !node.partner && node.id !== hoverId && node.id !== selectedId) {
    if (node.kind === "article") maxScreen = Math.min(maxScreen, 48 * cam.k);
    else if (node.kind === "q") maxScreen = Math.min(maxScreen, 38 * cam.k);
  }
  return Math.min(maxScreen, Math.max(minScreen, nodeRadius(node) * cam.k));
}

function rimLine(a, b) {
  const [x1, y1] = screenOf(a);
  const [x2, y2] = screenOf(b);
  const r1 = paintedRadius(a) + 3;
  const r2 = paintedRadius(b) + 3;
  const dx = x2 - x1;
  const dy = y2 - y1;
  const len = Math.hypot(dx, dy) || 1;
  if (len <= r1 + r2 + 2) return null;
  return [x1 + (dx / len) * r1, y1 + (dy / len) * r1, x2 - (dx / len) * r2, y2 - (dy / len) * r2];
}

function drawCollection(links) {
  if (!links.length) return;
  const country = links[0].s;
  const [cx, cy] = screenOf(country);
  const top = cy + paintedRadius(country) + 3;
  const fork = cy + 110 * cam.k;
  const columns = [...new Set(links.map(({ t }) => t.x))].sort((a, b) => a - b);
  const multiRow = links.length > columns.length;
  const trunks = new Map();
  ctx.beginPath();
  for (const { t } of links) {
    const [x, y] = screenOf(t);
    const rim = paintedRadius(t) + 3;
    let trunk = x;
    let bottom = y - rim;
    if (multiRow) {
      // Multi-row grids have two or four columns; route between pairs to clear labels.
      const left = Math.floor(columns.indexOf(t.x) / 2) * 2;
      trunk = (columns[left] + columns[left + 1]) / 2 * cam.k + cam.x;
      bottom = y;
      ctx.moveTo(trunk, y);
      ctx.lineTo(x + Math.sign(trunk - x) * rim, y);
    }
    trunks.set(trunk, Math.max(trunks.get(trunk) ?? -Infinity, bottom));
  }
  ctx.moveTo(cx, top);
  if (trunks.size === 1) {
    ctx.lineTo(cx, trunks.values().next().value);
  } else {
    ctx.lineTo(cx, fork);
    ctx.moveTo(Math.min(...trunks.keys()), fork);
    ctx.lineTo(Math.max(...trunks.keys()), fork);
    for (const [x, bottom] of trunks) {
      ctx.moveTo(x, fork);
      ctx.lineTo(x, bottom);
    }
  }
  ctx.setLineDash([5, 5]);
  ctx.strokeStyle = "#8a9c96";
  ctx.lineWidth = 1;
  ctx.stroke();
  ctx.setLineDash([]);
}

function draw() {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  const pw = Math.floor(width * dpr);
  const ph = Math.floor(height * dpr);
  if (canvas.width !== pw || canvas.height !== ph) {
    canvas.width = pw;
    canvas.height = ph;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);
  ctx.fillStyle = "#f3f7f3";
  ctx.fillRect(0, 0, width, height);
  ctx.fillStyle = "#dbe6dd";
  for (let x = 16; x < width; x += 24) {
    for (let y = 16; y < height; y += 24) ctx.fillRect(x, y, 1, 1);
  }

  const nodes = visibleNodes();
  const nodeSet = new Set(nodes.map((node) => node.id));
  const links = visibleLinks().filter((link) => link.s && link.t && nodeSet.has(link.s.id) && nodeSet.has(link.t.id));
  const hovered = byId.get(hoverId);
  const selected = byId.get(selectedId);
  const activeArticle = hovered?.kind === "article" ? hovered : selected?.kind === "article" ? selected : null;
  const lawArticles = nodes.filter(node => node.kind === "article" && node.law === state.law && !node.partner);
  const branchTop = Math.min(0, ...lawArticles.map(node => node.y)) - 85;
  const branchBottom = Math.max(0, ...lawArticles.map(node => node.y)) + 90;
  const directed = new Set(links.map(link => JSON.stringify([link.kind, link.s.id, link.t.id])));

  const focus = state.type === "all" ? focusCountry() : null;
  if (state.type === "all" && focus) {
    if (caption) caption.textContent = focus.name + label("为当前参照法域。连线表示两个法域在同一问题下收录了材料，节点下方标注共同题数，不表示规则等同。点一个圆点浏览该法域的法律。", " is the reference jurisdiction. Links and counts show shared questions, not equivalent rules. Select a node to browse its laws.");
    legendNote.textContent = label("问题对照区展示已有共同问题的法域；原文资料区可继续浏览其他法域。", "Question comparisons show jurisdictions with shared questions. Browse the source library for other jurisdictions.");
  }
  drawBackdrop();

  links.filter((link) => link.kind === "share").forEach((link) => {
    if (state.type === "all") {
      if (!focus || (link.s.id !== focus.id && link.t.id !== focus.id)) return;
      if (!link.s.hot || !link.t.hot) return;
    } else if (link.s.kind === "law" && link.t.kind === "law") {
      const low = Math.min(link.s.y, link.t.y);
      const high = Math.max(link.s.y, link.t.y);
      const blocked = (lawsBySide.get(state.side) || []).some((law) => (
        law.group === link.s.group && law.y > low + 1 && law.y < high - 1
      ));
      if (blocked) return;
    }
    const trimmed = rimLine(link.s, link.t);
    if (!trimmed) return;
    const [x1, y1, x2, y2] = trimmed;
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.strokeStyle = "rgba(67,117,94,0.42)";
    ctx.lineWidth = 1.5;
    ctx.stroke();

  });

  drawCollection(links.filter(link => link.kind === "collection"));

  const buckets = { cite: [], model: [], ask: [], has: [] };
  links.forEach((link) => {
    if (link.kind === "share" || link.kind === "collection") return;
    const touchesArticle = activeArticle && (link.s.id === activeArticle.id || link.t.id === activeArticle.id);
    if (link.kind === "cite" && state.type === "law" && !state.citations && !touchesArticle) return;
    let dim = false;
    if (state.q) {
      const touches = link.s.id === state.q || link.t.id === state.q
        || (memberOfActive(link.s) && memberOfActive(link.t));
      dim = !touches;
    }
    if (link.kind === "cite" && activeArticle) dim = !touchesArticle;
    const kind = buckets[link.kind] ? link.kind : "has";
    buckets[kind].push({ link, dim });
  });
  const lineStyle = {
    cite: ["#315c74", "rgba(49,92,116,0.1)", 1.35],
    model: ["#8a5c9c", "rgba(138,92,156,0.12)", 1.5],
    ask: ["#709e8b", "rgba(112,158,139,0.14)", 1.3],
    has: ["#b5c8bd", "rgba(181,200,189,0.35)", 0.9],
    share: ["#8aa0b4", "rgba(138,160,180,0.35)", 1.15],
  };
  ["has", "ask", "cite", "model"].forEach((kind) => {
    const [ink, pale, width] = lineStyle[kind];
    [true, false].forEach((wantDim) => {
      ctx.beginPath();
      let any = false;
      buckets[kind].forEach((item) => {
        if (item.dim !== wantDim) return;
        if (kind === "cite" || kind === "model") {
          const trimmed = rimLine(item.link.s, item.link.t);
          if (!trimmed) return;
          const [x1, y1, x2, y2] = trimmed;
          ctx.moveTo(x1, y1);
          let angle = Math.atan2(y2 - y1, x2 - x1);
          if (directed.has(JSON.stringify([kind, item.link.t.id, item.link.s.id]))) {
            const bendX = (x1 + x2) / 2 - Math.sin(angle) * 18;
            const bendY = (y1 + y2) / 2 + Math.cos(angle) * 18;
            ctx.quadraticCurveTo(bendX, bendY, x2, y2);
            angle = Math.atan2(y2 - bendY, x2 - bendX);
          } else ctx.lineTo(x2, y2);
          const size = wantDim ? 4 : 7;
          ctx.moveTo(x2 - Math.cos(angle - 0.45) * size, y2 - Math.sin(angle - 0.45) * size);
          ctx.lineTo(x2, y2);
          ctx.lineTo(x2 - Math.cos(angle + 0.45) * size, y2 - Math.sin(angle + 0.45) * size);
        } else {
          const { s, t } = item.link;
          const [x1, y1] = screenOf(s);
          const [x2, y2] = screenOf(t);
          if (state.type === "law" && s.kind === "law" && kind === "has") {
            const [trunkX, topY] = screenOf({ x: s.x + 150, y: branchTop });
            const [columnX] = screenOf({ x: t.x - 72, y: 0 });
            ctx.moveTo(x1 + paintedRadius(s) + 3, y1);
            ctx.lineTo(trunkX, y1);
            ctx.lineTo(trunkX, topY);
            ctx.lineTo(columnX, topY);
            ctx.lineTo(columnX, y2);
            ctx.lineTo(x2 - paintedRadius(t) - 3, y2);
          } else if (state.type === "law" && s.kind === "law" && t.kind === "q") {
            const [trunkX, bottomY] = screenOf({ x: s.x + 80, y: branchBottom });
            const [questionX] = screenOf({ x: t.x - 90, y: 0 });
            ctx.moveTo(x1 + paintedRadius(s) + 3, y1);
            ctx.lineTo(trunkX, y1);
            ctx.lineTo(trunkX, bottomY);
            ctx.lineTo(questionX, bottomY);
            ctx.lineTo(questionX, y2);
            ctx.lineTo(x2 - paintedRadius(t) - 3, y2);
          } else {
            const trimmed = rimLine(s, t);
            if (!trimmed) return;
            ctx.moveTo(trimmed[0], trimmed[1]);
            ctx.lineTo(trimmed[2], trimmed[3]);
          }
        }
        any = true;
      });
      if (!any) return;
      ctx.strokeStyle = wantDim ? pale : ink;
      ctx.lineWidth = wantDim ? 0.6 : width;
      ctx.stroke();
    });
  });

  // A genuine self-citation gets a loop, rather than disappearing as a zero-length line.
  buckets.cite.filter(({ link }) => link.s.id === link.t.id).forEach(({ link, dim }) => {
    const [sx, sy] = screenOf(link.s);
    const radius = paintedRadius(link.s);
    ctx.beginPath();
    ctx.arc(sx + 9, sy - radius - 9, 8, Math.PI / 2 + 0.4, Math.PI * 2.5);
    ctx.moveTo(sx + 5, sy - radius - 5);
    ctx.lineTo(sx + 9, sy - radius - 1);
    ctx.lineTo(sx + 13, sy - radius - 5);
    ctx.strokeStyle = dim ? "rgba(28,25,21,0.1)" : "#1c1915";
    ctx.lineWidth = dim ? 0.6 : 1.35;
    ctx.stroke();
  });

  nodes.forEach((node) => {
    if (node.kind !== "law" || state.type === "country") return;
    const [sx, sy] = screenOf(node);
    ctx.beginPath();
    ctx.fillStyle = "#f5f5f3";
    const halo = state.type === "country" ? 8 : state.type === "ego" ? 16 : Math.max(22, (nodeRadius(node) + 6) * cam.k);
    ctx.arc(sx, sy, halo, 0, Math.PI * 2);
    ctx.fill();
  });

  const matchSet = new Set(matches.map((node) => node.id));
  nodes.forEach((node) => {
    const [sx, sy] = screenOf(node);
    const radius = paintedRadius(node);
    ctx.beginPath();
    ctx.arc(sx, sy, radius, 0, Math.PI * 2);
    if (node.kind === "q") {
      ctx.fillStyle = state.q === node.id ? "#111" : "#fff";
      ctx.fill();
      ctx.lineWidth = 1.4;
      ctx.strokeStyle = faded(node) ? "rgba(0,0,0,0.25)" : "#222";
      ctx.stroke();
    } else if (node.kind === "country") {
      ctx.fillStyle = node.color;
      ctx.fill();
      ctx.fillStyle = "#fff";
      ctx.font = "600 12px \"Segoe UI\", \"PingFang SC\", \"Noto Sans CJK SC\", sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      if (radius >= 11) ctx.fillText(node.code, sx, sy);
      if (focus && node.id === focus.id) {
        ctx.beginPath();
        ctx.arc(sx, sy, radius + 5, 0, Math.PI * 2);
        ctx.strokeStyle = "rgba(26,26,25,0.45)";
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
    } else if (node.kind === "law") {
      ctx.fillStyle = "#1a1a19";
      ctx.fill();
    } else {
      const other = state.type !== "all" && node.law !== (state.type === "ego" ? byId.get(state.id).law : state.law);
      if (node.id === selectedId || node.id === hoverId) ctx.fillStyle = "#a55236";
      else if (other) ctx.fillStyle = faded(node) ? "#91a3b7" : "#1e3a5f";
      else if (!node.qs.length && node.cite === 0) ctx.fillStyle = faded(node) ? "#a8b7ae" : "#718b7e";
      else ctx.fillStyle = faded(node) ? "#8ca79c" : "#315c53";
      ctx.fill();
      ctx.strokeStyle = "#fff";
      ctx.lineWidth = 1.2;
      ctx.stroke();
    }
    if (matchSet.has(node.id) || node.id === selectedId || node.id === hoverId) {
      ctx.beginPath();
      ctx.arc(sx, sy, radius + 3.5, 0, Math.PI * 2);
      ctx.strokeStyle = "#9a3b24";
      ctx.lineWidth = 1.4;
      ctx.stroke();
    }
  });

  if (panning) {
    if (pinnedId) fillTip(byId.get(pinnedId));
    return;
  }
  const taken = nodes.map(node => {
    const [x, y] = screenOf(node);
    const radius = paintedRadius(node) + 3;
    return { x: x - radius, y: y - radius, w: radius * 2, h: radius * 2 };
  });
  const canvasRect = canvas.getBoundingClientRect();
  [tools, tip, document.getElementById("zoom")].filter(panel => !panel.hidden).forEach(panel => {
    const rect = panel.getBoundingClientRect();
    taken.push({ x: rect.left - canvasRect.left, y: rect.top - canvasRect.top, w: rect.width, h: rect.height });
  });
  function placeText(text, sx, sy, align, size, color, weight, forceAngle) {
    if (!text) return;
    let box = labelBox(text, sx, sy, align, size, weight);
    if (typeof forceAngle === "number") {
      let guard = 0;
      while (guard < 8 && (overlaps(box, taken) || box.x < 4 || box.y < 4 || box.x + box.w > width - 4 || box.y + box.h > height - 4)) {
        sx += Math.cos(forceAngle) * 16;
        sy += Math.sin(forceAngle) * 16;
        box = labelBox(text, sx, sy, align, size, weight);
        guard += 1;
      }
    }
    if (box.x < 2 || box.y < 2 || box.x + box.w > width - 2 || box.y + box.h > height - 2) return;
    if (overlaps(box, taken)) return;
    taken.push(box);
    ctx.fillStyle = "rgba(245,245,243,0.92)";
    ctx.fillRect(box.x - 2, box.y - 1, box.w + 4, box.h + 2);
    drawLabel(text, sx, sy, align, size, color, weight);
    return true;
  }

  function labelArticle(node, hot = false) {
    const [sx, sy] = screenOf(node);
    const homeLaw = state.type === "ego" ? byId.get(state.id).law : state.law;
    const text = (node.law !== homeLaw ? byId.get(node.law).face + " " : "") + node.label;
    const size = hot || node.partner ? 13 : 12;
    const weight = hot ? "600" : "500";
    const limit = hot ? 300 : state.type === "law" && !node.partner ? 290 * cam.k : 260;
    const gap = paintedRadius(node) + 14;
    const positions = node.partner
      ? [[sx + gap, sy, "left"], [sx, sy - gap, "center"], [sx - gap, sy, "right"], [sx, sy + gap, "center"]]
      : [[sx, sy - gap, "center"], [sx + gap, sy, "left"], [sx - gap, sy, "right"], [sx, sy + gap, "center"]];
    for (const [x, y, align] of positions.slice(0, hot ? 4 : 2)) {
      const available = align === "center" ? 2 * Math.min(x - 4, width - x - 4) : align === "left" ? width - x - 4 : x - 4;
      const label = fittedLabel(text, Math.min(limit, available), size, weight);
      if (placeText(label, x, y, align, size, hot ? "#8f432f" : faded(node) ? "#65766d" : "#334d43", weight)) return;
    }
    if (hot && state.type === "law" && state.full) {
      const points = nodes.map(screenOf);
      const edges = [[Math.max(...points.map(point => point[0])) + 22, "left"],
        [Math.min(...points.map(point => point[0])) - 22, "right"]];
      for (const [x, align] of edges) {
        const available = align === "left" ? width - x - 4 : x - 4;
        const label = fittedLabel(text, Math.min(limit, available), size, weight);
        if (!placeText(label, x, sy, align, size, "#8f432f", weight)) continue;
        const direction = x > sx ? 1 : -1;
        ctx.beginPath();
        ctx.moveTo(sx + direction * (paintedRadius(node) + 4), sy);
        ctx.lineTo(x - direction * 6, sy);
        ctx.strokeStyle = "#a55236";
        ctx.lineWidth = 1;
        ctx.stroke();
        return;
      }
    }
  }
  const priorityArticles = new Set([activeArticle, selected?.kind === "article" ? selected : null].filter(node => node && nodeSet.has(node.id)));
  priorityArticles.forEach(node => labelArticle(node, true));

  if (state.type === "country") {
    countryGroups.forEach(group => {
      const [sx, sy] = screenOf({ x: group.minX + 40, y: group.minY + 44 });
      placeText(fittedLabel(topicTitle(group.key), (group.maxX - group.minX - 80) * cam.k, 15, "600"),
        sx, sy, "left", 15, "#5d7065", "600");
    });
  } else if (state.type === "all" && canvas.clientWidth > 1100) {
    for (const hot of [true, false]) {
      const members = countries.filter(node => node.hot === hot && node.side !== "cn");
      if (!members.length) continue;
      const [sx, sy] = screenOf({ x: Math.min(...members.map(node => node.x)) - 60,
        y: Math.min(...members.map(node => node.y)) - (hot ? 124 : 112) });
      placeText(hot ? label("问题对照", "Question comparisons") : label("原文资料", "Source library"), sx, sy, "left", 15, "#5d7065", "600");
    }
  }

  nodes.filter((node) => node.kind === "country" && !node.satellite).forEach((node) => {
    const [sx, sy] = screenOf(node);
    if (state.type === "all") {
      const compact = narrow();
      const labelY = sy + paintedRadius(node) + (compact ? 13 : 16);
      placeText(node.name, sx, labelY, "center", compact ? 11 : 13, "#1a1a19", "560");
      if (focus && node.hot && node.id !== focus.id) {
        const count = shareCount(focus.side, node.side);
        if (count) placeText(count + label(" 题", " questions"), sx, labelY + (compact ? 14 : 18), "center", compact ? 10 : 12, "#365b59", "500");
      }
      return;
    }
    const hub = paintedRadius(node);
    placeText(node.name, sx, sy - hub - 18, "center", 15, "#1a1a19", "560");
  });
  nodes.filter((node) => node.kind === "law").forEach((node) => {
    const [sx, sy] = screenOf(node);
    const hub = paintedRadius(node);
    const compact = state.type === "country";
    const asked = questionsFor(node.id).length;
    if (compact && narrow() && node.group !== UNLINKED) {
      placeText(fittedLabel(node.face, 580 * cam.k, 13, "560"), sx, sy - hub - 16, "center", 13, "#1a1a19", "560");
    } else if (compact && node.group && node.group !== UNLINKED) {
      const nx = sx - hub - 14;
      const face = fittedLabel(node.face, 360 * cam.k - hub - 20, 14, "560");
      placeText(face, nx, sy - 10, "right", 14, "#1a1a19", "560");
      if (asked) placeText(asked + label(" 问", " questions"), nx, sy + 12, "right", 12, "#6f6e68", "500");
    } else if (compact) {
      placeText(fittedLabel(node.face, 320 * cam.k - 24, 13, "560"), sx, sy + hub + 18, "center", 13, "#1a1a19", "560");
    } else {
      placeText(node.face, sx, sy - (hub + 18), "center", 16, "#1a1a19", "560");
    }
    if (!compact) placeText(node.n + label(" 条", " provisions"), sx, sy + hub + 16, "center", 12, "#6f6e68", "500");
  });

  nodes.filter((node) => node.satellite).forEach((node) => {
    const [sx, sy] = screenOf(node);
    const rim = paintedRadius(node);
    const gap = (narrow() ? 220 : 188) * cam.k;
    placeText(fittedLabel(node.name, gap - 16, 13, "560"), sx, sy + rim + 14, "center", 13, "#1a1a19", "560");
    if (gap > 84) placeText((node.weight || 0) + label(" 题", " questions"), sx, sy + rim + 32, "center", 12, "#2f4f46", "600");
  });

  nodes.filter((node) => node.kind === "q").forEach((node) => {
    const [sx, sy] = screenOf(node);
    const align = Math.cos(node.ang || 0) >= -0.15 ? "left" : "right";
    const pad = paintedRadius(node) + 12;
    const text = narrow() ? label("问题 ", "Question ") + node.id.replace(/^q/, "")
      : (node.ring || node.index + 1).toString().padStart(2, "0") + " " + shortText(node.text, 14);
    const outward = typeof node.ang === "number" ? node.ang : 0;
    const x = sx + (align === "left" ? pad : -pad);
    const caption = fittedLabel(text, align === "left" ? width - x - 4 : x - 4, 12);
    placeText(caption, x, sy, align, 12, faded(node) ? "#8a8680" : "#2c2a27", "500", outward);
  });

  nodes.filter(node => node.kind === "article" && !priorityArticles.has(node))
    .sort((a, b) => importance(b) - importance(a)).forEach(node => {
      const show = node.partner || state.type === "ego" || !state.full || node.cite >= 2 || cam.k >= 1.8;
      if (show) labelArticle(node);
    });
}

function holdTip(node) {
  pinnedId = node.id;
  selectedId = node.id;
  fillTip(node);
}

async function openQuestion(node, keepContext = false) {
  const token = ++viewToken;
  mapMessage.textContent = label("正在核对问题的关联条文…", "Checking provisions linked to this question…");
  try {
    const host = await resolveQuestionHost(node, (id) => byId.get(id), ensureLaw);
    if (token !== viewToken) return;
    if (!host) {
      holdTip(node);
      countEl.textContent = label("此问题无关联条文", "No provisions linked");
      mapMessage.textContent = label("此问题没有关联条文；可打开问题阅读页。不会跳到默认公司法。", "No provisions are linked. You can still open the comparison.");
      tipGloss.textContent = mapMessage.textContent;
      draw();
      return;
    }
    const currentLaw = state.type === "ego" ? byId.get(state.id)?.law : state.law;
    const linkedHere = keepContext && node.arts.some((id) => byId.get(id)?.law === currentLaw);
    if (linkedHere && state.type === "ego") {
      setView({ type: "ego", id: state.id, law: currentLaw, q: state.q === node.id ? null : node.id }, true);
    } else {
      setView({ type: "law", law: linkedHere ? currentLaw : host, q: keepContext && state.q === node.id ? null : node.id }, true);
    }
    holdTip(node);
  } catch {
    if (token === viewToken) mapMessage.textContent = label("关联条文加载失败，尚不能判断是否无关联；请重新选择问题。", "Could not load linked provisions. Select the question again to check.");
  }
}

function activate(node) {
  viewToken += 1; // Even an isolated article cancels pending view/question loads.
  if (node.kind === "country") {
    setView({ type: "country", side: node.side }, true);
    holdTip(node);
    return;
  }
  if (node.kind === "law") {
    setView({ type: "law", law: node.id }, true);
    holdTip(node);
    return;
  }
  if (node.kind === "q") {
    openQuestion(node, true);
    return;
  }
  const hasModelRelation = state.model && (modelByLaw.get(node.law) || []).some(edge => edge.src === node.id || edge.dst === node.id);
  if (node.cite === 0 && node.qs.length === 0 && !hasModelRelation) {
    syncChrome(); // Restore the current count if a cancelled load left a busy label.
    mapMessage.textContent = label("当前图谱没有此条文的引用或问题关联；仍可打开正文。", "No citations or questions link to this provision in the map. You can still read its source.");
    pinnedId = node.id;
    selectedId = node.id;
    fillTip(node);
    draw();
    return;
  }
  setView({ type: "ego", id: node.id, law: node.law }, true);
  pinnedId = node.id;
  selectedId = node.id;
  fillTip(node);
}

function lawOfToken(token) {
  if (byId.get(token)?.kind === "law") return token;
  let best = "";
  laws.forEach((law) => {
    if ((token === law.id || token.startsWith(law.id + "-")) && law.id.length > best.length) best = law.id;
  });
  return best;
}

function bootFromHash() {
  let raw;
  try {
    raw = decodeURIComponent(location.hash.replace(/^#/, ""));
  } catch {
    return { type: "all", notice: label("图谱链接编码无效，已返回总览；仍可继续搜索。", "The map link is invalid. Search from the overview.") };
  }
  if (!raw || raw === "all") return { type: "all" };
  const invalid = { type: "all", notice: label("图谱链接无法对应已收录的目录，已返回总览；仍可继续搜索。", "No catalog entry matches this map link. Search from the overview.") };
  if (raw.startsWith("side/")) {
    const side = raw.slice(5);
    return lawsBySide.has(side) ? { type: "country", side } : invalid;
  }
  const parts = raw.split("/");
  if (parts.length > 2) return invalid;
  const [left, right] = parts;
  if (byId.get(left)?.kind === "law") {
    if (parts.length === 2 && byId.get(right)?.kind !== "q") return invalid;
    return { type: "law", law: left, q: right || null };
  }
  const lawId = lawOfToken(left);
  if (lawId && left !== lawId && parts.length === 1) return { type: "ego", id: left, law: lawId };
  return invalid;
}

const searchStatus = element("p", "", "map-search-status");
searchStatus.setAttribute("role", "status");
searchStatus.setAttribute("aria-live", "polite");
search.parentNode.appendChild(searchStatus);
search.setAttribute("role", "combobox");
search.setAttribute("aria-label", label("全局目录检索法律、条文或问题", "Search the catalog for laws, provisions, or questions"));
search.setAttribute("aria-autocomplete", "list");
search.setAttribute("aria-controls", "suggest");
search.setAttribute("aria-describedby", searchStatus.id);
search.setAttribute("aria-expanded", "false");
suggest.setAttribute("role", "listbox");
suggest.setAttribute("aria-label", label("全局目录检索结果", "Catalog search results"));
const SEARCH_SCOPE = label("范围：本站全局目录（不限于已加载图谱；不是全网检索）。", "Scope: the local catalog, including items outside the current map view.");
let searchResults = [];
let optionButtons = [];
let activeOption = -1;
let composing = false;

function expandSuggestions(open) {
  suggest.hidden = !open;
  search.setAttribute("aria-expanded", String(open));
  if (!open) setActiveOption(-1);
}
function setActiveOption(index) {
  activeOption = index;
  optionButtons.forEach((button, i) => {
    button.classList.toggle("active", i === index);
    button.setAttribute("aria-selected", String(i === index));
  });
  const active = optionButtons[index];
  if (active) {
    search.setAttribute("aria-activedescendant", active.id);
    active.scrollIntoView({ block: "nearest" });
  } else search.removeAttribute("aria-activedescendant");
}
function closeSearch() {
  const wasBusy = search.getAttribute("aria-busy") === "true";
  catalogSearch.cancel();
  search.setAttribute("aria-busy", "false");
  expandSuggestions(false);
  if (wasBusy) searchStatus.textContent = SEARCH_SCOPE + label(" 检索已取消，输入内容已保留。", " Search canceled. Your input was kept.");
}
function renderSearch(result) {
  searchResults = result.results || [];
  optionButtons = [];
  matches = searchResults.map((item) => byId.get(item.id)).filter(Boolean);
  suggest.replaceChildren();
  activeOption = -1;
  search.removeAttribute("aria-activedescendant");
  const busy = result.status === "waiting" || result.status === "loading";
  search.setAttribute("aria-busy", String(busy));
  const labels = { law: label("法律", "Law"), article: label("条文", "Provision"), q: label("问题", "Question"), case: label("案例", "Case"), country: label("法域", "Jurisdiction") };
  searchResults.forEach((item, index) => {
    const button = element("button", labels[item.kind] + " · " + item.title, "map-option-" + index);
    button.type = "button";
    button.tabIndex = -1;
    button.setAttribute("role", "option");
    button.setAttribute("aria-selected", "false");
    // Keep input focus for the combobox, but activate on click (also touch/AT).
    button.addEventListener("mousedown", (event) => event.preventDefault());
    button.addEventListener("click", () => chooseResult(item));
    button.addEventListener("mouseenter", () => setActiveOption(index));
    optionButtons.push(button);
    suggest.appendChild(button);
  });
  expandSuggestions(searchResults.length > 0);
  let message = label("输入关键词检索法律、条文或问题。", "Enter a keyword to find laws, provisions, or questions.");
  if (busy) message = label("正在检索…", "Searching…");
  else if (result.status === "error") message = label("检索失败或返回范围无效，请按 Enter 重试；原输入已保留。", "Search failed. Press Enter to retry; your input was kept.");
  else if (result.status === "ready") {
    message = searchResults.length
      ? "共 " + result.total + " 项，显示 " + searchResults.length + " 项。用上下键选择，Enter 打开，Escape 关闭。"
      : label("未找到可用结果，不代表没有相关法律；可换关键词。", "No results. Try a different keyword; a missing result does not establish that there is no relevant law.");
    if (result.total > searchResults.length) message += label(" 目录还有未显示结果，可缩小关键词范围。", " More matches are available. Try a more specific keyword.");
    if (result.omitted) message += label(" 已忽略无效或不安全的结果。", " Invalid results were skipped.");
  }
  searchStatus.textContent = SEARCH_SCOPE + " " + message;
  draw();
}
const catalogSearch = createCatalogSearch({ fetcher: fetch, origin: location.origin, publish: renderSearch });

async function chooseResult(item) {
  closeSearch();
  search.value = item.title;
  if (item.kind === "q" && byId.get(item.id)?.kind === "q") {
    await openQuestion(byId.get(item.id));
    return;
  }
  if (item.kind === "law" && byId.get(item.id)?.kind === "law") {
    setView({ type: "law", law: item.id }, true);
    return;
  }
  if (item.kind === "country" && countryBySide.has(item.id)) {
    setView({ type: "country", side: item.id }, true);
    return;
  }
  if (item.kind === "article") {
    const known = byId.get(item.id);
    const lawId = known?.kind === "article" ? known.law : lawOfToken(item.id);
    if (lawId) {
      const token = ++viewToken;
      mapMessage.textContent = label("正在加载命中条文的图谱…", "Loading the matching provision in the map…");
      try {
        await ensureLaw(lawId);
        if (token !== viewToken) return;
        const node = byId.get(item.id);
        if (node?.kind === "article") {
          setView(node.cite || node.qs.length
            ? { type: "ego", id: node.id, law: node.law }
            : { type: "law", law: node.law, select: node.id }, true);
          holdTip(node);
          return;
        }
      } catch {
        if (token === viewToken) mapMessage.textContent = label("条文图谱加载失败；请重新选择结果，或在节点列表打开阅读页。", "The provision map could not load. Select it again or open the reader from the node list.");
        return;
      }
    }
  }
  // Cases and objects outside the graph still have a validated local reader.
  viewToken += 1;
  location.href = uiPath(item.url);
}

search.addEventListener("input", () => {
  viewToken += 1; // An edited query invalidates an in-flight result activation too.
  mapMessage.textContent = "";
  if (!composing) catalogSearch.request(search.value);
});
search.addEventListener("compositionstart", () => {
  composing = true;
  viewToken += 1;
  closeSearch();
});
search.addEventListener("compositionend", () => {
  composing = false;
  catalogSearch.request(search.value);
});
search.addEventListener("keydown", (event) => {
  if (event.isComposing || composing) return;
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    viewToken += 1;
    closeSearch();
    searchStatus.textContent = SEARCH_SCOPE + label(" 建议已关闭，输入内容已保留。", " Suggestions closed. Your input was kept.");
  } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    event.stopPropagation();
    if (searchResults.length) {
      expandSuggestions(true);
      setActiveOption(nextOption(activeOption, event.key, searchResults.length));
    }
  } else if (event.key === "Enter") {
    event.preventDefault();
    event.stopPropagation();
    if (!suggest.hidden && activeOption >= 0) chooseResult(searchResults[activeOption]);
    else catalogSearch.request(search.value, true);
  }
});
search.addEventListener("blur", (event) => {
  if (!suggest.contains(event.relatedTarget)) closeSearch();
});
document.addEventListener("click", (event) => {
  if (event.target !== search && !suggest.contains(event.target)) closeSearch();
});
renderSearch({ status: "idle" });

document.querySelectorAll("[data-view]").forEach((button) => {
  button.addEventListener("click", () => {
    if (button.dataset.view === "all") setView({ type: "all" }, true);
    else setView({ type: "country", side: button.dataset.view }, true);
  });
});
const lawPick = document.getElementById("law-pick");
if (lawPick) {
  lawPick.addEventListener("change", () => {
    if (lawPick.value) setView({ type: "law", law: lawPick.value }, true);
  });
}

function zoomBy(factor, x = canvas.clientWidth / 2, y = canvas.clientHeight / 2) {
  tweenToken += 1;
  cam = zoomCamera(cam, factor, x, y);
  draw();
}
document.getElementById("zin").addEventListener("click", () => zoomBy(1.15));
document.getElementById("zout").addEventListener("click", () => zoomBy(1 / 1.15));
document.getElementById("more").addEventListener("click", () => {
  state.cap = (state.cap || EXPAND) + EXPAND;
  if (state.type === "ego" || state.q) layout();
  syncChrome();
  if (state.type === "ego" || state.q) applyCam(fitOf(visibleNodes()), true);
  else draw();
});
document.getElementById("back").addEventListener("click", () => {
  if (state.type === "ego" || state.q) setView({ type: "law", law: state.law }, true);
  else if (state.type === "law") setView({ type: "country", side: (byId.get(state.law) || {}).side || state.side }, true);
  else setView({ type: "all" }, true);
});

canvas.addEventListener("pointerdown", (event) => {
  if (tip.contains(event.target)) return;
  canvas.setPointerCapture(event.pointerId);
  const [x, y] = localPoint(event);
  const node = hit(x, y);
  drag = {
    x,
    y,
    moved: false,
    node,
    panX: cam.x,
    panY: cam.y,
  };
  if (node) {
    pinnedId = node.id;
    selectedId = node.id;
    fillTip(node);
  }
});
canvas.addEventListener("pointermove", (event) => {
  const [mx, my] = localPoint(event);
  if (!drag) {
    const node = hit(mx, my);
    const next = node ? node.id : "";
    if (!pinnedId) {
      if (node) fillTip(node);
      else if (!tip.matches(":hover")) tip.hidden = true;
    }
    if (next !== hoverId) {
      hoverId = next;
      draw();
    }
    canvas.style.cursor = node ? "pointer" : "grab";
    return;
  }
  const dx = mx - drag.x;
  const dy = my - drag.y;
  if (Math.hypot(dx, dy) > 3) drag.moved = true;
  if (drag.moved) {
    tweenToken += 1;
    panning = true;
    cam.x = drag.panX + dx;
    cam.y = drag.panY + dy;
    canvas.style.cursor = "grabbing";
    draw();
  }
});
canvas.addEventListener("pointerup", (event) => {
  if (!drag) return;
  const info = drag;
  drag = null;
  panning = false;
  canvas.style.cursor = "grab";
  if (!info.moved && info.node) {
    const now = performance.now();
    if (info.node._at && now - info.node._at < 320 && info.node.kind !== "country") {
      location.href = hrefOf(info.node);
      return;
    }
    info.node._at = now;
    activate(info.node);
    return;
  }
  if (!info.moved) {
    pinnedId = "";
    selectedId = "";
    hoverId = "";
    tip.hidden = true;
  } else if (pinnedId) fillTip(byId.get(pinnedId));
  draw();
});
canvas.addEventListener("pointerleave", (event) => {
  if (drag) return;
  if (event.relatedTarget && tip.contains(event.relatedTarget)) return;
  hoverId = "";
  if (!pinnedId) tip.hidden = true;
  draw();
});
tip.addEventListener("pointerdown", (event) => {
  event.stopPropagation();
});
canvas.addEventListener("wheel", (event) => {
  event.preventDefault();
  if (!event.deltaY) return;
  const [mx, my] = localPoint(event);
  zoomBy(event.deltaY < 0 ? 1.08 : 1 / 1.08, mx, my);
}, { passive: false });

let refitQueued = false;
function queueRefit() {
  if (refitQueued) return;
  refitQueued = true;
  requestAnimationFrame(() => {
    refitQueued = false;
    applyCam(fitOf(visibleNodes()), false);
    if (pinnedId) fillTip(byId.get(pinnedId));
  });
}
[controlPanel, notesPanel, nodePanel].forEach(({ details }) => details.addEventListener("toggle", queueRefit));

let wasNarrow = narrow();
window.addEventListener("resize", () => {
  const compact = narrow();
  if (compact !== wasNarrow) {
    controlPanel.details.open = !compact;
    notesPanel.details.open = false;
    tipPanel.details.open = !compact;
    wasNarrow = compact;
  }
  layout();
  syncChrome();
  queueRefit();
});
window.addEventListener("hashchange", () => {
  closeSearch();
  setView(bootFromHash(), true);
});
window.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.target === search || /^(INPUT|TEXTAREA|SELECT)$/.test(event.target?.tagName) || event.target?.isContentEditable) return;
  if (event.key === "Escape") {
    if (state.type === "ego" || state.q) setView({ type: "law", law: state.law }, true);
    else if (state.type === "law") setView({ type: "country", side: (byId.get(state.law) || {}).side || state.side }, true);
    else if (state.type === "country") setView({ type: "all" }, true);
  }
});

setView(bootFromHash(), false);
queueRefit();
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { resultKind, readerPath, nodeReaderUrl, safeResultUrl, catalogResults, nextOption, createCatalogSearch, directedCites, citationLinks, questionHost, resolveQuestionHost, cameraForBounds, zoomCamera };
} else {
  initMap();
}

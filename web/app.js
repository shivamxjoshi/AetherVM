(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const els = {
    status: $("#vm-status"),
    mode: $("#runtime-mode"),
    mcpDot: $("#mcp-dot"),
    mcpLabel: $("#mcp-label"),
    toggle: $("#heartbeat-toggle"),
    toggleIcon: $("#toggle-icon"),
    toggleLabel: $("#toggle-label"),
    l1Label: $("#l1-label"),
    l1Meter: $("#l1-meter"),
    l2Label: $("#l2-label"),
    l2Meter: $("#l2-meter"),
    l3Label: $("#l3-label"),
    l3Meter: $("#l3-meter"),
    stream: $("#thought-stream"),
    cycleTime: $("#cycle-time"),
    cycleMode: $("#cycle-mode"),
    topicForm: $("#topic-form"),
    topicInput: $("#topic-input"),
    graph: $("#causal-canvas"),
    graphEmpty: $("#graph-empty"),
    graphCount: $("#graph-count"),
    graphModelIndex: $("#graph-model-index"),
    graphModelList: $("#graph-model-list"),
    detail: $("#model-detail"),
    accuracyChart: $("#accuracy-chart"),
    accuracyValue: $("#accuracy-value"),
    accuracyCaption: $("#accuracy-caption"),
    searchThreshold: $("#search-threshold"),
    collapseThreshold: $("#collapse-threshold"),
    delta: $("#delta-value"),
    evictions: $("#eviction-count"),
    prune: $("#prune-button"),
    footerStorage: $("#footer-storage"),
    topicSubmit: $("#topic-form button[type='submit']"),
  };

  const browser = {
    mode: "browser",
    enabled: true,
    interval: null,
    db: null,
    fallbackCache: [],
    l1: new Map(),
    graph: [],
    history: [],
    queue: [],
    cycles: [],
    thresholds: { search: 0.35, collapse: 0.75 },
    lastDelta: {},
    evictions: 0,
    cycleCount: 0,
    selected: null,
    positions: [],
    scale: 1,
    dragIndex: -1,
    dragPoint: null,
    serverState: null,
    cloudState: null,
  };

  const DB_NAME = "aethervm-memory";
  const DB_STORE = "memory";
  const MAX_L1 = 20;
  const MAX_L2_BYTES = 50 * 1024 * 1024;
  const MAX_CYCLES = 500;
  let graphContext;
  let chartContext;

  function openDatabase() {
    return new Promise((resolve, reject) => {
      if (!("indexedDB" in window)) {
        reject(new Error("IndexedDB is unavailable"));
        return;
      }
      const request = indexedDB.open(DB_NAME, 1);
      request.onupgradeneeded = () => {
        const db = request.result;
        if (!db.objectStoreNames.contains(DB_STORE)) {
          const store = db.createObjectStore(DB_STORE, { keyPath: "key" });
          store.createIndex("confidence", "confidence");
          store.createIndex("updatedAt", "updatedAt");
        }
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error || new Error("IndexedDB failed"));
    });
  }

  function transactionDone(transaction) {
    return new Promise((resolve, reject) => {
      transaction.oncomplete = resolve;
      transaction.onerror = () => reject(transaction.error || new Error("Storage transaction failed"));
      transaction.onabort = () => reject(transaction.error || new Error("Storage transaction aborted"));
    });
  }

  async function loadL3() {
    try {
      const stored = JSON.parse(localStorage.getItem("aethervm-l3") || "{}");
      browser.thresholds = { ...browser.thresholds, ...(stored.thresholds || {}) };
      browser.cycles = Array.isArray(stored.cycles) ? stored.cycles.slice(-MAX_CYCLES) : [];
      browser.graph = Array.isArray(stored.graph) ? stored.graph.slice(-100) : [];
      browser.queue = Array.isArray(stored.queue) ? stored.queue : [];
      browser.lastDelta = stored.lastDelta || {};
      browser.cycleCount = browser.cycles.length;
    } catch (error) {
      showDiagnostic(`Browser strategy storage unavailable: ${error.message}`);
    }
  }

  function saveL3() {
    try {
      localStorage.setItem(
        "aethervm-l3",
        JSON.stringify({
          thresholds: browser.thresholds,
          cycles: browser.cycles.slice(-MAX_CYCLES),
          graph: browser.graph.slice(-100),
          queue: browser.queue,
          lastDelta: browser.lastDelta,
        }),
      );
    } catch (error) {
      showDiagnostic(`Could not persist strategy history: ${error.message}`);
    }
  }

  function showDiagnostic(message) {
    els.footerStorage.textContent = message.toUpperCase();
    els.footerStorage.classList.add("diagnostic");
  }

  function idbAll() {
    return new Promise((resolve, reject) => {
      const request = browser.db.transaction(DB_STORE, "readonly").objectStore(DB_STORE).getAll();
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error || new Error("Cache read failed"));
    });
  }

  async function cachePut(key, value, confidence = 0.5) {
    const item = { key, value, confidence, updatedAt: Date.now() };
    browser.l1.set(key, item);
    if (browser.l1.size > MAX_L1) browser.l1.delete(browser.l1.keys().next().value);
    if (!browser.db) {
      browser.fallbackCache = browser.fallbackCache.filter((entry) => entry.key !== key);
      browser.fallbackCache.push(item);
      browser.fallbackCache.sort((a, b) => a.confidence - b.confidence || a.updatedAt - b.updatedAt);
      while (browser.fallbackCache.reduce((size, entry) => size + JSON.stringify(entry).length, 0) > MAX_L2_BYTES) {
        browser.fallbackCache.shift();
        browser.evictions += 1;
      }
      return;
    }
    const transaction = browser.db.transaction(DB_STORE, "readwrite");
    transaction.objectStore(DB_STORE).put(item);
    await transactionDone(transaction);
    await pruneBrowserCache();
  }

  async function cacheGet(key) {
    if (browser.l1.has(key)) {
      const value = browser.l1.get(key);
      browser.l1.delete(key);
      browser.l1.set(key, value);
      return value.value;
    }
    let item;
    if (browser.db) {
      item = await new Promise((resolve, reject) => {
        const request = browser.db.transaction(DB_STORE, "readonly").objectStore(DB_STORE).get(key);
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error("Cache lookup failed"));
      });
    } else {
      item = browser.fallbackCache.find((entry) => entry.key === key);
    }
    if (!item) return null;
    browser.l1.set(key, item);
    if (browser.l1.size > MAX_L1) browser.l1.delete(browser.l1.keys().next().value);
    return item.value;
  }

  async function pruneBrowserCache() {
    if (!browser.db) return 0;
    const entries = await idbAll();
    let bytes = entries.reduce((sum, item) => sum + item.key.length + JSON.stringify(item.value).length, 0);
    const victims = entries.sort((a, b) => a.confidence - b.confidence || a.updatedAt - b.updatedAt);
    const keys = [];
    while (bytes > MAX_L2_BYTES && victims.length) {
      const victim = victims.shift();
      bytes -= victim.key.length + JSON.stringify(victim.value).length;
      keys.push(victim.key);
      browser.l1.delete(victim.key);
    }
    if (keys.length) {
      const transaction = browser.db.transaction(DB_STORE, "readwrite");
      const store = transaction.objectStore(DB_STORE);
      keys.forEach((key) => store.delete(key));
      await transactionDone(transaction);
      browser.evictions += keys.length;
    }
    return keys.length;
  }

  async function browserCacheStats() {
    if (!browser.db) {
      return {
        l1_items: browser.l1.size,
        l1_max_items: MAX_L1,
        l2_items: browser.fallbackCache.length,
        l2_bytes: browser.fallbackCache.reduce((sum, item) => sum + JSON.stringify(item).length, 0),
        l2_max_bytes: MAX_L2_BYTES,
        l3_cycles: browser.cycles.length,
        evictions: browser.evictions,
      };
    }
    const entries = await idbAll();
    return {
      l1_items: browser.l1.size,
      l1_max_items: MAX_L1,
      l2_items: entries.length,
      l2_bytes: entries.reduce((sum, item) => sum + item.key.length + JSON.stringify(item.value).length, 0),
      l2_max_bytes: MAX_L2_BYTES,
      l3_cycles: browser.cycles.length,
      evictions: browser.evictions,
    };
  }

  async function probeLocalRuntime() {
    if (location.protocol === "file:") return false;
    try {
      const response = await fetch("./api/state", { cache: "no-store" });
      if (!response.ok || !(response.headers.get("content-type") || "").includes("application/json")) return false;
      const state = await response.json();
      if (typeof state.heartbeat_enabled !== "boolean" || !state.memory) return false;
      browser.mode = "server";
      browser.serverState = state;
      return true;
    } catch {
      return false;
    }
  }

  async function loadCloudTelemetry() {
    const response = await fetch(`./live_state.json?ts=${Date.now()}`, {
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`Cloud telemetry returned ${response.status}`);
    const state = await response.json();
    if (!Number.isInteger(state.cycle_count) || !state.last_heartbeat_at) {
      throw new Error("Cloud telemetry has an invalid state document");
    }
    browser.cloudState = state;
    return state;
  }

  async function wikiSummary(topic) {
    const cached = await cacheGet(`wiki:${topic.toLowerCase()}`);
    if (cached) return cached;
    if (!navigator.onLine) return null;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 4500);
    try {
      const url = `https://en.wikipedia.org/api/rest_v1/page/summary/${encodeURIComponent(topic)}`;
      const response = await fetch(url, { signal: controller.signal, headers: { Accept: "application/json" } });
      if (!response.ok) return null;
      const result = await response.json();
      const summary = {
        title: result.title || topic,
        extract: result.extract || "",
        url: result.content_urls?.desktop?.page || "",
      };
      if (summary.extract) await cachePut(`wiki:${topic.toLowerCase()}`, summary, 0.6);
      return summary;
    } catch {
      return null;
    } finally {
      clearTimeout(timeout);
    }
  }

  function makeBrowserModel(topic, summary) {
    const text = summary?.extract || "";
    const sentences = text.split(/(?<=[.!?])\s+/).filter(Boolean);
    const candidates = sentences.length
      ? sentences
      : [
          `A local heuristic associates available context with “${topic}”.`,
          "A provisional relationship is retained for later refinement.",
        ];
    const terms = new Set(topic.toLowerCase().match(/[a-z0-9]{3,}/g) || []);
    const scored = candidates.map((sentence, index) => {
      const words = sentence.toLowerCase().match(/[a-z0-9]{3,}/g) || [];
      const overlap = words.filter((word) => terms.has(word)).length / Math.max(1, terms.size);
      const causalMarker = /\b(because|therefore|causes?|results? in|leads? to|through|mechanism|process)\b/i.test(sentence) ? 0.18 : 0;
      return { sentence, index, score: overlap + causalMarker + 1 / (index + 2) * 0.08 };
    }).sort((left, right) => right.score - left.score);
    const selected = scored.find((candidate) => candidate.score >= browser.thresholds.search) || scored[0];
    const mechanism = selected?.sentence || "A candidate mechanism was not available.";
    const effect = candidates.find((sentence) => sentence !== mechanism)
      || "A provisional relationship is retained for later refinement.";
    return {
      cause: summary?.title ? `Investigation: ${summary.title}` : `Investigation: ${topic}`,
      mechanism,
      effect,
      confidence: summary ? 0.48 : 0.32,
      source: summary ? "Wikipedia summary · heuristic model" : "Browser standalone simulation",
      source_url: summary?.url || "",
    };
  }

  async function runBrowserCycle() {
    if (!browser.enabled || browser.mode !== "browser") return;
    const item = browser.queue.length
      ? browser.queue.splice(browser.queue.reduce((best, current, index, list) =>
          current.uncertainty > list[best].uncertainty ? index : best, 0), 1)[0]
      : { topic: "How do feedback loops improve a system?", uncertainty: 0.5 };
    const summary = await wikiSummary(item.topic);
    const model = makeBrowserModel(item.topic, summary);
    const accuracy = model.confidence;
    browser.graph.unshift({ ...model, topic: item.topic, accuracy, timestamp: Date.now() });
    browser.graph = browser.graph.slice(0, 100);
    browser.cycleCount += 1;
    await cachePut(`cycle:${browser.cycleCount}`, { topic: item.topic, model }, model.confidence);
    const previous = { ...browser.thresholds };
    if (accuracy < 0.6) {
      browser.thresholds.search = Math.max(0.15, browser.thresholds.search - 0.02);
      browser.thresholds.collapse = Math.min(0.95, browser.thresholds.collapse + 0.02);
    } else if (accuracy >= 0.85) {
      browser.thresholds.search = Math.min(0.8, browser.thresholds.search + 0.01);
      browser.thresholds.collapse = Math.max(0.75, browser.thresholds.collapse - 0.01);
    }
    browser.thresholds.collapse = Math.max(0.75, browser.thresholds.collapse);
    browser.lastDelta = {
      search: Number((browser.thresholds.search - previous.search).toFixed(4)),
      collapse: Number((browser.thresholds.collapse - previous.collapse).toFixed(4)),
    };
    browser.cycles.push({ accuracy, timestamp: Date.now() });
    browser.cycles = browser.cycles.slice(-MAX_CYCLES);
    browser.history.unshift({
      topic: item.topic,
      model,
      accuracy,
      answer: textPreview(summary?.extract || model.effect),
      mode: summary ? "browser / wikipedia" : "browser / offline",
      timestamp: Date.now(),
    });
    browser.history = browser.history.slice(0, 40);
    saveL3();
    renderBrowser();
  }

  function textPreview(value) {
    return value.length > 200 ? `${value.slice(0, 197)}…` : value;
  }

  async function queueBrowserTopic(topic) {
    browser.queue.push({ topic, uncertainty: Math.min(0.99, 0.65 + Math.random() * 0.3) });
    saveL3();
    renderQueueNotice(topic);
  }

  async function localApi(path, body) {
    const response = await fetch(`./api/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `Local runtime returned ${response.status}`);
    return data;
  }

  async function toggleHeartbeat() {
    if (browser.mode === "cloud") return;
    if (browser.mode === "server") {
      try {
        browser.serverState = await localApi("heartbeat/toggle", {
          enabled: !browser.serverState.heartbeat_enabled,
        });
        await refreshServer();
      } catch (error) {
        showDiagnostic(error.message);
      }
      return;
    }
    browser.enabled = !browser.enabled;
    if (browser.enabled) {
      await runBrowserCycle();
      browser.interval = setInterval(runBrowserCycle, 15000);
    } else {
      clearInterval(browser.interval);
      browser.interval = null;
    }
    renderBrowser();
  }

  async function submitTopic(event) {
    event.preventDefault();
    if (browser.mode === "cloud") {
      showDiagnostic("Inject topics through the GitHub Actions workflow input.");
      return;
    }
    const topic = els.topicInput.value.trim();
    if (!topic) return;
    try {
      if (browser.mode === "server") {
        await localApi("topic", { topic, uncertainty: 0.85 });
        await refreshServer();
      } else {
        await queueBrowserTopic(topic);
      }
      els.topicInput.value = "";
      if (browser.mode === "browser" && browser.enabled) await runBrowserCycle();
    } catch (error) {
      showDiagnostic(`Topic was not queued: ${error.message}`);
    }
  }

  function renderQueueNotice(topic) {
    const notice = document.createElement("div");
    notice.className = "thought-item";
    notice.innerHTML = `<div class="thought-meta"><strong>QUEUED · UNCERTAINTY 0.85</strong><span>NOW</span></div><h3></h3><p>Added to the curiosity queue. Highest-uncertainty topics run first.</p>`;
    notice.querySelector("h3").textContent = topic;
    if ($(".stream-empty")) els.stream.innerHTML = "";
    els.stream.prepend(notice);
  }

  async function refreshServer() {
    const [stateResponse, graphResponse] = await Promise.all([
      fetch("./api/state", { cache: "no-store" }),
      fetch("./api/causal-graph", { cache: "no-store" }),
    ]);
    if (!stateResponse.ok || !graphResponse.ok) throw new Error("Local runtime refresh failed");
    browser.serverState = await stateResponse.json();
    const graph = await graphResponse.json();
    browser.graph = graph.models || [];
    renderServer();
  }

  function renderServer() {
    const state = browser.serverState;
    if (!state) return;
    els.toggle.disabled = false;
    els.topicInput.disabled = false;
    els.topicSubmit.disabled = false;
    browser.enabled = state.heartbeat_enabled;
    browser.history = (state.recent_cycles || (state.last_cycle ? [state.last_cycle] : []))
      .map((cycle) => ({ ...cycle, timestamp: cycle.timestamp * 1000 }));
    browser.cycleCount = state.cycle_count || 0;
    browser.cycles = (state.recent_accuracy || []).map((accuracy) => ({ accuracy }));
    browser.thresholds = state.thresholds || browser.thresholds;
    browser.lastDelta = state.last_delta || {};
    browser.evictions = state.memory?.evictions || 0;
    els.status.textContent = `LOCAL ORGANISM: LIVE (Cycle #${browser.cycleCount})`;
    els.mode.textContent = "LOCAL RUNTIME";
    els.mcpLabel.textContent = state.mcp_connected ? "MCP CONNECTED" : "MCP SIMULATED";
    $(".mcp-indicator").classList.toggle("connected", state.mcp_connected);
    const memory = state.memory || {};
    paintMeters(memory);
    paintThoughts(browser.history);
    paintGraph(browser.graph);
    paintMetrics(memory);
    paintToggle(state.heartbeat_enabled);
  }

  function renderBrowser() {
    els.toggle.disabled = false;
    els.topicInput.disabled = false;
    els.topicSubmit.disabled = false;
    els.status.textContent = "LOCAL ORGANISM: SIMULATED";
    els.mode.textContent = "BROWSER CORE";
    els.mcpLabel.textContent = "MCP SIMULATED";
    $(".mcp-indicator").classList.remove("connected");
    browserCacheStats()
      .then((memory) => {
        paintMeters(memory);
        paintThoughts(browser.history);
        paintGraph(browser.graph);
        paintMetrics(memory);
      })
      .catch((error) => showDiagnostic(`Memory status unavailable: ${error.message}`));
    paintToggle(browser.enabled);
  }

  function renderCloud() {
    const state = browser.cloudState;
    if (!state) return;
    browser.mode = "cloud";
    browser.cycleCount = state.cycle_count;
    browser.graph = state.causal_graph?.models || state.causal_models || [];
    browser.history = state.recent_cycles || [];
    browser.cycles = (state.self_tuned_metrics?.recent_accuracy || []).map((accuracy) => ({ accuracy }));
    browser.thresholds = state.thresholds || browser.thresholds;
    browser.lastDelta = state.self_tuned_metrics?.last_delta || {};
    browser.evictions = state.memory?.evictions || 0;
    els.status.textContent = `CLOUD ORGANISM: LIVE (Cycle #${state.cycle_count})`;
    els.mode.textContent = "CLOUD TELEMETRY";
    els.mcpLabel.textContent = state.mcp_connected ? "EPISTEMEMCP TRACE" : "MCP FALLBACK";
    $(".mcp-indicator").classList.toggle("connected", state.mcp_connected);
    els.toggle.disabled = true;
    els.toggle.title = "Cloud cycles run through the scheduled GitHub Actions workflow.";
    els.topicInput.disabled = true;
    els.topicInput.placeholder = "Inject a topic through workflow_dispatch";
    els.topicSubmit.disabled = true;
    paintMeters(state.memory || {});
    paintThoughts(browser.history);
    paintGraph(browser.graph);
    paintMetrics(state.memory || {});
    els.cycleTime.textContent = state.last_heartbeat_at;
    els.cycleMode.textContent = `CLOUD HEARTBEAT · CYCLE #${state.cycle_count}`;
    els.footerStorage.textContent = "LIVE CLOUD TELEMETRY · PUBLIC STATE";
    els.footerStorage.classList.remove("diagnostic");
  }

  function paintToggle(enabled) {
    els.toggle.setAttribute("aria-pressed", String(enabled));
    els.toggle.classList.toggle("paused", !enabled);
    els.toggle.classList.toggle("is-running", enabled);
    els.toggleIcon.textContent = enabled ? "Ⅱ" : "▶";
    els.toggleLabel.textContent = enabled ? "PAUSE HEARTBEAT" : "RESUME HEARTBEAT";
    els.cycleMode.textContent = enabled ? "Autonomous cycle active" : "Heartbeat paused";
  }

  function paintMeters(memory) {
    const l1 = memory.l1_items || 0;
    const l1max = memory.l1_max_items || MAX_L1;
    const l2 = memory.l2_bytes || 0;
    const l2max = memory.l2_max_bytes || MAX_L2_BYTES;
    const cycles = memory.l3_cycles || browser.cycles.length;
    els.l1Label.textContent = `${l1} / ${l1max}`;
    els.l2Label.textContent = `${(l2 / 1048576).toFixed(l2 > 1048576 ? 1 : 2)} / ${(l2max / 1048576).toFixed(0)} MB`;
    els.l3Label.textContent = `${cycles} cycles`;
    els.l1Meter.style.width = `${Math.min(100, (l1 / l1max) * 100)}%`;
    els.l2Meter.style.width = `${Math.min(100, (l2 / l2max) * 100)}%`;
    els.l3Meter.style.width = `${Math.min(100, (cycles / 100) * 100)}%`;
    els.evictions.textContent = memory.evictions || browser.evictions;
  }

  function paintThoughts(items) {
    if (!items.length) {
      els.stream.innerHTML = '<div class="stream-empty"><span class="empty-star">✳</span><p>Curiosity queue is ready.</p><small>The VM will investigate its first topic.</small></div>';
      els.cycleTime.textContent = "Awaiting first cycle";
      return;
    }
    els.stream.innerHTML = "";
    const visibleItems = browser.mode === "cloud" ? items : items.slice(0, 12);
    visibleItems.forEach((item, index) => {
      const thought = document.createElement("article");
      thought.className = "thought-item";
      const model = item.model || {};
      const accuracy = Number(item.accuracy ?? model.confidence ?? 0);
      const timestamp = item.timestamp ? new Date(item.timestamp).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "NOW";
      thought.innerHTML = `<div class="thought-meta"><strong>HEARTBEAT ${String((browser.cycleCount - index) || index + 1).padStart(3, "0")}</strong><span>${timestamp}</span></div><h3></h3><p></p><div class="thought-tags"><span></span><span></span></div>`;
      thought.querySelector("h3").textContent = item.topic || "Investigation complete";
      thought.querySelector("p").textContent = item.answer || model.mechanism || "Causal model recorded.";
      thought.querySelector(".thought-tags span:first-child").textContent = `${Math.round(accuracy * 100)}% CONF`;
      thought.querySelector(".thought-tags span:last-child").textContent = item.mode || model.source || "SIMULATION";
      const trace = item.reasoning_trace || item.trace;
      if (Array.isArray(trace) && trace.length) {
        const details = document.createElement("details");
        details.className = "reasoning-trace";
        const summary = document.createElement("summary");
        summary.textContent = `INSPECT REASONING TRACE · ${trace.length} STEPS`;
        const content = document.createElement("pre");
        content.textContent = trace.map((step) => {
          const label = step.step || "Reasoning";
          return `${label}\n${JSON.stringify(step, null, 2)}`;
        }).join("\n\n");
        details.append(summary, content);
        thought.append(details);
      }
      els.stream.append(thought);
    });
    const last = items[0];
    els.cycleTime.textContent = last.topic || "Heartbeat complete";
    els.cycleMode.textContent = `${Math.round(Number(last.accuracy || 0) * 100)}% estimated cycle accuracy`;
  }

  function paintMetrics(memory) {
    const recent = browser.cycles.slice(-20).map((cycle) => Number(cycle.accuracy || 0));
    const average = recent.length ? recent.reduce((sum, value) => sum + value, 0) / recent.length : null;
    els.accuracyValue.textContent = average === null ? "—" : `${Math.round(average * 100)}%`;
    els.accuracyCaption.textContent = recent.length ? `${recent.length} OBSERVATIONS` : "Waiting for observations";
    els.searchThreshold.textContent = Number(browser.thresholds.search || 0).toFixed(2);
    els.collapseThreshold.textContent = Number(browser.thresholds.collapse || 0).toFixed(2);
    const changes = Object.entries(browser.lastDelta || {}).filter(([, value]) => Number(value) !== 0);
    els.delta.textContent = changes.length
      ? changes.map(([key, value]) => `${key === "search" ? "search" : "collapse"} ${Number(value) > 0 ? "+" : ""}${Number(value).toFixed(2)}`).join(" · ")
      : browser.cycles.length ? "No threshold change" : "No changes yet";
    els.evictions.textContent = memory.evictions || browser.evictions;
    drawChart(recent);
  }

  function setupCanvas(canvas) {
    const rect = canvas.getBoundingClientRect();
    const ratio = window.devicePixelRatio || 1;
    const width = Math.max(1, Math.floor(rect.width * ratio));
    const height = Math.max(1, Math.floor(rect.height * ratio));
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
    const context = canvas.getContext("2d");
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    return { context, width: rect.width, height: rect.height };
  }

  function paintGraph(models) {
    els.graphEmpty.style.display = models.length ? "none" : "flex";
    els.graphCount.textContent = `${models.length} MODEL${models.length === 1 ? "" : "S"}`;
    els.graphModelIndex.style.display = models.length ? "block" : "none";
    els.graphModelIndex.querySelector("summary").textContent = `ALL CAUSAL MODELS · ${models.length}`;
    els.graphModelList.replaceChildren();
    models.forEach((model) => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = `${model.cause} → ${model.mechanism} → ${model.effect}`;
      button.addEventListener("click", () => showGraphModelDetail(model));
      els.graphModelList.append(button);
    });
    drawGraph();
  }

  function showGraphModelDetail(model) {
    els.detail.innerHTML = '<span class="detail-label">MODEL INSPECTOR · FULL CAUSAL CHAIN</span><span class="detail-text"></span><span class="detail-source"></span>';
    els.detail.querySelector(".detail-text").textContent = `${model.cause} → ${model.mechanism} → ${model.effect}`;
    els.detail.querySelector(".detail-source").textContent = `${model.source || "unknown source"} · ${Math.round(Number(model.confidence || 0) * 100)}% confidence`;
  }

  function drawGraph() {
    if (!graphContext) return;
    const { context: ctx, width, height } = setupCanvas(els.graph);
    ctx.clearRect(0, 0, width, height);
    ctx.save();
    ctx.translate(width / 2, height / 2);
    ctx.scale(browser.scale, browser.scale);
    ctx.translate(-width / 2, -height / 2);
    const models = browser.graph.slice(0, 4);
    if (!models.length) {
      ctx.restore();
      return;
    }
    const columnX = [width * 0.19, width * 0.5, width * 0.81];
    const rowGap = Math.min(125, (height - 72) / Math.max(1, models.length));
    const nodeWidth = Math.min(156, width * 0.27);
    const nodeHeight = 62;
    models.forEach((model, index) => {
      const defaultY = 38 + rowGap * index;
      if (!browser.positions[index]) {
        browser.positions[index] = [columnX[0], defaultY, columnX[1], defaultY, columnX[2], defaultY];
      }
      const positions = browser.positions[index];
      const labels = [
        { text: model.cause, color: "#70a6ff", tint: "rgba(34, 62, 96, .72)" },
        { text: model.mechanism, color: "#ba9bff", tint: "rgba(58, 46, 83, .72)" },
        { text: model.effect, color: "#66e4d1", tint: "rgba(26, 65, 60, .72)" },
      ];
      ctx.strokeStyle = "rgba(111, 152, 175, .38)";
      ctx.lineWidth = 1;
      for (let link = 0; link < 2; link += 1) {
        const x1 = positions[link * 2] + nodeWidth / 2;
        const y1 = positions[link * 2 + 1] + nodeHeight / 2;
        const x2 = positions[(link + 1) * 2] - nodeWidth / 2;
        const y2 = positions[(link + 1) * 2 + 1] + nodeHeight / 2;
        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.bezierCurveTo(x1 + 18, y1, x2 - 18, y2, x2, y2);
        ctx.stroke();
        ctx.fillStyle = "#829daf";
        ctx.beginPath();
        ctx.moveTo(x2, y2);
        ctx.lineTo(x2 - 5, y2 - 3);
        ctx.lineTo(x2 - 5, y2 + 3);
        ctx.closePath();
        ctx.fill();
      }
      labels.forEach((label, nodeIndex) => {
        const x = positions[nodeIndex * 2];
        const y = positions[nodeIndex * 2 + 1];
        const left = x - nodeWidth / 2;
        const top = y;
        ctx.beginPath();
        ctx.roundRect(left, top, nodeWidth, nodeHeight, 5);
        ctx.fillStyle = label.tint;
        ctx.fill();
        ctx.strokeStyle = browser.selected?.modelIndex === index && browser.selected?.nodeIndex === nodeIndex ? label.color : "rgba(97, 121, 145, .48)";
        ctx.lineWidth = browser.selected?.modelIndex === index && browser.selected?.nodeIndex === nodeIndex ? 1.5 : 1;
        ctx.stroke();
        ctx.fillStyle = label.color;
        ctx.font = "8px 'DM Mono', monospace";
        ctx.fillText(["CAUSE", "MECHANISM", "EFFECT"][nodeIndex], left + 8, top + 13);
        ctx.fillStyle = "#d1dae5";
        ctx.font = "9px 'DM Sans', sans-serif";
        const lines = wrapText(ctx, label.text || "Model detail unavailable", nodeWidth - 16, 2);
        lines.forEach((line, lineIndex) => ctx.fillText(line, left + 8, top + 29 + lineIndex * 12));
      });
    });
    ctx.restore();
  }

  function wrapText(ctx, text, maxWidth, maxLines) {
    const words = String(text).split(/\s+/);
    const lines = [];
    let line = "";
    for (const word of words) {
      const attempt = line ? `${line} ${word}` : word;
      if (line && ctx.measureText(attempt).width > maxWidth) {
        lines.push(line);
        line = word;
        if (lines.length === maxLines) break;
      } else line = attempt;
    }
    if (lines.length < maxLines && line) lines.push(line);
    if (lines.length === maxLines && words.join(" ").length > lines.join(" ").length) {
      const last = lines[maxLines - 1];
      lines[maxLines - 1] = `${last.slice(0, Math.max(1, last.length - 1))}…`;
    }
    return lines;
  }

  function drawChart(values) {
    if (!chartContext) return;
    const { context: ctx, width, height } = setupCanvas(els.accuracyChart);
    ctx.clearRect(0, 0, width, height);
    ctx.strokeStyle = "rgba(117, 139, 162, .15)";
    ctx.lineWidth = 1;
    [0.25, 0.5, 0.75].forEach((fraction) => {
      ctx.beginPath();
      ctx.moveTo(0, height * fraction);
      ctx.lineTo(width, height * fraction);
      ctx.stroke();
    });
    if (!values.length) return;
    const points = values.map((value, index) => ({
      x: values.length === 1 ? width / 2 : 4 + (index / (values.length - 1)) * (width - 8),
      y: height - 7 - Math.max(0, Math.min(1, value)) * (height - 14),
    }));
    const gradient = ctx.createLinearGradient(0, 0, 0, height);
    gradient.addColorStop(0, "rgba(102, 228, 209, .22)");
    gradient.addColorStop(1, "rgba(102, 228, 209, 0)");
    ctx.beginPath();
    ctx.moveTo(points[0].x, height);
    points.forEach((point) => ctx.lineTo(point.x, point.y));
    ctx.lineTo(points[points.length - 1].x, height);
    ctx.closePath();
    ctx.fillStyle = gradient;
    ctx.fill();
    ctx.beginPath();
    points.forEach((point, index) => index ? ctx.lineTo(point.x, point.y) : ctx.moveTo(point.x, point.y));
    ctx.strokeStyle = "#66e4d1";
    ctx.lineWidth = 1.7;
    ctx.stroke();
    const last = points[points.length - 1];
    ctx.beginPath();
    ctx.arc(last.x, last.y, 3, 0, Math.PI * 2);
    ctx.fillStyle = "#66e4d1";
    ctx.fill();
  }

  function graphPointerDown(event) {
    const rect = els.graph.getBoundingClientRect();
    const point = [event.clientX - rect.left, event.clientY - rect.top];
    const nodeWidth = Math.min(156, rect.width * 0.27);
    const nodeHeight = 62;
    const graphPoint = [
      (point[0] - rect.width / 2) / browser.scale + rect.width / 2,
      (point[1] - rect.height / 2) / browser.scale + rect.height / 2,
    ];
    for (let modelIndex = 0; modelIndex < Math.min(browser.graph.length, 4); modelIndex += 1) {
      for (let nodeIndex = 0; nodeIndex < 3; nodeIndex += 1) {
        const nodeX = browser.positions[modelIndex]?.[nodeIndex * 2];
        const nodeY = browser.positions[modelIndex]?.[nodeIndex * 2 + 1];
        if (nodeX !== undefined && Math.abs(graphPoint[0] - nodeX) <= nodeWidth / 2 && graphPoint[1] >= nodeY && graphPoint[1] <= nodeY + nodeHeight) {
          browser.dragIndex = modelIndex * 3 + nodeIndex;
          browser.dragPoint = graphPoint;
          browser.selected = { modelIndex, nodeIndex };
          showModelDetail(browser.graph[modelIndex], nodeIndex);
          els.graph.setPointerCapture(event.pointerId);
          drawGraph();
          return;
        }
      }
    }
  }

  function graphPointerMove(event) {
    if (browser.dragIndex < 0 || !browser.dragPoint) return;
    const rect = els.graph.getBoundingClientRect();
    const point = [
      (event.clientX - rect.left - rect.width / 2) / browser.scale + rect.width / 2,
      (event.clientY - rect.top - rect.height / 2) / browser.scale + rect.height / 2,
    ];
    const modelIndex = Math.floor(browser.dragIndex / 3);
    const nodeIndex = browser.dragIndex % 3;
    const offset = nodeIndex * 2;
    browser.positions[modelIndex][offset] += point[0] - browser.dragPoint[0];
    browser.positions[modelIndex][offset + 1] += point[1] - browser.dragPoint[1];
    browser.dragPoint = point;
    drawGraph();
  }

  function showModelDetail(model, nodeIndex) {
    const labels = ["CAUSE", "MECHANISM", "EFFECT"];
    const value = [model.cause, model.mechanism, model.effect][nodeIndex];
    const source = model.source || "unknown source";
    els.detail.innerHTML = `<span class="detail-label">MODEL INSPECTOR · ${labels[nodeIndex]}</span><span class="detail-text"></span><span class="detail-source"></span>`;
    els.detail.querySelector(".detail-text").textContent = value || "No description";
    els.detail.querySelector(".detail-source").textContent = `${source} · ${Math.round(Number(model.confidence || 0) * 100)}% confidence`;
  }

  async function pruneMemory() {
    try {
      if (browser.mode === "server") {
        await localApi("memory/prune", {});
        await refreshServer();
      } else {
        const count = await pruneBrowserCache();
        browser.evictions += count;
        renderBrowser();
      }
    } catch (error) {
      showDiagnostic(`Memory prune failed: ${error.message}`);
    }
  }

  async function initialize() {
    graphContext = els.graph.getContext("2d");
    chartContext = els.accuracyChart.getContext("2d");
    try {
      browser.db = await openDatabase();
    } catch (error) {
      showDiagnostic(`IndexedDB unavailable; session cache active: ${error.message}`);
    }
    await loadL3();
    let cloudAvailable = false;
    try {
      await loadCloudTelemetry();
      cloudAvailable = true;
    } catch {
      cloudAvailable = false;
    }
    if (await probeLocalRuntime()) {
      try {
        await refreshServer();
        setInterval(() => refreshServer().catch((error) => {
          showDiagnostic(`Local runtime refresh failed: ${error.message}`);
        }), 5000);
      } catch (error) {
        showDiagnostic(`Local runtime disconnected: ${error.message}`);
        browser.mode = "browser";
        renderBrowser();
      }
    } else if (cloudAvailable) {
      renderCloud();
      setInterval(async () => {
        try {
          await loadCloudTelemetry();
          if (browser.mode === "cloud") renderCloud();
        } catch (error) {
          showDiagnostic(`Cloud telemetry refresh failed: ${error.message}`);
        }
      }, 60000);
    } else {
      renderBrowser();
      if (browser.enabled) {
        runBrowserCycle();
        browser.interval = setInterval(runBrowserCycle, 15000);
      }
    }
    if ("serviceWorker" in navigator && location.protocol !== "file:") {
      navigator.serviceWorker.register("./sw.js").catch((error) => {
        showDiagnostic(`Offline shell could not be installed: ${error.message}`);
      });
    }
  }

  els.toggle.addEventListener("click", toggleHeartbeat);
  els.topicForm.addEventListener("submit", submitTopic);
  els.prune.addEventListener("click", pruneMemory);
  $("#fit-graph").addEventListener("click", () => {
    browser.positions = [];
    drawGraph();
  });
  els.graph.addEventListener("pointerdown", graphPointerDown);
  els.graph.addEventListener("pointermove", graphPointerMove);
  els.graph.addEventListener("pointerup", () => {
    browser.dragIndex = -1;
    browser.dragPoint = null;
  });
  els.graph.addEventListener("pointercancel", () => {
    browser.dragIndex = -1;
    browser.dragPoint = null;
  });
  els.graph.addEventListener("wheel", (event) => {
    event.preventDefault();
    browser.scale = Math.max(0.8, Math.min(1.3, browser.scale + (event.deltaY < 0 ? 0.03 : -0.03)));
    drawGraph();
  }, { passive: false });
  window.addEventListener("resize", () => {
    drawGraph();
    drawChart(browser.cycles.slice(-20).map((cycle) => cycle.accuracy));
  });
  initialize();
})();

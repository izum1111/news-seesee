const PLUGIN = "astrbot_plugin_message_trace";
const API = `/api/plug/${PLUGIN}`;

const state = {
  messages: [],
  selected: null,
  tab: "context",
  detail: {},
  clearArmed: false,
  clearTimer: null,
  busy: false,
  provenancePopups: [],
  provenancePopupSeq: 0,
};

const $ = (id) => document.getElementById(id);

function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString();
}

function fmtClock(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleTimeString();
}

function dateKey(ts) {
  if (!ts) return "unknown";
  const date = new Date(ts * 1000);
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function dateLabel(key) {
  if (key === "unknown") return "未知日期";
  const today = dateKey(Date.now() / 1000);
  const yesterday = dateKey(Date.now() / 1000 - 86400);
  if (key === today) return "今天";
  if (key === yesterday) return "昨天";
  return key;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function setStatus(message) {
  $("health").textContent = message;
}

function setBusy(busy, message = "") {
  state.busy = busy;
  ["refresh", "export", "clear"].forEach((id) => {
    const button = $(id);
    if (button) button.disabled = busy;
  });
  if (message) setStatus(message);
}

async function runAction(message, action) {
  if (state.busy) return;
  setBusy(true, message);
  try {
    await action();
  } catch (error) {
    showError(error);
  } finally {
    setBusy(false);
  }
}

async function apiGet(path) {
  const { endpoint, params, url } = buildRequest(path);
  if (canUseBridge()) {
    return window.AstrBotPluginPage.apiGet(endpoint, params);
  }
  const res = await fetch(url, {
    cache: "no-store",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
  });
  return parseApiResponse(res);
}

async function apiPost(path, body) {
  const { endpoint, url } = buildRequest(path);
  if (canUseBridge()) {
    return window.AstrBotPluginPage.apiPost(endpoint, body || {});
  }
  const res = await fetch(url, {
    method: "POST",
    cache: "no-store",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  return parseApiResponse(res);
}

function canUseBridge() {
  return Boolean(window.parent !== window && window.AstrBotPluginPage?.apiGet);
}

function buildRequest(path) {
  const [rawPath, rawQuery = ""] = String(path || "").split("?");
  const endpoint = rawPath.replace(/^\/+/, "");
  const params = Object.fromEntries(new URLSearchParams(rawQuery));
  params._ts = String(Date.now());
  const url = new URL(`${API}/${endpoint}`, window.location.origin);
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null) url.searchParams.set(key, String(value));
  });
  return { endpoint, params, url: url.toString() };
}

async function parseApiResponse(res) {
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    throw new Error(`接口返回非 JSON：HTTP ${res.status}`);
  }
  if (!res.ok) {
    if (res.status === 401) throw new Error("API 未授权：请从 AstrBot Dashboard 的插件页面打开。");
    throw new Error(data.message || `请求失败：HTTP ${res.status}`);
  }
  if (data.status !== "ok") throw new Error(data.message || "请求失败");
  return data.data;
}

async function refresh() {
  setStatus("加载中");
  const q = encodeURIComponent($("search").value.trim());
  const [overview, messages] = await Promise.all([
    apiGet("/overview"),
    apiGet(`/messages?page=1&page_size=50&q=${q}`),
  ]);
  state.messages = messages.items || [];
  renderStats(overview);
  renderMessages();
  const latest = state.messages[0] ? fmtTime(state.messages[0].sent_at || state.messages[0].created_at) : "-";
  setStatus(`已连接，${state.messages.length}/${messages.total || 0} 条，最新 ${latest}`);
  if (state.messages[0]) {
    try {
      await selectMessage(state.messages[0].id);
    } catch (error) {
      state.detail = {};
      $("flow-list").innerHTML = `<div class="empty">详情加载失败</div>`;
      renderDetail();
      setStatus(`列表已刷新，详情加载失败：${error.message || "请求失败"}`);
    }
  } else {
    state.selected = null;
    state.detail = {};
    $("flow-list").innerHTML = `<div class="empty">暂无流程节点</div>`;
    renderDetail();
  }
}

function renderStats(data) {
  const items = [
    ["消息", data.total_messages],
    ["LLM", data.llm_messages],
    ["发送出口", data.outbound_messages],
    ["主动发送", data.session_sends],
    ["工具", data.tool_calls],
    ["记忆", data.memory_injections],
    ["溯源", data.semantic_provenance_runs],
    ["未知上下文", data.unknown_context_segments],
  ];
  $("stats").innerHTML = items
    .map(([label, value]) => `<div class="stat"><strong>${value ?? 0}</strong><span>${label}</span></div>`)
    .join("");
}

function renderMessages() {
  if (!state.messages.length) {
    $("message-list").innerHTML = `<div class="empty">暂无追踪消息</div>`;
    return;
  }
  const groups = groupMessagesByDay(state.messages);
  $("message-list").innerHTML = groups
    .map((group, index) => {
      const hasSelected = group.items.some((item) => item.id === state.selected);
      const open = index === 0 || hasSelected ? " open" : "";
      return `<details class="message-day"${open}>
        <summary><span>${escapeHtml(dateLabel(group.key))}</span><span class="group-count">${group.items.length}</span></summary>
        ${group.items.map(renderMessageItem).join("")}
      </details>`;
    })
    .join("");
  document.querySelectorAll(".message-item").forEach((button) => {
    button.addEventListener("click", () => {
      resetClearConfirm();
      runAction("加载详情中", () => selectMessage(button.dataset.id));
    });
  });
}

function groupMessagesByDay(messages) {
  const groups = [];
  const byKey = new Map();
  messages.forEach((item) => {
    const key = dateKey(item.sent_at || item.created_at);
    if (!byKey.has(key)) {
      const group = { key, items: [] };
      byKey.set(key, group);
      groups.push(group);
    }
    byKey.get(key).items.push(item);
  });
  return groups;
}

function renderMessageItem(item) {
  const active = state.selected === item.id ? " active" : "";
  const output = item.output?.plain_text || item.trigger?.outline || item.trigger?.message || "(空消息)";
  return `<button class="message-item${active}" type="button" data-id="${escapeHtml(item.id)}">
    <div class="message-top"><span>${escapeHtml(fmtClock(item.sent_at || item.created_at))}</span><span class="badge sent">${escapeHtml(item.status || "sent")}</span></div>
    <div class="message-text">${escapeHtml(output).slice(0, 220)}</div>
    <div class="meta-line"><span>${escapeHtml(item.platform?.name || "-")}</span><span>${escapeHtml(item.source || "-")} · ctx ${item.summary?.context_count || 0} / tools ${item.summary?.tool_call_count || 0}</span></div>
  </button>`;
}

async function selectMessage(id) {
  state.selected = id;
  state.provenancePopups = [];
  renderProvenancePopups();
  renderMessages();
  const [message, flow, context, plugins, exported, provenance] = await Promise.all([
    apiGet(`/message?id=${encodeURIComponent(id)}`),
    apiGet(`/flow?id=${encodeURIComponent(id)}`),
    apiGet(`/context?id=${encodeURIComponent(id)}`),
    apiGet(`/plugins?id=${encodeURIComponent(id)}`),
    apiPost("/export", { id }),
    apiGet(`/provenance?id=${encodeURIComponent(id)}`),
  ]);
  state.detail = { message, flow, context, plugins, exported, provenance };
  renderFlow(flow.nodes || []);
  renderDetail();
}

function renderFlow(nodes) {
  if (!nodes.length) {
    $("flow-list").innerHTML = `<div class="empty">暂无流程节点</div>`;
    return;
  }
  const groups = groupFlowNodes(nodes);
  $("flow-list").innerHTML = groups
    .map((group) => `<details class="flow-group" open><summary><span>${escapeHtml(group.label)}</span><span class="group-count">${group.nodes.length}</span></summary>${group.nodes.map(renderFlowNode).join("")}</details>`)
    .join("");
}

function renderFlowNode(node) {
  return `<article class="flow-node">
    <div class="node-top"><div class="node-title">${escapeHtml(node.stage || node.event_type)}</div><span class="badge">${escapeHtml(node.status || "ok")}</span></div>
    <div class="node-summary">${escapeHtml(node.summary || "")}</div>
    <div class="meta-line"><span>${escapeHtml(fmtTime(node.timestamp))}</span><span>${node.duration_ms || 0}ms</span></div>
  </article>`;
}

function groupFlowNodes(nodes) {
  const buckets = [
    { key: "input", label: "输入与路由", nodes: [] },
    { key: "plugin", label: "插件处理", nodes: [] },
    { key: "llm", label: "模型与 Agent", nodes: [] },
    { key: "tool", label: "工具调用", nodes: [] },
    { key: "send", label: "结果与发送", nodes: [] },
    { key: "other", label: "其他事件", nodes: [] },
  ];
  const byKey = new Map(buckets.map((bucket) => [bucket.key, bucket]));
  nodes.forEach((node) => byKey.get(flowBucketKey(node)).nodes.push(node));
  return buckets.filter((bucket) => bucket.nodes.length);
}

function flowBucketKey(node) {
  const text = `${node.stage || ""} ${node.event_type || ""}`.toLowerCase();
  if (text.includes("adapter") || text.includes("input") || text.includes("waiting") || text.includes("route")) return "input";
  if (text.includes("plugin") || text.includes("handler") || text.includes("hook")) return "plugin";
  if (text.includes("tool") || text.includes("func")) return "tool";
  if (text.includes("llm") || text.includes("agent") || text.includes("provider")) return "llm";
  if (text.includes("decorat") || text.includes("send") || text.includes("sent") || text.includes("result")) return "send";
  return "other";
}

function renderDetail() {
  const panel = $("detail-panel");
  if (!state.selected) {
    panel.innerHTML = `<div class="empty">选择一条消息查看详情</div>`;
    return;
  }
  if (state.tab === "context") renderContext(panel);
  else if (state.tab === "tools") renderTools(panel);
  else if (state.tab === "plugins") renderPlugins(panel);
  else if (state.tab === "provenance") renderProvenance(panel);
  else {
    panel.innerHTML = state.detail.exported
      ? `<pre>${escapeHtml(JSON.stringify(state.detail.exported, null, 2))}</pre>`
      : `<div class="empty">点击导出生成当前 JSON</div>`;
  }
}

function renderContext(panel) {
  const groups = state.detail.context || {};
  const labels = {
    system_prompt: "System Prompt",
    current_user_input: "当前输入",
    short_term_memory: "短期会话",
    group_short_term_memory: "群聊上下文",
    long_term_memory: "长期记忆",
    tool_results: "工具结果",
    plugin_static_instructions: "插件静态指令",
    unknown: "未知来源",
  };
  const html = Object.entries(labels)
    .map(([key, label]) => {
      const items = groups[key] || [];
      if (!items.length) return "";
      const groupOpen = key === "short_term_memory" || key === "group_short_term_memory" ? "" : " open";
      return `<details class="context-group"${groupOpen}>
        <summary><span>${label}</span><span class="group-count">${items.length}</span></summary>
        ${items.map(renderContextItem).join("")}
      </details>`;
    })
    .join("");
  panel.innerHTML = html || `<div class="empty">暂无上下文快照</div>`;
}

function renderContextItem(item) {
  const content = typeof item.content === "string" ? item.content : JSON.stringify(item.content, null, 2);
  return `<details class="context-card">
    <summary>${escapeHtml(item.source_plugin || "unknown")} · ${item.char_count || 0} 字</summary>
    <div class="context-meta">${escapeHtml(item.location)} #${item.index} · 置信度 ${item.confidence || 0}</div>
    <pre>${escapeHtml(content)}</pre>
  </details>`;
}

function renderTools(panel) {
  const tools = state.detail.exported?.tool_calls || [];
  if (!tools.length) {
    panel.innerHTML = `<div class="empty">暂无工具调用</div>`;
    return;
  }
  panel.innerHTML = tools
    .map((item) => `<article class="tool-card"><div class="node-top"><strong>${escapeHtml(item.tool?.name || "unknown")}</strong><span class="badge">${escapeHtml(item.status || "")}</span></div><pre>${escapeHtml(JSON.stringify({ args: item.args, result: item.result }, null, 2))}</pre></article>`)
    .join("");
}

function renderPlugins(panel) {
  const items = state.detail.plugins?.items || [];
  if (!items.length) {
    panel.innerHTML = `<div class="empty">暂无插件 diff</div>`;
    return;
  }
  panel.innerHTML = items.map((item) => `<pre>${escapeHtml(JSON.stringify(item, null, 2))}</pre>`).join("");
}

function renderProvenance(panel) {
  const result = state.detail.provenance?.result;
  if (!result) {
    panel.innerHTML = `<div class="provenance-actions">
      <p class="hint">语义溯源会基于当前 trace 的上下文、工具、插件 diff 和最终输出进行本地混合评分；结果是疑似影响来源，不代表模型内部真实因果链路。</p>
      <div class="inline-controls">
        <input id="prov-mode" type="hidden" value="standard" />
        <div class="mode-segment" id="prov-mode-group" aria-label="语义溯源模式">
          <button class="mode-choice" type="button" data-mode="quick" data-tip="快速：候选更少、分块更短，适合先粗看来源排序。">快速</button>
          <button class="mode-choice active" type="button" data-mode="standard" data-tip="标准：平衡覆盖率和噪声，默认用于日常排查。">标准</button>
          <button class="mode-choice" type="button" data-mode="deep" data-tip="深度：保留更多候选并启用干扰项交叉检查，适合一次性仔细审计。">深度</button>
        </div>
        <input id="prov-topk" type="number" min="1" max="20" value="5" />
        <button id="prov-run" type="button">开始语义溯源</button>
      </div>
    </div>`;
    initProvenanceModeControls();
    $("prov-run").addEventListener("click", () => runProvenance(false));
    return;
  }
  const summary = result.summary || {};
  panel.innerHTML = `<section class="provenance-summary">
    <div class="stat"><strong>${Math.round((summary.overall_confidence || 0) * 100)}%</strong><span>总体置信度</span></div>
    <div class="stat"><strong>${summary.source_count || 0}</strong><span>来源</span></div>
    <div class="stat"><strong>${summary.claim_count || 0}</strong><span>Claims</span></div>
    <div class="stat"><strong>${summary.explained_claim_count || 0}</strong><span>已解释</span></div>
  </section>
  <div class="inline-controls">
    <button id="prov-rerun" type="button">重新分析</button>
    <button id="prov-copy" type="button">复制 JSON</button>
  </div>
  <h3>Top Sources</h3>
  ${renderTopSources(result.top_sources || [])}
  <h3>Claims</h3>
  ${renderClaims(result.claims || [])}
  <h3>未归因 / 风险</h3>
  ${renderUnattributed(result.unattributed_claims || [], result.warnings || [])}`;
  $("prov-rerun").addEventListener("click", () => runProvenance(true));
  $("prov-copy").addEventListener("click", () =>
    copyJson(JSON.stringify(result, null, 2), `semantic-provenance-${state.selected || "result"}.json`, result),
  );
  initProvenanceEvidence(result);
}

function renderTopSources(sources) {
  if (!sources.length) return `<div class="empty">暂无来源</div>`;
  return sources
    .map((source, sourceIndex) => `<article class="source-card">
      <div class="node-top"><strong>${escapeHtml(source.source_type)} · ${escapeHtml(source.category)}</strong><span class="badge">${Math.round((source.final_score || 0) * 100)}%</span></div>
      <div class="context-meta">${escapeHtml(source.source_plugin || "unknown")} · ${escapeHtml(source.location || "")}</div>
      <p>${escapeHtml(source.reason || "")}</p>
      ${(source.evidence_spans || [])
        .map(
          (span, spanIndex) => `<button class="evidence-span" type="button" data-source-index="${sourceIndex}" data-span-index="${spanIndex}">
            <span>${escapeHtml(span.text || "")}</span>
            <small>点击查看附近文本</small>
          </button>`,
        )
        .join("")}
      <div class="meta-line"><span>支持 ${escapeHtml((source.supported_claims || []).join(", "))}</span><span>${escapeHtml(source.confidence || "low")}</span></div>
      ${source.uncertainty ? `<div class="context-meta">不确定性：${escapeHtml(source.uncertainty)}</div>` : ""}
    </article>`)
    .join("");
}

function renderClaims(claims) {
  if (!claims.length) return `<div class="empty">暂无 claim</div>`;
  return claims
    .map((claim) => `<article class="claim-card"><div class="node-top"><strong>${escapeHtml(claim.claim_id)} · ${escapeHtml(claim.type)}</strong><span class="badge">${escapeHtml(claim.attribution_status)}</span></div><p>${escapeHtml(claim.text)}</p></article>`)
    .join("");
}

function renderUnattributed(items, warnings) {
  const blocks = [];
  if (items.length) {
    blocks.push(items.map((item) => `<article class="claim-card"><strong>${escapeHtml(item.status)}</strong><p>${escapeHtml(item.text)}</p><div class="context-meta">${escapeHtml(item.reason || "")}</div></article>`).join(""));
  }
  if (warnings.length) {
    blocks.push(`<ul class="warnings">${warnings.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>`);
  }
  return blocks.join("") || `<div class="empty">暂无未归因 claim</div>`;
}

function initProvenanceModeControls() {
  const input = $("prov-mode");
  document.querySelectorAll(".mode-choice").forEach((button) => {
    button.addEventListener("click", () => {
      input.value = button.dataset.mode || "standard";
      document.querySelectorAll(".mode-choice").forEach((item) => item.classList.toggle("active", item === button));
    });
    button.addEventListener("mouseenter", () => showModeTip(button));
    button.addEventListener("focus", () => showModeTip(button));
    button.addEventListener("mouseleave", hideModeTip);
    button.addEventListener("blur", hideModeTip);
  });
}

function showModeTip(button) {
  let tip = $("mode-tip");
  if (!tip) {
    tip = document.createElement("div");
    tip.id = "mode-tip";
    tip.className = "hover-tip";
    document.body.appendChild(tip);
  }
  tip.textContent = button.dataset.tip || "";
  const rect = button.getBoundingClientRect();
  const width = Math.min(280, window.innerWidth - 24);
  tip.style.maxWidth = `${width}px`;
  tip.style.left = `${Math.min(window.innerWidth - width - 12, Math.max(12, rect.left))}px`;
  tip.style.top = `${Math.min(window.innerHeight - 90, rect.bottom + 8)}px`;
  tip.classList.add("show");
}

function hideModeTip() {
  $("mode-tip")?.classList.remove("show");
}

function initProvenanceEvidence(result) {
  document.querySelectorAll(".evidence-span").forEach((button) => {
    button.addEventListener("click", () => {
      const source = (result.top_sources || [])[Number(button.dataset.sourceIndex)] || {};
      const span = (source.evidence_spans || [])[Number(button.dataset.spanIndex)] || {};
      openProvenancePopup(source, span);
    });
  });
}

function openProvenancePopup(source, span) {
  const popupText = buildPopupContext(source, span);
  state.provenancePopupSeq += 1;
  state.provenancePopups.push({
    id: `prov-popup-${state.provenancePopupSeq}`,
    title: `${source.source_plugin || "unknown"} · ${source.location || source.category || "source"}`,
    meta: `${source.source_type || "source"} · ${source.category || "unknown"}`,
    text: popupText.text,
    highlightStart: popupText.highlightStart,
    highlightEnd: popupText.highlightEnd,
    x: 34 + ((state.provenancePopupSeq - 1) % 4) * 28,
    y: 78 + ((state.provenancePopupSeq - 1) % 5) * 32,
  });
  renderProvenancePopups();
}

function buildPopupContext(source, span) {
  const context = span.context || {};
  if (context.text) {
    const text = context.text;
    const start = Number.isFinite(context.highlight_start) ? context.highlight_start : 0;
    const end = Number.isFinite(context.highlight_end) ? context.highlight_end : text.length;
    return {
      text,
      highlightStart: Math.max(0, Math.min(text.length, start)),
      highlightEnd: Math.max(0, Math.min(text.length, end)),
    };
  }
  const spanText = span.text || "";
  const preview = source.text_preview || "";
  const index = preview.indexOf(spanText);
  if (preview && spanText && index >= 0) {
    const start = Math.max(0, index - 100);
    const end = Math.min(preview.length, index + spanText.length + 100);
    return {
      text: preview.slice(start, end),
      highlightStart: index - start,
      highlightEnd: index - start + spanText.length,
    };
  }
  if (preview && spanText && preview !== spanText) {
    const text = `${preview}\n\n命中片段：${spanText}`;
    const start = text.length - spanText.length;
    return { text, highlightStart: start, highlightEnd: text.length };
  }
  return { text: spanText || preview, highlightStart: 0, highlightEnd: (spanText || preview).length };
}

function renderProvenancePopups() {
  let layer = $("provenance-popups");
  if (!layer) {
    layer = document.createElement("div");
    layer.id = "provenance-popups";
    layer.className = "floating-layer";
    document.body.appendChild(layer);
  }
  layer.innerHTML = state.provenancePopups
    .map((popup) => {
      const before = popup.text.slice(0, popup.highlightStart);
      const mark = popup.text.slice(popup.highlightStart, popup.highlightEnd);
      const after = popup.text.slice(popup.highlightEnd);
      return `<section class="source-popup" data-popup-id="${escapeHtml(popup.id)}" style="left:${popup.x}px; top:${popup.y}px;">
        <header class="source-popup-head">
          <div><strong>${escapeHtml(popup.title)}</strong><span>${escapeHtml(popup.meta)}</span></div>
          <button class="popup-close" type="button" data-popup-id="${escapeHtml(popup.id)}" aria-label="关闭">×</button>
        </header>
        <p>${escapeHtml(before)}<mark>${escapeHtml(mark)}</mark>${escapeHtml(after)}</p>
      </section>`;
    })
    .join("");
  initPopupControls(layer);
}

function initPopupControls(layer) {
  layer.querySelectorAll(".popup-close").forEach((button) => {
    button.addEventListener("click", () => {
      state.provenancePopups = state.provenancePopups.filter((popup) => popup.id !== button.dataset.popupId);
      renderProvenancePopups();
    });
  });
  layer.querySelectorAll(".source-popup-head").forEach((head) => {
    head.addEventListener("pointerdown", (event) => {
      const popupEl = head.closest(".source-popup");
      const popup = state.provenancePopups.find((item) => item.id === popupEl.dataset.popupId);
      if (!popup || event.target.closest(".popup-close")) return;
      const startX = event.clientX;
      const startY = event.clientY;
      const baseX = popup.x;
      const baseY = popup.y;
      head.setPointerCapture(event.pointerId);
      const move = (moveEvent) => {
        popup.x = Math.max(8, Math.min(window.innerWidth - 220, baseX + moveEvent.clientX - startX));
        popup.y = Math.max(8, Math.min(window.innerHeight - 120, baseY + moveEvent.clientY - startY));
        popupEl.style.left = `${popup.x}px`;
        popupEl.style.top = `${popup.y}px`;
      };
      const stop = () => {
        head.removeEventListener("pointermove", move);
        head.removeEventListener("pointerup", stop);
        head.removeEventListener("pointercancel", stop);
      };
      head.addEventListener("pointermove", move);
      head.addEventListener("pointerup", stop);
      head.addEventListener("pointercancel", stop);
    });
  });
}

async function runProvenance(force = false) {
  const forceRun = force === true;
  const mode = $("prov-mode")?.value || "standard";
  const topK = Number($("prov-topk")?.value || 5);
  await runAction("语义溯源分析中", async () => {
    const data = await apiPost("/provenance", {
      id: state.selected,
      mode,
      top_k: topK,
      force: forceRun,
      options: {
        enable_bm25: true,
        enable_anchor: true,
        enable_llm_judge: false,
        enable_decoys: mode === "deep",
      },
    });
    state.detail.provenance = { result: data.result, status: data.status };
    renderDetail();
    setStatus("语义溯源完成");
  });
}

document.querySelectorAll(".tab").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    state.tab = button.dataset.tab;
    renderDetail();
  });
});

$("refresh").addEventListener("click", () => {
  resetClearConfirm();
  runAction("刷新中", refresh);
});
$("search").addEventListener("input", () => refresh().catch(showError));
$("export").addEventListener("click", async () => {
  resetClearConfirm();
  runAction("导出中", async () => {
    const id = state.selected || "";
    const data = id ? await apiPost("/export", { id }) : await apiPost("/export", {});
    downloadJson(data, exportFilename(id));
    state.tab = "raw";
    document.querySelectorAll(".tab").forEach((item) => item.classList.toggle("active", item.dataset.tab === "raw"));
    state.detail.exported = data;
    renderDetail();
    setStatus("已导出 JSON");
  });
});
$("clear").addEventListener("click", async () => {
  if (!state.clearArmed) {
    armClearConfirm();
    return;
  }
  runAction("清空中", async () => {
    await apiPost("/clear", { scope: "all" });
    state.selected = null;
    state.detail = {};
    resetClearConfirm();
    await refresh();
    setStatus("已清空追踪数据");
  });
});

function armClearConfirm() {
  state.clearArmed = true;
  $("clear").textContent = "再次点击清空";
  $("clear").classList.add("danger");
  setStatus("再次点击清空会删除所有追踪数据");
  clearTimeout(state.clearTimer);
  state.clearTimer = setTimeout(resetClearConfirm, 5000);
}

function resetClearConfirm() {
  state.clearArmed = false;
  clearTimeout(state.clearTimer);
  state.clearTimer = null;
  $("clear").textContent = "清空";
  $("clear").classList.remove("danger");
}

function downloadJson(data, filename) {
  const json = JSON.stringify(data, null, 2);
  const blob = new Blob([json], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

async function copyJson(text, filename, data) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      setStatus("已复制 JSON");
      return;
    } catch (error) {
      console.warn("Clipboard copy failed, falling back to execCommand/download.", error);
    }
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.left = "-9999px";
  textarea.style.top = "0";
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch (error) {
    console.warn("Fallback copy failed.", error);
  }
  textarea.remove();
  if (copied) {
    setStatus("已复制 JSON");
    return;
  }
  downloadJson(data, filename);
  setStatus("浏览器禁止复制，已下载 JSON");
}

function exportFilename(id) {
  const stamp = new Date().toISOString().replaceAll(":", "-").replace(/\.\d{3}Z$/, "Z");
  return id ? `message-trace-${id}-${stamp}.json` : `message-trace-all-${stamp}.json`;
}

function showError(error) {
  setStatus(error.message || "请求失败");
}

refresh().catch(showError);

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
    if (value !== undefined && value !== null) {
      url.searchParams.set(key, String(value));
    }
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
    if (res.status === 401) {
      throw new Error("API 未授权：请从 AstrBot Dashboard 的插件页面打开，或重新登录后刷新");
    }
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
      return `
        <details class="message-day"${open}>
          <summary>
            <span>${escapeHtml(dateLabel(group.key))}</span>
            <span class="group-count">${group.items.length}</span>
          </summary>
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
  return `
        <button class="message-item${active}" type="button" data-id="${escapeHtml(item.id)}">
          <div class="message-top">
            <span>${escapeHtml(fmtClock(item.sent_at || item.created_at))}</span>
            <span class="badge sent">${escapeHtml(item.status || "sent")}</span>
          </div>
          <div class="message-text">${escapeHtml(output).slice(0, 220)}</div>
          <div class="meta-line">
            <span>${escapeHtml(item.platform?.name || "-")}</span>
            <span>${escapeHtml(item.source || "-")} · ctx ${item.summary?.context_count || 0} / tools ${item.summary?.tool_call_count || 0}</span>
          </div>
        </button>`;
}

async function selectMessage(id) {
  state.selected = id;
  renderMessages();
  const [message, flow, context, plugins, exported] = await Promise.all([
    apiGet(`/message?id=${encodeURIComponent(id)}`),
    apiGet(`/flow?id=${encodeURIComponent(id)}`),
    apiGet(`/context?id=${encodeURIComponent(id)}`),
    apiGet(`/plugins?id=${encodeURIComponent(id)}`),
    apiPost("/export", { id }),
  ]);
  state.detail = { message, flow, context, plugins, exported };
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
    .map(
      (group) => `
        <details class="flow-group" open>
          <summary>
            <span>${escapeHtml(group.label)}</span>
            <span class="group-count">${group.nodes.length}</span>
          </summary>
          ${group.nodes.map(renderFlowNode).join("")}
        </details>`
    )
    .join("");
}

function renderFlowNode(node) {
  return `
    <article class="flow-node">
      <div class="node-top">
        <div class="node-title">${escapeHtml(node.stage || node.event_type)}</div>
        <span class="badge">${escapeHtml(node.status || "ok")}</span>
      </div>
      <div class="node-summary">${escapeHtml(node.summary || "")}</div>
      <div class="meta-line">
        <span>${escapeHtml(fmtTime(node.timestamp))}</span>
        <span>${node.duration_ms || 0}ms</span>
      </div>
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
  nodes.forEach((node) => {
    byKey.get(flowBucketKey(node)).nodes.push(node);
  });
  return buckets.filter((bucket) => bucket.nodes.length);
}

function flowBucketKey(node) {
  const text = `${node.stage || ""} ${node.event_type || ""}`.toLowerCase();
  if (text.includes("adapter") || text.includes("input") || text.includes("waiting") || text.includes("route")) {
    return "input";
  }
  if (text.includes("plugin") || text.includes("handler") || text.includes("hook")) {
    return "plugin";
  }
  if (text.includes("tool") || text.includes("func")) {
    return "tool";
  }
  if (text.includes("llm") || text.includes("agent") || text.includes("provider")) {
    return "llm";
  }
  if (text.includes("decorat") || text.includes("send") || text.includes("sent") || text.includes("result")) {
    return "send";
  }
  return "other";
}

function renderDetail() {
  const panel = $("detail-panel");
  if (!state.selected) {
    panel.innerHTML = `<div class="empty">选择一条消息查看详情</div>`;
    return;
  }
  if (state.tab === "context") {
    renderContext(panel);
  } else if (state.tab === "tools") {
    renderTools(panel);
  } else if (state.tab === "plugins") {
    renderPlugins(panel);
  } else {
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
      return `
        <details class="context-group"${groupOpen}>
          <summary>
            <span>${label}</span>
            <span class="group-count">${items.length}</span>
          </summary>
          ${items
            .map(
              (item) => `
              <details class="context-card">
                <summary>${escapeHtml(item.source_plugin || "unknown")} · ${item.char_count || 0} 字</summary>
                <div class="context-meta">${escapeHtml(item.location)} #${item.index} · 置信度 ${item.confidence || 0}</div>
                <pre>${escapeHtml(typeof item.content === "string" ? item.content : JSON.stringify(item.content, null, 2))}</pre>
              </details>`
            )
            .join("")}
        </details>`;
    })
    .join("");
  panel.innerHTML = html || `<div class="empty">暂无上下文快照</div>`;
}

function renderTools(panel) {
  const tools = state.detail.exported?.tool_calls || [];
  if (!tools.length) {
    panel.innerHTML = `<div class="empty">暂无工具调用</div>`;
    return;
  }
  panel.innerHTML = tools
    .map(
      (item) => `
      <article class="tool-card">
        <div class="node-top">
          <strong>${escapeHtml(item.tool?.name || "unknown")}</strong>
          <span class="badge">${escapeHtml(item.status || "")}</span>
        </div>
        <pre>${escapeHtml(JSON.stringify({ args: item.args, result: item.result }, null, 2))}</pre>
      </article>`
    )
    .join("");
}

function renderPlugins(panel) {
  const items = state.detail.plugins?.items || [];
  if (!items.length) {
    panel.innerHTML = `<div class="empty">MVP 暂无精确插件 diff，P3 核心 wrapper 完成后显示</div>`;
    return;
  }
  panel.innerHTML = items.map((item) => `<pre>${escapeHtml(JSON.stringify(item, null, 2))}</pre>`).join("");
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

function exportFilename(id) {
  const stamp = new Date().toISOString().replaceAll(":", "-").replace(/\.\d{3}Z$/, "Z");
  return id ? `message-trace-${id}-${stamp}.json` : `message-trace-all-${stamp}.json`;
}

function showError(error) {
  setStatus(error.message || "请求失败");
}

refresh().catch(showError);

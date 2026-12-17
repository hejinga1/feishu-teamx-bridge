let adminToken = sessionStorage.getItem("bridge-admin-token") || "";
const login = document.getElementById("login");
const workspace = document.getElementById("workspace");
const errorBox = document.getElementById("form-error");

if (adminToken) showWorkspace();

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (adminToken) headers.Authorization = `Bearer ${adminToken}`;
  if (options.body && !(options.body instanceof FormData)) headers["Content-Type"] = "application/json";
  const response = await fetch(`/admin/api${path}`, { ...options, headers });
  if (response.status === 401) {
    adminToken = "";
    sessionStorage.removeItem("bridge-admin-token");
    showLogin();
    throw new Error("管理令牌无效或已过期");
  }
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail || data));
  return data;
}

function showLogin() { login.hidden = false; workspace.hidden = true; }
function showWorkspace() { login.hidden = true; workspace.hidden = false; loadConnection(); }
function text(id, value) { document.getElementById(id).textContent = value ?? "—"; }
function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
}
function lines(value) { return (Array.isArray(value) ? value.join("\n") : value || ""); }

document.getElementById("login-form").addEventListener("submit", async event => {
  event.preventDefault();
  adminToken = document.getElementById("token").value.trim();
  sessionStorage.setItem("bridge-admin-token", adminToken);
  try { await api("/connections"); showWorkspace(); }
  catch (error) { errorBox.textContent = error.message; showLogin(); }
});
document.getElementById("logout").addEventListener("click", () => {
  adminToken = ""; sessionStorage.removeItem("bridge-admin-token"); showLogin();
});

document.querySelectorAll(".tab").forEach(button => button.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach(item => item.classList.toggle("active", item === button));
  document.querySelectorAll(".panel").forEach(panel => panel.hidden = panel.id !== `panel-${button.dataset.tab}`);
  if (button.dataset.tab === "tasks") loadTasks();
  if (button.dataset.tab === "events") loadEvents();
}));

const form = document.getElementById("connection-form");
let currentConnection = null;
async function loadConnection() {
  try {
    const items = await api("/connections");
    currentConnection = items[0] || null;
    for (const [name, element] of Object.entries(form.elements)) {
      if (!element.name || name === "discover_bot_identity") continue;
      if (name === "teamx_token" || name === "feishu_app_secret") element.value = "";
      else if (name === "allowed_chat_ids" || name === "allowed_open_ids") element.value = lines(currentConnection?.[name]);
      else if (name === "is_active") element.checked = currentConnection ? currentConnection.is_active : true;
      else if (name === "feishu_encrypt_key") element.value = "";
      else if (name === "feishu_bot_open_id") element.value = currentConnection?.[name] ?? "";
      else if (name === "event_type") element.value = currentConnection?.event_type || "websocket";
      else if (name === "route_mode") element.value = currentConnection?.route_mode || "agent";
      else element.value = currentConnection?.[name] ?? "";
    }
    text("webhook-url", currentConnection?.event_type === "webhook" ? `${location.origin}/webhook/feishu/${currentConnection.id}` : "长连接模式无需 Webhook 地址");
    document.getElementById("event-help").textContent = form.elements.event_type.value === "webhook"
      ? "Webhook 模式需要飞书平台能访问本服务地址；个人电脑通常无法使用，仅建议兼容旧部署。"
      : "长连接模式只需 App ID 和 App Secret，不需要公网地址。";
    document.querySelector('button[type="submit"]').textContent = currentConnection ? "保存配置" : "创建连接";
    text("save-state", currentConnection ? `当前连接：${currentConnection.name}` : "尚未配置");
    await refreshFeishuStatus();
  } catch (error) { errorBox.textContent = error.message; }
}

async function refreshFeishuStatus() {
  const target = document.getElementById("feishu-status");
  try {
    const status = await api("/feishu/status");
    target.textContent = status.ready
      ? `飞书长连接：已连接（${status.mode || "websocket"}）`
      : status.error
        ? `飞书长连接异常：${status.error}`
        : `飞书长连接：${status.mode === "disabled" ? "未启用" : "等待连接"}`;
  } catch (error) {
    target.textContent = `飞书状态获取失败：${error.message}`;
  }
}

form.addEventListener("submit", async event => {
  event.preventDefault(); errorBox.textContent = "";
  const payload = Object.fromEntries(new FormData(form));
  payload.is_active = form.elements.is_active.checked;
  payload.allowed_chat_ids = payload.allowed_chat_ids.split(/\n+/).map(v => v.trim()).filter(Boolean);
  payload.allowed_open_ids = payload.allowed_open_ids.split(/\n+/).map(v => v.trim()).filter(Boolean);
  if (!payload.teamx_token) delete payload.teamx_token;
  if (!payload.feishu_app_secret) delete payload.feishu_app_secret;
  if (currentConnection && !payload.feishu_encrypt_key) delete payload.feishu_encrypt_key;
  delete payload.discover_bot_identity;
  for (const key of ["default_agent_id", "default_squad_id"]) if (!payload[key]) payload[key] = null;
  try {
    currentConnection = currentConnection
      ? await api(`/connections/${currentConnection.id}`, { method: "PATCH", body: JSON.stringify(payload) })
      : await api("/connections", { method: "POST", body: JSON.stringify(payload) });
    text("save-state", "已保存");
    await loadConnection();
  } catch (error) { errorBox.textContent = error.message; }
});

form.elements.event_type.addEventListener("change", async () => {
  document.getElementById("event-help").textContent = form.elements.event_type.value === "webhook"
    ? "Webhook 模式需要飞书平台能访问本服务地址；个人电脑通常无法使用，仅建议兼容旧部署。"
    : "长连接模式只需 App ID 和 App Secret，不需要公网地址。";
  text("webhook-url", form.elements.event_type.value === "webhook" && currentConnection ? `${location.origin}/webhook/feishu/${currentConnection.id}` : "长连接模式无需 Webhook 地址");
});

document.getElementById("restart-feishu").addEventListener("click", async () => {
  try {
    await api("/feishu/restart", { method: "POST" });
    await refreshFeishuStatus();
  } catch (error) {
    text("feishu-status", `重连失败：${error.message}`);
  }
});

document.getElementById("discover").addEventListener("click", async () => {
  const output = document.getElementById("discovery"); output.hidden = false; output.textContent = "正在连接 TeamX…";
  try {
    const payload = {
      teamx_base_url: form.elements.teamx_base_url.value || undefined,
      teamx_workspace_id: form.elements.teamx_workspace_id.value || undefined,
      teamx_token: form.elements.teamx_token.value || undefined,
    };
    let result;
    if (currentConnection) result = await api(`/connections/${currentConnection.id}/test-candidate`, { method: "POST", body: JSON.stringify(payload) });
    else {
      const all = Object.fromEntries(new FormData(form));
      const created = await api("/connections", { method: "POST", body: JSON.stringify({ ...all, is_active: form.elements.is_active.checked }) });
      currentConnection = created;
      result = await api(`/connections/${created.id}/test`);
    }
    output.textContent = JSON.stringify(result, null, 2);
    if (form.elements.discover_bot_identity.checked && payload.feishu_app_id && (payload.feishu_app_secret || currentConnection)) {
      try {
        const identity = await api(`/connections/${currentConnection.id}/discover-bot`, { method: "POST" });
        output.textContent += `\n\n机器人身份：${identity.name || identity.open_id || "未获取到名称"}\nopen_id：${identity.open_id || "未获取到"}\n已保存：${identity.saved ? "是" : "否"}`;
        await loadConnection();
      } catch (identityError) {
        output.textContent += `\n\n机器人身份获取失败：${identityError.message}；群聊@功能暂不可用。`;
      }
    }
  } catch (error) { output.textContent = `连接失败：${error.message}`; }
});

async function loadTasks() {
  const tbody = document.getElementById("task-rows");
  try {
    const tasks = await api("/tasks?limit=100");
    tbody.innerHTML = tasks.map(task => `<tr>
      <td>${escapeHtml(task.created_at)}</td><td>${escapeHtml(task.feishu_chat_type)}</td>
      <td>${escapeHtml(task.target_name || task.target_id)}<br><span class="muted">${escapeHtml(task.route_mode)}</span></td>
      <td><span class="status ${escapeHtml(task.status)}">${escapeHtml(task.status)}</span></td>
      <td>${escapeHtml((task.content || "").slice(0, 80))}</td>
      <td><button class="link-button" data-task="${escapeHtml(task.id)}">详情</button></td>
    </tr>`).join("") || '<tr><td colspan="6" class="muted">暂无任务</td></tr>';
    tbody.querySelectorAll("[data-task]").forEach(button => button.addEventListener("click", async () => {
      const detail = document.getElementById("task-detail");
      detail.hidden = false; detail.textContent = "加载中…";
      detail.textContent = JSON.stringify(await api(`/tasks/${button.dataset.task}`), null, 2);
    }));
  } catch (error) { tbody.innerHTML = `<tr><td colspan="6" class="error">${escapeHtml(error.message)}</td></tr>`; }
}

async function loadEvents() {
  const tbody = document.getElementById("event-rows");
  try {
    const events = await api("/events?limit=200");
    tbody.innerHTML = events.map(item => `<tr><td>${escapeHtml(item.created_at)}</td><td>${escapeHtml(item.event_type)}</td><td>${escapeHtml(item.task_id || "—")}</td><td>${escapeHtml(item.message)}</td></tr>`).join("") || '<tr><td colspan="4" class="muted">暂无日志</td></tr>';
  } catch (error) { tbody.innerHTML = `<tr><td colspan="4" class="error">${escapeHtml(error.message)}</td></tr>`; }
}
document.getElementById("refresh-tasks").addEventListener("click", loadTasks);
document.getElementById("refresh-events").addEventListener("click", loadEvents);

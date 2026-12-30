"use strict";

const $ = (selector) => document.querySelector(selector);
const states = {
  queued: "排队中",
  checking: "连接中",
  creating: "创建中",
  starting: "启动中",
  waiting_kernel: "等待内核",
  done: "已启动",
  failed: "失败",
  uncertain: "待核对",
  matching: "匹配中",
};
let config,
  connection,
  selected,
  currentPage = 1,
  view = "desk";
let listingVersion = 0,
  overviewVersion = 0,
  editingRevision,
  lastListing = "";
let savingJob = false,
  toastTimer,
  searchTimer;
const dateTime = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
};

async function api(path, body) {
  let options = {};
  if (body instanceof File) {
    options = {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream", "X-Filename": encodeURIComponent(body.name) },
      body,
    };
  } else if (body !== undefined) {
    options = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  }
  let response;
  try {
    response = await fetch(path, { ...options, cache: "no-store" });
  } catch {
    throw new Error("无法连接本地工作台，请检查服务状态。");
  }
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || "请求失败，请稍后重试。");
    error.status = response.status;
    throw error;
  }
  return data;
}

function toast(message, warn = false) {
  clearTimeout(toastTimer);
  const box = $("#toast");
  box.hidden = false;
  box.textContent = message;
  box.classList.toggle("warn", warn);
  toastTimer = setTimeout(
    () => {
      box.hidden = true;
    },
    warn ? 6500 : 3200,
  );
}

function updateLaunch() {
  const button = $("#launch");
  button.disabled =
    !config || savingJob || (config.host && connection === false);
  button.querySelector("span").textContent = savingJob
    ? "正在提交…"
    : !config?.host
      ? "配置代理"
      : connection === false
        ? "等待 AdsPower 连接"
        : "创建并启动窗口";
}

function renderOverview(data) {
  config = data;
  $("#proxy-mode").textContent = data.proxy_configured ? "动态代理" : "待配置";
  $("#hero-caption").textContent = data.host
    ? "新窗口使用当前代理，出口由服务商分配"
    : "添加代理后可创建窗口";
  $("#proxy-host").textContent = data.host
    ? data.host + ":" + data.port
    : "尚未配置";
  $("#protocol").textContent = data.protocol.toUpperCase();
  $("#target").textContent = data.url || "默认启动页";
  $("#target").title = data.url;
  const total = Object.values(data.counts).reduce((a, b) => a + b, 0);
  $("#count-total").textContent = total;
  $("#count-done").textContent = data.counts.done || 0;
  $("#count-errors").textContent =
    (data.counts.failed || 0) + (data.counts.uncertain || 0) + data.page_warnings;
  updateLaunch();
}

async function overview() {
  const version = ++overviewVersion;
  const data = await api("/api/overview");
  if (version === overviewVersion) renderOverview(data);
}

let checkingHealth = false;
async function checkHealth(interactive = false) {
  if (checkingHealth) return;
  checkingHealth = true;
  try {
    const result = await api("/api/health");
    connection = result.online;
    $("#health span").textContent = connection
      ? "AdsPower 已连接"
      : "AdsPower 未连接";
    $("#health").classList.toggle("offline", !connection);
    $("#health").title = result.message + " · 点击重新检测";
    if (interactive) toast(result.message, !connection);
  } catch (err) {
    connection = false;
    $("#health span").textContent = "工作台未连接";
    $("#health").classList.add("offline");
    if (interactive) toast(err.message, true);
  } finally {
    checkingHealth = false;
    updateLaunch();
  }
}

function badge({ state, error }) {
  if (state === "done" && error) {
    const warning = element("span", "已启动 · 页面异常", "badge warning");
    warning.title = error;
    return warning;
  }
  return element("span", states[state] || state, "badge " + state);
}

function showDetail(row, open = true) {
  selected = row;
  $("#detail-name").textContent = row.name;
  $("#detail-status").replaceChildren(badge(row));
  const items = [
    ["窗口编号", row.profile_no || "待 AdsPower 返回"],
    ["环境 ID", row.profile_id || "—"],
    ["环境分组 ID", row.group_id || "待创建"],
    ...(row.session ? [["历史代理会话", row.session]] : []),
    ["代理地址", row.host + ":" + row.port + ":" + row.username + ":••••••"],
    ["代理协议", row.protocol.toUpperCase()],
    ["启动页", row.url || "默认启动页"],
    ["创建时间", new Date(row.created).toLocaleString("zh-CN")],
    ["更新时间", new Date(row.updated).toLocaleString("zh-CN")],
  ];
  $("#detail-data").replaceChildren(
    ...items.flatMap(([key, value]) => [
      element("dt", key),
      element("dd", value),
    ]),
  );
  $("#detail-error").hidden = !row.error;
  $("#detail-error").textContent = row.error;
  $("#retry").hidden = !["failed", "uncertain"].includes(row.state);
  $("#retry").textContent =
    row.state === "uncertain" ? "核对同名环境" : "重试此任务";
  if (open && !$("#detail").open) $("#detail").showModal();
}

async function list() {
  const version = ++listingVersion;
  const query = $("#search").value.trim();
  const state = $("#state-filter").value;
  const params = new URLSearchParams({ q: query, state, page: currentPage });
  const data = await api("/api/windows?" + params);
  if (version !== listingVersion) return;
  currentPage = data.page;
  const encoded = JSON.stringify([data, query, state]);
  if (lastListing === encoded) return;
  lastListing = encoded;
  const rows = data.rows.map((row) => {
    const tr = element("tr");
    const name = element("td");
    name.append(
      element("div", row.name, "row-name"),
      element(
        "small",
        row.profile_no ? "编号 " + row.profile_no : "待分配编号",
      ),
    );
    const proxy = element("td"),
      stateCell = element("td"),
      action = element("td");
    proxy.append(
      element("span", row.host + ":" + row.port, "proxy-address"),
      element("small", row.protocol.toUpperCase()),
    );
    stateCell.append(badge(row));
    const button = element("button", "详情 ›", "row-detail");
    button.setAttribute("aria-label", row.name + " 详情");
    button.onclick = () => showDetail(row);
    action.append(button);
    tr.append(
      name,
      proxy,
      stateCell,
      element("td", dateTime.format(new Date(row.created)), "row-date"),
      action,
    );
    if ($("#detail").open && selected?.id === row.id) showDetail(row, false);
    return tr;
  });
  $("#rows").replaceChildren(...rows);
  $("#record-count").textContent = data.count;
  $("#empty").hidden = data.count > 0;
  $("#empty-title").textContent =
    query || state ? "没有匹配的窗口" : "还没有窗口记录";
  $("#empty-hint").textContent =
    query || state
      ? "试试其他关键词或任务状态。"
      : "创建第一个窗口后，可在这里查看编号和启动结果。";
  const pages = Math.max(1, Math.ceil(data.count / 12));
  $("#page-info").textContent = "共 " + data.count + " 条记录";
  $("#page-num").textContent = currentPage + " / " + pages;
  $("#prev").disabled = currentPage === 1;
  $("#next-page").disabled = currentPage >= pages;
}

function refresh() {
  return Promise.all([overview(), list()]).catch((err) =>
    toast(err.message, true),
  );
}

function setView(value) {
  view = value;
  const records = value === "records";
  const imports = value === "imports";
  const data = value === "data";
  const title = { desk: "任务工作台", records: "窗口记录", imports: "文档导入", data: "文档数据" }[value];
  $("#page-title").textContent = $("#crumb-view").textContent = title;
  document.title = "序窗 · " + title;
  $("#page-sub").textContent = {
    desk: "管理 AdsPower 窗口、代理配置与启动任务。",
    records: "查询窗口编号、代理地址和历次启动结果。",
    imports: "分别上传两类工作簿，按原始表头查看已入库的数据。",
    data: "最近导入的文件排在前面，每张工作表保留原始行序。",
  }[value];
  $(".dashboard-only").hidden = value !== "desk";
  $("#window-ledger").hidden = imports || data;
  $("#import-section").hidden = records || data;
  $("#import-title").textContent = imports ? "上传工作簿" : "文档导入";
  $("#import-format").hidden = !imports;
  $("#history-link").hidden = imports;
  $("#import-history").hidden = !imports;
  $("#data-browser").hidden = !data;
  if (data) document.dispatchEvent(new Event("data:show"));
  if (imports) document.dispatchEvent(new Event("imports:show"));
  $("#ledger-title").textContent = records ? "全部记录" : "窗口记录";
  document.querySelectorAll("[data-view]").forEach((button) => {
    const active = button.dataset.view === view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
}

function showSettings() {
  if (!config) {
    toast("正在读取配置，请稍后重试。", true);
    return;
  }
  editingRevision = config.revision;
  $("#settings-form").reset();
  $("#scheme").value = config.protocol;
  $("#url").value = config.url;
  $("#port").value = config.api_port;
  $("#group-id").value = config.group_id;
  $("#group-picker").hidden = true;
  $("#proxy-hint").textContent = config.host
    ? "当前 " +
      config.host +
      ":" +
      config.port +
      "。新窗口使用同一代理配置，留空保留。"
    : "支持 主机:端口:用户名:密码 或 用户名:密码@主机:端口。密码保存在 macOS 钥匙串。";
  $("#api-key").placeholder = config.has_api_key
    ? "已保存在钥匙串，留空保留"
    : "客户端启用安全验证时填写";
  $("#remove-key-wrap").hidden = !config.has_api_key;
  $("#form-error").hidden = true;
  $("#settings").showModal();
}

$("#load-groups").onclick = async () => {
  const button = $("#load-groups"),
    picker = $("#group-picker");
  button.disabled = true;
  $("#form-error").hidden = true;
  try {
    const { groups } = await api("/api/groups");
    if (!groups.length) throw new Error("当前账号没有可用分组。");
    const placeholder = new Option("请选择环境分组", "");
    placeholder.disabled = true;
    picker.replaceChildren(
      placeholder,
      ...groups.map(({ id, name }) => new Option(name + " · " + id, id)),
    );
    picker.value = groups.some((g) => g.id === $("#group-id").value)
      ? $("#group-id").value
      : "";
    picker.hidden = false;
    picker.focus();
  } catch (err) {
    $("#form-error").textContent = err.message;
    $("#form-error").hidden = false;
  } finally {
    button.disabled = false;
  }
};
$("#group-picker").onchange = (event) => {
  $("#group-id").value = event.target.value;
};

$("#configure-storage").onclick = async () => {
  try {
    const storage = await api("/api/confirmation-storage");
    $("#storage-form").reset();
    $("#storage-endpoint").value = storage.endpoint;
    $("#storage-token").placeholder = storage.has_token ? "已保存在钥匙串，留空保留" : "按服务器要求填写";
    $("#storage-error").hidden = true;
    $("#storage-settings").showModal();
  } catch (error) { toast(error.message, true); }
};
$("#storage-form").onsubmit = async (event) => {
  event.preventDefault();
  $("#storage-save").disabled = true;
  $("#storage-error").hidden = true;
  try {
    await api("/api/confirmation-storage", {endpoint: $("#storage-endpoint").value.trim(),
      token: $("#storage-token").value, clear_token: $("#storage-clear-token").checked});
    $("#storage-settings").close();
    toast("确认信服务器设置已保存");
    if (view === "data") document.dispatchEvent(new Event("data:show"));
  } catch (error) {
    $("#storage-error").textContent = error.message;
    $("#storage-error").hidden = false;
  } finally { $("#storage-save").disabled = false; }
};
$("#storage-settings").addEventListener("close", () => { $("#storage-token").value = ""; });

$("#settings-form").onsubmit = async (event) => {
  event.preventDefault();
  $("#save").disabled = true;
  $("#form-error").hidden = true;
  try {
    const data = await api("/api/settings", {
      revision: editingRevision,
      proxy: $("#proxy").value,
      protocol: $("#scheme").value,
      url: $("#url").value.trim(),
      api_port: Number($("#port").value),
      group_id: $("#group-id").value.trim(),
      api_key: $("#api-key").value,
      clear_api_key: $("#remove-key").checked,
    });
    ++overviewVersion;
    renderOverview(data);
    $("#settings").close();
    toast("启动配置已保存");
    checkHealth();
  } catch (err) {
    $("#form-error").textContent = err.message;
    $("#form-error").hidden = false;
  } finally {
    $("#save").disabled = false;
  }
};

$("#launch").onclick = async () => {
  if (!config.host) return showSettings();
  if (savingJob) return;
  savingJob = true;
  updateLaunch();
  let submitted = false;
  try {
    const key = "ssn-pending-launch";
    const id = sessionStorage.getItem(key) || crypto.randomUUID();
    sessionStorage.setItem(key, id);
    const data = await api("/api/windows", {
      request_id: id,
      revision: config.revision,
    });
    submitted = true;
    sessionStorage.removeItem(key);
    $("#search").value = $("#state-filter").value = "";
    currentPage = 1;
    toast("窗口任务 #" + data.id + " 已提交");
  } catch (err) {
    if (err.status && err.status < 500)
      sessionStorage.removeItem("ssn-pending-launch");
    toast(err.message, true);
  } finally {
    if (submitted) await refresh();
    else await overview().catch(() => {});
    savingJob = false;
    updateLaunch();
  }
};

$("#retry").onclick = async () => {
  $("#retry").disabled = true;
  try {
    await api("/api/windows/" + selected.id + "/retry", {});
    $("#detail").close();
    toast("已重新提交此窗口任务");
    await refresh();
  } catch (err) {
    $("#detail-error").textContent = err.message;
    $("#detail-error").hidden = false;
  } finally {
    $("#retry").disabled = false;
  }
};

document.querySelectorAll("[data-view]").forEach((button) => {
  button.onclick = () => {
    location.hash = button.dataset.view;
  };
});
function routeView() {
  const requested = location.hash.slice(1);
  if (/^data(?:\/(?:fedex|hissn))?$/.test(requested)) setView("data");
  else setView(["imports", "records"].includes(requested) ? requested : "desk");
}
window.addEventListener("hashchange", routeView);
$("#health").onclick = () => checkHealth(true);
$("#nav-settings").onclick = $("#configure").onclick = showSettings;
document.querySelectorAll(".close").forEach((button) => {
  button.onclick = () => button.closest("dialog").close();
});
$("#settings").addEventListener("close", () => {
  $("#proxy").value = $("#api-key").value = "";
});
const reloadList = () => list().catch((err) => toast(err.message, true));
$("#search").oninput = () => {
  ++listingVersion;
  clearTimeout(searchTimer);
  currentPage = 1;
  searchTimer = setTimeout(reloadList, 180);
};
$("#state-filter").onchange = () => {
  currentPage = 1;
  reloadList();
};
$("#prev").onclick = () => {
  currentPage--;
  reloadList();
};
$("#next-page").onclick = () => {
  currentPage++;
  reloadList();
};
$("#date").textContent = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric",
  month: "long",
  day: "numeric",
  weekday: "short",
}).format(new Date());
routeView();
refresh();
checkHealth();
setInterval(() => {
  if (!document.hidden) refresh();
}, 3500);
setInterval(() => {
  if (!document.hidden) checkHealth();
}, 45000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    refresh();
    checkHealth();
  }
});

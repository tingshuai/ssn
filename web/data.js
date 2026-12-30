"use strict";

const dataTabs = Array.from(document.querySelectorAll("[data-tab]"));
const dataPositions = {};
let selectedDataset = "fedex", dataRequest = 0;

function readDataPreference(key) {
  try { return sessionStorage.getItem("desk-data-" + key); }
  catch { return null; }
}

function saveDataPreference(key, value) {
  try { sessionStorage.setItem("desk-data-" + key, value); }
  catch { /* In-memory pagination still works when browser storage is unavailable. */ }
}

function renderSheetGroup(group, kind) {
  const block = element("section", null, "data-sheet");
  const source = element("div", null, "data-source");
  const filename = element("strong", group.filename);
  filename.title = group.filename;
  source.append(filename, element("span", group.name, "data-sheet-name"));
  if (group.header_row === 0) source.append(element("span", "模板表头", "data-note"));
  if (kind === "hissn") source.append(element("span", "SSN 仅显示末四位", "data-note"));
  const table = element("table");
  table.setAttribute("aria-label", group.filename + " · " + group.name);
  renderDocumentTable(table.createTHead().insertRow(), table.createTBody(), group, true);
  if (kind === "hissn" && typeof decorateIdentityTable === "function") decorateIdentityTable(table, group);
  block.append(source, table);
  return block;
}

async function loadData(kind, page, size, preserveScroll = false) {
  const request = ++dataRequest;
  const panel = $("#data-" + kind);
  const get = (name) => panel.querySelector(".data-" + name);
  const message = get("message"), scroller = get("scroll"), footer = get("footer");
  panel.setAttribute("aria-busy", "true");
  if (scroller.hidden) {
    message.hidden = false;
    message.textContent = "正在读取" + documentKinds[kind] + "…";
  }
  try {
    const params = new URLSearchParams({ page, size });
    const data = await api("/api/data/" + kind + "?" + params);
    if (request !== dataRequest || view !== "data") return;
    dataPositions[kind] = { page: data.page, size: data.page_size };
    saveDataPreference(kind + "-page", data.page);
    saveDataPreference(kind + "-size", data.page_size);
    for (const tab of dataTabs) {
      const count = data.counts[tab.dataset.tab] || 0;
      tab.querySelector(".tab-count").textContent = count.toLocaleString("zh-CN");
    }
    const left = scroller.scrollLeft;
    const top = preserveScroll ? scroller.scrollTop : 0;
    scroller.replaceChildren(...data.groups.map((group) => renderSheetGroup(group, kind)));
    scroller.scrollTo(left, top);
    document.dispatchEvent(new CustomEvent("data:loaded", { detail: data }));
    scroller.hidden = footer.hidden = !data.count;
    message.hidden = Boolean(data.count);
    if (!data.count) {
      const link = element("a", "前往文档导入", "data-import-link");
      link.href = "#imports";
      message.replaceChildren(element("b", "还没有" + documentKinds[kind]), link);
    }
    const first = (data.page - 1) * data.page_size + 1;
    const last = Math.min(data.page * data.page_size, data.count);
    get("range").textContent = data.count
      ? "第 " + first.toLocaleString("zh-CN") + "–" + last.toLocaleString("zh-CN") + " 条，共 " + data.count.toLocaleString("zh-CN") + " 条"
      : "共 0 条";
    get("size").value = data.page_size;
    get("page").value = data.page;
    get("page").max = data.pages;
    get("pages").textContent = data.pages.toLocaleString("zh-CN");
    get("prev").disabled = data.page === 1;
    get("next").disabled = data.page === data.pages;
    get("go").hidden = true;
  } catch (error) {
    if (request !== dataRequest || view !== "data") return;
    scroller.hidden = footer.hidden = true;
    const retry = element("button", "重新加载", "button");
    retry.onclick = () => loadData(kind, page, size);
    message.hidden = false;
    message.replaceChildren(element("b", documentKinds[kind] + "加载失败"), element("span", error.message), retry);
  } finally {
    if (request === dataRequest) panel.setAttribute("aria-busy", "false");
  }
}

function showDataset() {
  const requested = location.hash.split("/")[1] || readDataPreference("selected");
  selectedDataset = requested === "hissn" ? "hissn" : "fedex";
  $("#ein-actions").hidden = selectedDataset !== "hissn";
  saveDataPreference("selected", selectedDataset);
  for (const tab of dataTabs) {
    const active = tab.dataset.tab === selectedDataset;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    $("#" + tab.getAttribute("aria-controls")).hidden = !active;
  }
  const { page, size } = dataPositions[selectedDataset];
  loadData(selectedDataset, page, size);
}

for (const [index, tab] of dataTabs.entries()) {
  const kind = tab.dataset.tab;
  const panel = $("#data-" + kind);
  panel.append($("#data-panel-layout").content.cloneNode(true));
  const get = (name) => panel.querySelector(".data-" + name);
  get("scroll").setAttribute("aria-label", documentKinds[kind] + "数据，可横向滚动");
  const size = Number(readDataPreference(kind + "-size")), page = Number(readDataPreference(kind + "-page"));
  dataPositions[kind] = {
    size: [5, 10, 20, 50, 100].includes(size) ? size : 20,
    page: Number.isSafeInteger(page) && page > 0 ? page : 1,
  };
  tab.onclick = () => {
    if (selectedDataset !== kind) location.hash = "data/" + kind;
  };
  tab.onkeydown = (event) => {
    const target = { ArrowLeft: (index + 1) % 2, ArrowRight: (index + 1) % 2, Home: 0, End: 1 }[event.key];
    if (target === undefined) return;
    event.preventDefault();
    dataTabs[target].focus();
    dataTabs[target].click();
  };
  get("prev").onclick = () => loadData(kind, dataPositions[kind].page - 1, dataPositions[kind].size);
  get("next").onclick = () => loadData(kind, dataPositions[kind].page + 1, dataPositions[kind].size);
  get("size").onchange = (event) => loadData(kind, 1, Number(event.target.value));
  get("page").oninput = (event) => { get("go").hidden = Number(event.target.value) === dataPositions[kind].page; };
  get("pager").onsubmit = (event) => {
    event.preventDefault();
    if (get("page").reportValidity()) loadData(kind, get("page").valueAsNumber, dataPositions[kind].size);
  };
}
document.addEventListener("data:show", showDataset);
if (view === "data") showDataset();

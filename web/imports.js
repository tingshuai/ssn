"use strict";

const documentKinds = { fedex: "FedEx 运单", hissn: "HISSN 资料" };
let historyPage = 1, historyRequest = 0, previewRequest = 0, currentPreview;
const previewDialog = $("#import-preview");

function pagination(prefix, data) {
  $("#" + prefix + "-pages").textContent = data.page + " / " + data.pages;
  $("#" + prefix + "-prev").disabled = data.page <= 1;
  $("#" + prefix + "-next").disabled = data.page >= data.pages;
}

async function loadHistory(page = historyPage) {
  const request = ++historyRequest;
  try {
    const data = await api("/api/imports?page=" + page);
    if (request !== historyRequest) return;
    historyPage = data.page;
    $("#import-count").textContent = data.count;
    $("#imports-empty-title").textContent = "还没有导入记录";
    $("#imports-empty-hint").textContent = "上传第一份工作簿后，可在这里查看数据。";
    $("#imports-empty").hidden = data.count > 0;
    $("#history-table").hidden = $("#history-footer").hidden = !data.count;
    $("#history-total").textContent = "共 " + data.count + " 份工作簿";
    $("#history-rows").replaceChildren(...data.rows.map((item) => {
      const row = element("tr");
      const file = element("td", item.filename, "import-filename");
      const typeCell = element("td");
      typeCell.append(element("span", documentKinds[item.kind], "kind-label " + item.kind));
      const action = element("td");
      const button = element("button", "查看数据 ›", "row-detail");
      button.setAttribute("aria-label", "查看 " + item.filename + " 的数据");
      button.onclick = () => openPreview(item.id, item.filename);
      action.append(button);
      row.append(file, typeCell, element("td", item.row_count.toLocaleString()),
        element("td", dateTime.format(new Date(item.created)), "row-date"), action);
      return row;
    }));
    pagination("history", data);
  } catch (error) {
    if (request !== historyRequest) return;
    $("#import-count").textContent = "—";
    $("#history-table").hidden = $("#history-footer").hidden = true;
    $("#imports-empty").hidden = false;
    $("#imports-empty-title").textContent = "导入记录未能加载";
    $("#imports-empty-hint").textContent = error.message + " 点击刷新可重试。";
  }
}

function openPreview(id, name) {
  $("#preview-file").textContent = name;
  $(".preview-toolbar").hidden = true;
  currentPreview = { id, sheet: null, page: 1 };
  previewDialog.showModal();
  loadPreview(null, 1);
}

function renderDocumentTable(head, body, data, numbered = false) {
  const headers = data.columns.map((column) => {
    const cell = element("th", column.header);
    cell.scope = "col";
    cell.title = column.field_key;
    return cell;
  });
  if (numbered) {
    const cell = element("th", "原行", "source-row");
    cell.scope = "col";
    headers.unshift(cell);
  }
  head.replaceChildren(...headers);
  body.replaceChildren(...data.rows.map((values, i) => {
    const tr = element("tr");
    if (numbered) tr.append(element("td", data.row_numbers[i], "source-row"));
    const application = data.applications?.[data.row_numbers?.[i]];
    tr.append(...values.map((value, index) => {
      const cell = element("td", value ?? "—", value == null ? "null-value" : "");
      if (data.columns[index].field_key === "confirmation_file" && application) {
        if (!application.confirmation_available) {
          cell.textContent = value ? "文件缺失，请补下载" : "—";
          return cell;
        }
        const link = element("a", application.confirmation_storage_state === "stored" ? "打开服务器确认信" : "打开本地确认信", "data-import-link");
        link.href = "/api/applications/" + application.id + "/confirmation";
        link.target = "_blank";
        link.rel = "noopener";
        cell.replaceChildren(link);
      }
      return cell;
    }));
    return tr;
  }));
}

async function loadPreview(sheet, page) {
  const request = ++previewRequest;
  const params = new URLSearchParams({ page });
  if (sheet) params.set("sheet", sheet);
  $("#preview-table").hidden = $("#preview-footer").hidden = true;
  $("#preview-message").textContent = "正在读取数据…";
  $("#preview-message").hidden = false;
  try {
    const data = await api("/api/imports/" + currentPreview.id + "?" + params);
    if (request !== previewRequest || !previewDialog.open) return;
    currentPreview = { id: data.item.id, sheet: data.sheet_id, page: data.page };
    $("#preview-file").textContent = data.item.filename;
    const selected = data.sheets.find((s) => s.id === data.sheet_id);
    $("#preview-sheet").replaceChildren(...data.sheets.map((s) => new Option(s.name, s.id)));
    $("#preview-sheet").value = selected.id;
    $("#preview-metadata").textContent = data.columns.length + " 列" +
      (selected.header_row === 0 ? " · 使用模板表头" : "") +
      (data.item.kind === "hissn" ? " · SSN 仅显示末四位" : "");
    renderDocumentTable($("#preview-headers"), $("#preview-rows"), data);
    pagination("preview", data);
    $(".preview-toolbar").hidden = false;
    $("#preview-table").hidden = $("#preview-footer").hidden = false;
    $("#preview-message").hidden = data.rows.length > 0;
    $("#preview-message").textContent = "此工作表仅含表头。";
    $("#preview-table").scrollTo(0, 0);
    const first = (data.page - 1) * data.page_size + 1;
    $("#preview-range").textContent = data.rows.length
      ? "第 " + first + "–" + (first + data.rows.length - 1) + " 条，共 " + selected.row_count.toLocaleString() + " 条"
      : "共 0 条";
  } catch (error) {
    if (request !== previewRequest || !previewDialog.open) return;
    const retry = element("button", "重新读取", "row-detail");
    retry.onclick = () => loadPreview(sheet, page);
    $("#preview-message").replaceChildren(error.message + " ", retry);
  }
}

previewDialog.addEventListener("close", () => {
  ++previewRequest;
  currentPreview = null;
  $("#preview-rows").replaceChildren();
  $("#preview-headers").replaceChildren();
});
$("#preview-sheet").onchange = (event) => loadPreview(event.target.value, 1);
$("#preview-prev").onclick = () => loadPreview(currentPreview.sheet, currentPreview.page - 1);
$("#preview-next").onclick = () => loadPreview(currentPreview.sheet, currentPreview.page + 1);
$("#reload-imports").onclick = () => loadHistory();
$("#history-prev").onclick = () => loadHistory(historyPage - 1);
$("#history-next").onclick = () => loadHistory(historyPage + 1);
document.addEventListener("imports:show", () => loadHistory());
if (view === "imports") loadHistory();

for (const card of document.querySelectorAll(".upload-card")) {
  const kind = card.dataset.kind;
  const button = card.querySelector(".upload-button");
  const input = card.querySelector("input");
  const result = card.querySelector(".upload-result");
  const hint = card.querySelector(".upload-controls > span");
  const originalHint = hint.textContent;
  let dragDepth = 0;

  async function upload(files) {
    if (button.disabled || !files.length) return;
    const file = files[0];
    result.hidden = false;
    result.classList.remove("failed");
    try {
      if (files.length !== 1) throw new Error("每次请选择一份工作簿。");
      if (!/\.xlsx?$/i.test(file.name)) throw new Error("请选择 .xls 或 .xlsx 格式的 Excel 文件。");
      if (!file.size || file.size > 32 * 1024 * 1024) throw new Error("文件须有内容，且不超过 32 MB。");
      button.disabled = true;
      card.classList.add("importing");
      hint.textContent = "正在导入…";
      result.textContent = file.name;
      const data = await api("/api/imports/" + kind, file);
      result.textContent = (data.duplicate ? "该文件已导入" : "已导入 " + data.row_count.toLocaleString() + " 条数据");
      const link = element("button", "查看数据 ›", "row-detail");
      link.onclick = () => openPreview(data.id, file.name);
      result.append(link);
      if (view === "data") document.dispatchEvent(new Event("data:show"));
      if (view === "imports") await loadHistory(1);
      else historyPage = 1;
    } catch (error) {
      result.classList.add("failed");
      result.textContent = error.message;
    } finally {
      button.disabled = false;
      card.classList.remove("importing");
      hint.textContent = originalHint;
      input.value = "";
    }
  }

  button.onclick = () => input.click();
  input.onchange = () => upload(input.files);
  card.ondragenter = (event) => {
    event.preventDefault();
    if (++dragDepth === 1 && !button.disabled) card.classList.add("dragging");
  };
  card.ondragover = (event) => event.preventDefault();
  card.ondragleave = () => {
    if (--dragDepth <= 0) card.classList.remove("dragging");
  };
  card.ondrop = (event) => {
    event.preventDefault();
    dragDepth = 0;
    card.classList.remove("dragging");
    upload(event.dataTransfer.files);
  };
}

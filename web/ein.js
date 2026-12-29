"use strict";

const selectedShipments = new Map();
let einSubmitting = false, einDefaultsLoaded = false, einHasActiveJobs = false;
const einDialog = $("#ein-settings"), einForm = $("#ein-form");

function updateShipmentSelection() {
  $("#ein-selected").textContent = "已选 " + selectedShipments.size + " 条";
  $("#ein-execute").disabled = !selectedShipments.size || einSubmitting;
  $("#ein-clear").disabled = !selectedShipments.size || einSubmitting;
}

function decorateShipmentTable(table, group) {
  table.classList.add("selectable-table");
  const checkboxes = [];
  const phoneColumn = group.columns.findIndex(column => column.field_key === "phone");
  for (const [index, row] of Array.from(table.tBodies[0].rows).entries()) {
    const source = group.row_numbers[index], key = group.sheet_id + ":" + source;
    const application = group.applications[String(source)];
    const unavailable = application && (["running", "succeeded", "uncertain"].includes(application.state) || application.submitted_at);
    const select = element("input");
    select.type = "checkbox";
    select.disabled = Boolean(unavailable || !group.rows[index][phoneColumn]);
    if (select.disabled) selectedShipments.delete(key);
    select.checked = selectedShipments.has(key);
    select.setAttribute("aria-label", "选择 " + group.name + " 原行 " + source);
    const cell = element("td", null, "select-cell");
    cell.append(select);
    row.prepend(cell);
    checkboxes.push(select);
    select.onchange = () => {
      if (select.checked) selectedShipments.set(key, [group.sheet_id, source]);
      else selectedShipments.delete(key);
      updateShipmentSelection();
      updateAll();
    };
    const status = element("td", null, "application-progress");
    if (!application) status.append(element("span", "未关联", "null-value"));
    else {
      const label = {pending: application.error ? "待补充" : "排队中", running: "执行中", succeeded: "成功", failed: "失败", uncertain: "待核对"}[application.state];
      status.append(element("strong", label));
      status.append(element("small", [application.first_name, application.last_name].filter(Boolean).join(" ").toUpperCase()));
      if (application.step) status.append(element("small", application.step));
      if (application.profile_no) status.append(element("small", "AdsPower " + application.profile_no));
      if (application.error) status.append(element("small", application.error, "application-error"));
      if (application.state === "succeeded" && !application.confirmation_path) {
        const retry = element("button", "补下载确认信", "row-detail");
        retry.onclick = async () => {
          retry.disabled = true;
          try {
            await api("/api/applications/" + application.id + "/download", {});
            toast("已提交确认信补下载任务");
            einHasActiveJobs = true;
          } catch (error) { toast(error.message, true); retry.disabled = false; }
        };
        status.append(retry);
      }
    }
    row.append(status);
  }
  const heading = table.tHead.rows[0];
  const allCell = element("th", null, "select-cell"), all = element("input");
  all.type = "checkbox";
  all.setAttribute("aria-label", "勾选本工作表当前页可执行的运单");
  const eligible = checkboxes.filter(box => !box.disabled);
  function updateAll() {
    all.disabled = !eligible.length;
    all.checked = Boolean(eligible.length) && eligible.every(box => box.checked);
    all.indeterminate = eligible.some(box => box.checked) && !all.checked;
  }
  all.onchange = () => {
    const checked = all.checked;
    for (const box of eligible) { box.checked = checked; box.onchange(); }
    updateAll();
  };
  allCell.append(all);
  heading.prepend(allCell);
  heading.append(element("th", "申请进度", "application-progress"));
  updateAll();
  updateShipmentSelection();
}

$("#ein-execute").onclick = async () => {
  if (!selectedShipments.size || einSubmitting) return;
  $("#ein-error").hidden = true;
  try {
    if (!einDefaultsLoaded) {
      const defaults = await api("/api/applications/defaults");
      for (const [key, value] of Object.entries(defaults)) einForm.elements.namedItem(key).value = value;
      einDefaultsLoaded = true;
    }
    $("#ein-summary").textContent = "为所选 " + selectedShipments.size + " 条运单依次关联未使用的 HISSN 资料，并通过当前 AdsPower 配置执行申请。";
    $("#ein-designee").hidden = $("#ein-role").value === "owner";
    einDialog.showModal();
  } catch (error) { toast(error.message, true); }
};
$("#ein-role").onchange = () => { $("#ein-designee").hidden = $("#ein-role").value === "owner"; };
$("#ein-clear").onclick = () => {
  selectedShipments.clear();
  updateShipmentSelection();
  loadData("fedex", dataPositions.fedex.page, dataPositions.fedex.size, true);
};
einForm.onsubmit = async event => {
  event.preventDefault();
  if (einSubmitting || !selectedShipments.size) return;
  einSubmitting = true;
  $("#ein-submit").disabled = true;
  $("#ein-error").hidden = true;
  updateShipmentSelection();
  try {
    await overview();
    const options = Object.fromEntries(new FormData(einForm));
    const rows = Array.from(selectedShipments.values());
    const requestKey = "ssn-ein-pending-request";
    let requestId = sessionStorage.getItem(requestKey);
    if (!requestId) { requestId = crypto.randomUUID(); sessionStorage.setItem(requestKey, requestId); }
    const result = await api("/api/applications", { request_id: requestId, revision: config.revision, rows, options });
    sessionStorage.removeItem(requestKey);
    selectedShipments.clear();
    einDialog.close();
    einHasActiveJobs = true;
    toast("已提交 " + result.ids.length + " 条申请任务");
    await loadData("fedex", dataPositions.fedex.page, dataPositions.fedex.size, true);
  } catch (error) {
    if (error.status && error.status < 500) sessionStorage.removeItem("ssn-ein-pending-request");
    $("#ein-error").textContent = error.message;
    $("#ein-error").hidden = false;
  } finally {
    einSubmitting = false;
    $("#ein-submit").disabled = false;
    updateShipmentSelection();
  }
};
document.addEventListener("data:loaded", event => {
  einHasActiveJobs = event.detail.groups.some(group => Object.values(group.applications).some(application =>
    application.state === "running" || (application.state === "pending" && !application.error) ||
    (application.state === "succeeded" && !application.confirmation_path && !application.error)));
});
setInterval(() => {
  if (view !== "data" || document.hidden || einDialog.open || !einHasActiveJobs) return;
  if ($("#data-" + selectedDataset).getAttribute("aria-busy") === "true") return;
  const position = dataPositions[selectedDataset];
  loadData(selectedDataset, position.page, position.size, true);
}, 4000);
if (view === "data") document.dispatchEvent(new Event("data:show"));

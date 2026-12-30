"use strict";

const selectedIdentities = new Map();
let einSubmitting = false, einDefaultsLoaded = false, einHasActiveJobs = false;
const einDialog = $("#ein-settings"), einForm = $("#ein-form");
const identityNameDialog = $("#identity-name-dialog"), identityNameForm = $("#identity-name-form");
let editingIdentityName = null, identityNameSaving = false;

async function openIdentityName(sheetId, sourceRow, button) {
  button.disabled = true;
  try {
    const info = await api("/api/data/hissn/" + sheetId + "/" + sourceRow + "/name");
    editingIdentityName = info;
    $("#identity-name-title").textContent = info.editable ? "编辑姓名" : "查看姓名";
    $("#identity-name-source").textContent = "HISSN 工作表 " + sheetId + " · 原行 " + sourceRow;
    for (const [key, id] of [["first_name", "first"], ["middle_name", "middle"], ["last_name", "last"]]) {
      const input = identityNameForm.elements.namedItem(key);
      input.value = info[key];
      input.readOnly = !info.editable;
      $("#identity-original-" + id).textContent = info.original[key] || "未提供";
    }
    $("#identity-name-save").disabled = !info.editable;
    $("#identity-name-error").textContent = info.edit_block_reason;
    $("#identity-name-error").hidden = !info.edit_block_reason;
    identityNameDialog.showModal();
  } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; }
}

identityNameForm.onsubmit = async event => {
  event.preventDefault();
  if (!editingIdentityName?.editable || identityNameSaving) return;
  identityNameSaving = true;
  $("#identity-name-save").disabled = true;
  $("#identity-name-error").hidden = true;
  try {
    const info = editingIdentityName;
    const names = Object.fromEntries(new FormData(identityNameForm));
    await api("/api/data/hissn/" + info.sheet_id + "/" + info.source_row + "/name", { ...names, revision: info.revision });
    identityNameDialog.close();
    toast("姓名已保存，原始姓名仍保留");
    if (view === "data" && selectedDataset === "hissn") {
      await loadData("hissn", dataPositions.hissn.page, dataPositions.hissn.size, true);
    }
  } catch (error) {
    $("#identity-name-error").textContent = error.message;
    $("#identity-name-error").hidden = false;
  } finally {
    identityNameSaving = false;
    $("#identity-name-save").disabled = !editingIdentityName?.editable;
  }
};

function updateIdentitySelection() {
  $("#ein-selected").textContent = "已选 " + selectedIdentities.size + " 条 HISSN 资料";
  $("#ein-execute").disabled = !selectedIdentities.size || einSubmitting;
  $("#ein-clear").disabled = !selectedIdentities.size || einSubmitting;
}

function decorateIdentityTable(table, group) {
  table.classList.add("selectable-table");
  const checkboxes = [];
  for (const [index, row] of Array.from(table.tBodies[0].rows).entries()) {
    const source = group.row_numbers[index], key = group.sheet_id + ":" + source;
    const application = group.applications[String(source)];
    const unavailable = application && (["running", "succeeded", "uncertain"].includes(application.state) ||
      application.submitted_at || (application.state === "pending" && !application.error));
    const select = element("input");
    select.type = "checkbox";
    select.disabled = Boolean(unavailable);
    if (select.disabled) selectedIdentities.delete(key);
    select.checked = selectedIdentities.has(key);
    select.setAttribute("aria-label", "选择 " + group.name + " 原行 " + source);
    const cell = element("td", null, "select-cell");
    cell.append(select);
    row.prepend(cell);
    const nameColumn = group.columns.findIndex(column => column.field_key === "first_name");
    const nameInfo = group.identities[String(source)];
    const editName = element("button", nameInfo.editable ? "编辑姓名" : "查看姓名", "row-detail identity-name-edit");
    editName.type = "button";
    editName.setAttribute("aria-label", (nameInfo.editable ? "编辑" : "查看") + "原行 " + source + " 的姓名");
    editName.onclick = () => openIdentityName(group.sheet_id, source, editName);
    row.cells[nameColumn + 2].append(editName);
    checkboxes.push(select);
    select.onchange = () => {
      if (select.checked) selectedIdentities.set(key, [group.sheet_id, source]);
      else selectedIdentities.delete(key);
      updateIdentitySelection();
      updateAll();
    };
    const status = element("td", null, "application-progress");
    if (!application) status.append(element("span", "未关联", "null-value"));
    else {
      const label = {pending: application.error ? "待补充" : "排队中", running: "执行中", succeeded: "成功", failed: "失败",
        uncertain: application.uncertainty_scope === "environment" ? "环境待核对" : "提交待核对"}[application.state];
      status.append(element("strong", label));
      status.append(element("small", [application.first_name, application.middle_name, application.last_name].filter(Boolean).join(" ").toUpperCase()));
      if (application.step) status.append(element("small", application.step));
      if (application.profile_no) status.append(element("small", "AdsPower " + application.profile_no));
      if (application.error) status.append(element("small", application.error, "application-error"));
      if (["pending", "running", "uncertain"].includes(application.state) && application.last_result) {
        status.append(element("small", "上次结果 " + application.last_result + (application.last_error ? " · " + application.last_error : "")));
      }
      if (application.state === "succeeded" && !application.confirmation_available && !application.download_job_state) {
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
      const storageLabels = {unconfigured: "确认信已下载，等待配置服务器", pending: "确认信等待上传服务器",
        uploading: "确认信正在上传服务器", stored: "确认信已保存到服务器", failed: "确认信上传失败，将自动重试"};
      if (storageLabels[application.confirmation_storage_state]) status.append(element("small", storageLabels[application.confirmation_storage_state]));
      if (application.confirmation_storage_error) status.append(element("small", application.confirmation_storage_error, "application-error"));
      if (application.confirmation_local_available && ["", "failed"].includes(application.confirmation_storage_state)) {
        const upload = element("button", "重试上传确认信", "row-detail");
        upload.onclick = async () => {
          upload.disabled = true;
          try {
            await api("/api/applications/" + application.id + "/upload", {});
            toast("已提交确认信上传任务");
            einHasActiveJobs = true;
          } catch (error) { toast(error.message, true); upload.disabled = false; }
        };
        status.append(upload);
      }
    }
    row.append(status);
  }
  const heading = table.tHead.rows[0];
  const allCell = element("th", null, "select-cell"), all = element("input");
  all.type = "checkbox";
  all.setAttribute("aria-label", "勾选本工作表当前页可执行的 HISSN 资料");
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
  updateIdentitySelection();
}

$("#ein-execute").onclick = async () => {
  if (!selectedIdentities.size || einSubmitting) return;
  $("#ein-error").hidden = true;
  try {
    if (!einDefaultsLoaded) {
      const defaults = await api("/api/applications/defaults");
      for (const [key, value] of Object.entries(defaults)) einForm.elements.namedItem(key).value = value;
      einDefaultsLoaded = true;
    }
    $("#ein-summary").textContent = "为所选 " + selectedIdentities.size + " 条 HISSN 资料依次关联未使用的 FedEx 电话，并通过当前 AdsPower 配置执行申请。";
    $("#ein-designee").hidden = $("#ein-role").value === "owner";
    einDialog.showModal();
  } catch (error) { toast(error.message, true); }
};
$("#ein-role").onchange = () => { $("#ein-designee").hidden = $("#ein-role").value === "owner"; };
$("#ein-clear").onclick = () => {
  selectedIdentities.clear();
  updateIdentitySelection();
  loadData("hissn", dataPositions.hissn.page, dataPositions.hissn.size, true);
};
einForm.onsubmit = async event => {
  event.preventDefault();
  if (einSubmitting || !selectedIdentities.size) return;
  einSubmitting = true;
  $("#ein-submit").disabled = true;
  $("#ein-error").hidden = true;
  updateIdentitySelection();
  try {
    await overview();
    const options = Object.fromEntries(new FormData(einForm));
    const rows = Array.from(selectedIdentities.values());
    const requestKey = "ssn-ein-hissn-pending-request";
    let requestId = sessionStorage.getItem(requestKey);
    if (!requestId) { requestId = crypto.randomUUID(); sessionStorage.setItem(requestKey, requestId); }
    const result = await api("/api/applications", { request_id: requestId, kind: "hissn", revision: config.revision, rows, options });
    sessionStorage.removeItem(requestKey);
    selectedIdentities.clear();
    einDialog.close();
    einHasActiveJobs = true;
    toast("已提交 " + result.ids.length + " 条申请任务");
    await loadData("hissn", dataPositions.hissn.page, dataPositions.hissn.size, true);
  } catch (error) {
    if (error.status && error.status < 500) sessionStorage.removeItem("ssn-ein-hissn-pending-request");
    $("#ein-error").textContent = error.message;
    $("#ein-error").hidden = false;
  } finally {
    einSubmitting = false;
    $("#ein-submit").disabled = false;
    updateIdentitySelection();
  }
};
document.addEventListener("data:loaded", event => {
  einHasActiveJobs = event.detail.groups.some(group => Object.values(group.applications).some(application =>
    application.state === "running" || (application.state === "pending" && !application.error) ||
    (application.state === "succeeded" && !application.confirmation_available && !application.error) ||
    ["pending", "uploading", "failed"].includes(application.confirmation_storage_state)));
});
setInterval(() => {
  if (view !== "data" || document.hidden || einDialog.open || identityNameDialog.open || identityNameSaving || !einHasActiveJobs) return;
  if ($("#data-" + selectedDataset).getAttribute("aria-busy") === "true") return;
  const position = dataPositions[selectedDataset];
  loadData(selectedDataset, position.page, position.size, true);
}, 4000);
if (view === "data") document.dispatchEvent(new Event("data:show"));

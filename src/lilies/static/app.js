"use strict";
const $ = id => document.getElementById(id);
const api = "/api/v1";
const labels = {idle:"待启动", pending:"等待中", queued:"已排队", running:"运行中", completed:"已完成",
  failed:"失败", interrupted:"已中断", reviewed:"已保存", resubmitted:"已提交"};
let catalog = [], activePackage, runId = "", epoch = 0, timer, busy = false;
let slots = [], parameters = [], reviews = [], uploadsPending = 0, recentUploads = [];
let contractNodes = {}, healthTicket = 0, chatPending = false;
const healthLabels = {green:"契约一致 (GREEN)", amber:"契约漂移预警 (AMBER)", red:"契约不匹配 (RED)",
  unpinned:"未固定契约 (UNPINNED)", lite:"无大模型节点 (LITE)"};

function light(badge, health) {
  badge.dataset.health = health.status;
  badge.textContent = healthLabels[health.status];
  badge.title = [health.message, health.actual_hash, health.expected_hash].filter(Boolean).join("\n");
}
function currentVersion(pkg) {
  return pkg && catalog.some(p => p.package_dir === pkg.package_dir && p.version === pkg.version);
}
async function refreshHealth(pkg) {
  const ticket = ++healthTicket, badge = $("contract-health-badge");
  contractNodes = {}; badge.textContent = pkg ? "读取契约中" : "未选择工作流";
  badge.removeAttribute("data-health"); badge.title = "";
  for (const item of $("dag-nodes").querySelectorAll(".contract-light")) {
    item.textContent = "待检查"; item.removeAttribute("data-health"); item.title = "";
  }
  if (!pkg) return;
  if (!currentVersion(pkg)) {
    badge.textContent = "历史版本 · v" + pkg.version;
    return;
  }
  try {
    const data = await request("/contracts/health?package_id=" + encodeURIComponent(pkg.package_id));
    if (ticket !== healthTicket) return;
    contractNodes = data.nodes;
    const nodes = Object.values(contractNodes);
    const status = ["red","amber","unpinned","green"].find(s => nodes.some(n => n.status === s));
    light(badge, nodes.find(n => n.status === status) || {status:"lite"});
    badge.title += "\nCopilot · " + data.copilot.status + " · " + data.copilot.actual_hash;
    for (const card of $("dag-nodes").children) {
      const nodeBadge = card.querySelector(".contract-light");
      if (nodeBadge && contractNodes[card.dataset.nodeId]) light(nodeBadge, contractNodes[card.dataset.nodeId]);
    }
  } catch (err) {
    if (ticket === healthTicket) { badge.textContent = "契约状态不可用"; badge.title = err.message; }
  }
}

function el(tag, text, cls) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}
function option(text, value) { return new Option(text, value); }
function notice(text = "") { $("notice").textContent = text; $("notice").hidden = !text; }
async function request(path, method = "GET", body) {
  const response = await fetch(api + path, {method, headers: body ? {"Content-Type":"application/json"} : {},
    body: body ? JSON.stringify(body) : undefined});
  const data = await response.json();
  if (!response.ok) {
    const error = Error(data.detail?.error || (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)));
    error.status = response.status;
    throw error;
  }
  return data;
}
function handle(action) { return async event => { try { await action(event); } catch (error) { notice(error.message); } }; }
function buttons() {
  $("btn-run-workflow").disabled = busy || uploadsPending > 0 || !currentVersion(activePackage);
  $("btn-rerun-quarantine").disabled = busy || !reviews.some(r => r.status === "reviewed" || r.dirty.size);
}
function renderDag(events = []) {
  const latest = new Map(events.map(e => [e.node_id, e]));
  const area = $("dag-nodes");
  area.replaceChildren();
  const nodes = activePackage?.nodes || Array.from(latest.values(), e => ({id:e.node_id,type:e.node_type,depends_on:[]}));
  for (const node of nodes) {
    const event = latest.get(node.id) || {}, state = event.status || "idle";
    if (node.depends_on.length) area.append(el("div","↓ " + node.depends_on.join(" + "),"edges"));
    const card = el("article",undefined,"node");
    card.dataset.nodeId = node.id; card.dataset.nodeStatus = state;
    const head = el("div",undefined,"node-head");
    head.append(el("strong",node.title || node.id),el("span",labels[state],"pill"));
    if (node.type === "llm_step") {
      const badge = el("span","待检查","pill contract-light");
      if (contractNodes[node.id]) light(badge,contractNodes[node.id]);
      head.append(badge);
    }
    card.append(head,el("span",node.type,"pill"),el("div",
      "输入 " + (event.rows_in ?? "—") + " / 输出 " + (event.rows_out ?? "—") + " / 隔离 " +
      (event.rows_quarantined ?? "—") + " · " + (event.duration_ms ?? "—") + " ms","meta"));
    area.append(card);
  }
}
function mapping(slot, headers) {
  slot.mapBox.replaceChildren();
  if (!slot.schema) return;
  const table = el("table",undefined,"mapping");
  table.dataset.mappingTable = slot.schema.table_key;
  const head = table.createTHead().insertRow();
  head.append(el("th","标准列"),el("th","文件表头"));
  const body = table.createTBody();
  for (const col of slot.schema.columns) {
    const select = el("select");
    select.dataset.canonicalCol = col.canonical_name;
    select.setAttribute("aria-label", col.label || col.canonical_name);
    select.add(option("-- 自动/未选 --",""));
    headers.forEach(h => select.add(option(h,h)));
    select.value = [col.canonical_name,...col.aliases].find(h => headers.includes(h)) || "";
    select.dataset.autoSource = select.value;
    const row = body.insertRow();
    row.insertCell().textContent = (col.label || col.canonical_name) + (col.required ? " *" : "");
    row.insertCell().append(select);
  }
  slot.mapBox.append(table);
}
function fileBase64(file) {
  return new Promise((resolve,reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.onerror = () => reject(Error("无法读取所选文件"));
    reader.readAsDataURL(file);
  });
}
function showPreview(slot, data) {
  slot.info.textContent = data.row_count + " 行 · " + data.headers.length + " 列";
  if (data.preview?.length) {
    const details = el("details");
    details.append(el("summary","预览样本"),el("pre",JSON.stringify(data.preview,null,2)));
    slot.info.append(details);
  }
  mapping(slot,data.headers);
}
async function previewSheet(slot) {
  const ticket = ++slot.ticket;
  slot.ready = false;
  slot.info.textContent = "正在读取工作表…";
  mapping(slot,[]);
  const result = await request("/uploads/" + slot.upload.upload_id + "/preview?sheet=" + encodeURIComponent(slot.sheet.value));
  if (slot.ticket === ticket) { showPreview(slot,result); slot.ready = true; }
}
function trackUpload(action) {
  return handle(async () => {
    uploadsPending++; buttons(); notice();
    try { await action(); } finally { uploadsPending--; buttons(); }
  });
}
function uploadOptions(slot) {
  const previous = slot.recent.value;
  const items = recentUploads.filter(item => item.kind === slot.spec.kind);
  if (slot.upload && !items.some(item => item.upload_id === slot.upload.upload_id)) items.push(slot.upload);
  slot.recent.replaceChildren(option("-- 选择已上传文件 --",""),
    ...items.map(item => option(item.filename,item.upload_id)));
  slot.recent.value = previous;
}
function inputSlot(spec, schema) {
  const box = el("div",undefined,"slot");
  box.append(el("h3",spec.key + (spec.required ? " *" : "")));
  const slot = {spec,schema,mapBox:el("div"),info:el("div",undefined,"preview"),ticket:0};
  if (spec.kind === "records") {
    slot.inline = el("textarea");
    slot.inline.placeholder = '[{"…": "…"}]';
    slot.inline.setAttribute("aria-label",spec.key);
    slot.inline.required = spec.required;
    slot.inline.onchange = handle(() => {
      const raw = JSON.parse(slot.inline.value || "[]");
      const rows = Array.isArray(raw) ? raw : Array.isArray(raw.records) ? raw.records : [raw];
      mapping(slot,Array.from(new Set(rows.flatMap(Object.keys))));
    });
    box.append(slot.inline);
  } else {
    const file = el("input");
    file.type = "file"; file.accept = "." + spec.kind; file.required = spec.required;
    file.dataset.slotFile = spec.key; file.setAttribute("aria-label",spec.key);
    const recentLabel = $("recent-upload-field").content.firstElementChild.cloneNode(true);
    slot.recent = recentLabel.querySelector("select"); slot.recent.dataset.slotUpload = spec.key;
    uploadOptions(slot);
    const sheetLabel = el("label","工作表");
    slot.sheet = el("select"); slot.sheet.dataset.slotSheet = spec.key; sheetLabel.append(slot.sheet);
    sheetLabel.hidden = true;
    slot.sheet.onchange = trackUpload(() => previewSheet(slot));
    function resetFile() {
      slot.upload = null; slot.ready = false; sheetLabel.hidden = true;
      slot.sheet.replaceChildren();
      slot.info.textContent = ""; mapping(slot,[]);
      file.required = spec.required;
      return ++slot.ticket;
    }
    async function bindUpload(data) {
      slot.upload = data; slot.recent.value = data.upload_id; file.required = false;
      if (data.sheets.length) {
        slot.sheet.replaceChildren(...data.sheets.map(s => option(s.name,s.name)));
        sheetLabel.hidden = false;
        slot.sheet.value = spec.sheet_name || data.selected_sheet;
        if (!slot.sheet.value) throw Error("请选择工作表，文件中缺少 " + spec.sheet_name);
        if (slot.sheet.value !== data.selected_sheet) { await previewSheet(slot); return; }
      }
      showPreview(slot,data); slot.ready = true;
    }
    file.onchange = trackUpload(async () => {
      const ticket = resetFile(), selected = file.files[0];
      slot.recent.value = "";
      if (!selected) return;
      if (selected.size > 32 * 1024 * 1024) throw Error("文件超过 32 MiB");
      slot.info.textContent = "正在检查文件…";
      const data = await request("/uploads","POST",{filename:selected.name,content_base64:await fileBase64(selected)});
      recentUploads = [data,...recentUploads.filter(item => item.upload_id !== data.upload_id)].slice(0,32);
      slots.filter(s => s.recent).forEach(uploadOptions);
      if (ticket === slot.ticket) await bindUpload(data);
    });
    slot.recent.onchange = trackUpload(async () => {
      const token = slot.recent.value;
      const item = recentUploads.find(upload => upload.upload_id === token) || slot.upload;
      const ticket = resetFile();
      file.value = "";
      if (!token) return;
      slot.info.textContent = "正在读取文件…";
      const data = await request("/uploads/" + token + "/preview");
      if (ticket === slot.ticket) await bindUpload({...item,...data,sheets:item.sheets});
    });
    box.append(file,recentLabel,sheetLabel);
  }
  mapping(slot,[]); box.append(slot.info,slot.mapBox); slots.push(slot);
  return box;
}
function parameter(spec) {
  const label = el("label",spec.label || spec.name);
  const choices = spec.choices || (spec.param_type === "bool" ? [true,false] : null);
  const field = el(choices ? "select" : "input");
  if (choices) {
    field.add(option("-- 未选 --",""));
    choices.forEach(v => field.add(option(typeof v === "string" ? v : JSON.stringify(v),JSON.stringify(v))));
    field.value = spec.default == null ? "" : JSON.stringify(spec.default);
  } else {
    field.type = ["int","float"].includes(spec.param_type) ? "number" : "text";
    if (field.type === "number") field.step = spec.param_type === "int" ? "1" : "any";
    if (spec.min_value != null) field.min = spec.min_value;
    if (spec.max_value != null) field.max = spec.max_value;
    field.value = spec.default ?? "";
  }
  field.required = spec.required; field.dataset.paramInput = spec.name;
  parameters.push({spec,field,choices}); label.append(field); return label;
}
function setPackage(pkg) {
  activePackage = pkg; slots = []; parameters = [];
  refreshHealth(pkg);
  $("package-select").value = pkg?.package_dir || "";
  $("flow-name").textContent = pkg?.name || "工作流不可用";
  $("flow-version").textContent = pkg ? "v" + pkg.version : "";
  const area = $("intake-fields"); area.replaceChildren();
  for (const node of pkg?.nodes || []) {
    if (node.type !== "input_form") continue;
    const form = node.config;
    for (const spec of form.inputs) area.append(inputSlot(spec,form.column_mappings.find(s => s.table_key === (spec.column_mapping_key ?? spec.key))));
    if (form.parameters.length) {
      const group = el("div",undefined,"params"); group.append(el("h3","运行参数"),...form.parameters.map(parameter)); area.append(group);
    }
  }
  renderDag(); buttons();
}
function payload() {
  const inputs = Object.create(null), column_mappings = Object.create(null), params = Object.create(null), sheet_selections = Object.create(null);
  for (const slot of slots) {
    if (slot.inline?.value) inputs[slot.spec.key] = JSON.parse(slot.inline.value);
    else if (slot.upload && slot.ready) inputs[slot.spec.key] = {upload_id:slot.upload.upload_id};
    else if (slot.spec.required || slot.upload || slot.recent?.value) throw Error("请完成输入：" + slot.spec.key);
    else continue;
    if (slot.sheet?.value) sheet_selections[slot.spec.key] = slot.sheet.value;
    if (slot.schema) {
      const key = slot.schema.table_key, overrides = Object.create(null);
      const selectedHeaders = new Set();
      for (const select of slot.mapBox.querySelectorAll("select")) {
        if (!select.value) continue;
        if (selectedHeaders.has(select.value)) throw Error("文件表头重复映射：" + select.value);
        selectedHeaders.add(select.value);
        if (select.value !== select.dataset.autoSource) overrides[select.value] = select.dataset.canonicalCol;
      }
      if (column_mappings[key] && JSON.stringify(column_mappings[key]) !== JSON.stringify(overrides)) throw Error("共享映射不一致：" + key);
      column_mappings[key] = overrides;
    }
  }
  for (const {spec,field,choices} of parameters) {
    if (field.value !== "") params[spec.name] = choices ? JSON.parse(field.value) : field.type === "number" ? field.valueAsNumber : field.value;
  }
  return {package_dir:activePackage.package_dir,inputs,column_mappings,params,sheet_selections};
}
function renderResults(run = {}) {
  const summary = run.summary || {};
  $("metric-status").textContent = labels[run.status] || "待运行";
  $("metric-passed").textContent = summary.passed_count ?? "—";
  $("metric-quarantined").textContent = summary.quarantined_count ?? "—";
  $("metric-conservation").textContent = summary.conservation_passed == null ? "—" : summary.conservation_passed ? "通过" : "失败";
  const numbers = $("step-numbers"); numbers.replaceChildren();
  for (const [node, values] of Object.entries(summary.step_numbers || {})) {
    for (const [key,value] of Object.entries(values)) numbers.append(el("span",node + " / " + key + " · " + value,"pill"));
  }
  const links = $("downloads"); links.replaceChildren();
  for (const artifact of run.status === "completed" ? run.artifacts || [] : []) {
    const link = el("a","↓ " + artifact.name); link.dataset.downloadArtifact = artifact.name;
    link.href = api + "/runs/" + encodeURIComponent(run.run_id) + "/artifacts/" + artifact.id + "/download"; links.append(link);
  }
}
async function saveRow(row, id) {
  if (!row.dirty.size) return;
  const updates = Object.fromEntries(row.dirty);
  await request("/runs/" + encodeURIComponent(id) + "/quarantine/" + row.id,"PATCH",{updates});
  if (id !== runId) return;
  for (const [key,value] of Object.entries(updates)) if (row.dirty.get(key) === value) row.dirty.delete(key);
  row.status = "reviewed"; row.save.textContent = row.dirty.size ? "保存" : "已保存"; row.save.disabled = !row.dirty.size; buttons();
}
function renderReviews(rows) {
  reviews = rows;
  $("quarantine-count").textContent = rows.length;
  const body = $("quarantine-table").tBodies[0]; body.replaceChildren();
  if (!rows.length) { const cell = body.insertRow().insertCell(); cell.colSpan = 4; cell.className = "empty"; cell.textContent = "暂无待复核异常行"; }
  for (const row of rows) {
    row.dirty = new Map();
    const tr = body.insertRow(); tr.insertCell().textContent = row.source_row_index;
    const context = tr.insertCell(), details = el("details");
    details.append(el("summary","原始记录"),el("pre",JSON.stringify(row.raw_row,null,2)));
    context.append(el("span",row.reason),details);
    const fieldCell = tr.insertCell();
    const fields = el("div",undefined,"review-fields");
    if (row.editable_columns.length > 3) {
      const editor = el("details");
      editor.append(el("summary","编辑 " + row.editable_columns.length + " 个字段"),fields);
      fieldCell.append(editor);
    } else {
      fieldCell.append(fields);
    }
    for (const key of row.editable_columns) {
      const label = el("label",key), field = el("input",undefined,"quarantine-edit-input");
      const values = {...row.raw_row,...row.edited_values}, original = values[key];
      field.value = typeof original === "string" ? original : JSON.stringify(original) ?? "";
      field.dataset.qrowId = row.id; field.dataset.col = key;
      field.oninput = () => {
        let value = field.value;
        const spec = slots.flatMap(s => s.schema?.columns || []).find(c => c.canonical_name === key);
        if (value === "") value = null;
        else if (spec?.dtype !== "string" && typeof original !== "string") { try { value = JSON.parse(value); } catch {} }
        row.dirty.set(key,value); row.save.disabled = false; row.save.textContent = "保存"; buttons();
      };
      label.append(field); fields.append(label);
    }
    const save = el("button",labels[row.status] && row.status !== "pending" ? labels[row.status] : "保存");
    row.save = save; save.id = "btn-save-qrow-" + row.id; save.disabled = true;
    save.onclick = handle(() => saveRow(row,runId)); tr.insertCell().append(save);
  }
  buttons();
}
async function historyList() {
  const data = await request("/runs?compact=true");
  $("run-history-select").replaceChildren(option("新建运行",""),...data.runs.map(r =>
    option(r.package_id + " · " + (labels[r.status] || r.status) + " · " + r.run_id.slice(0,10),r.run_id)));
  $("run-history-select").value = runId;
}
function resetView(id) {
  clearTimeout(timer); epoch++; runId = id; notice(); renderResults(); renderReviews([]); renderDag();
}
async function observe(id, openPackage = false) {
  const serial = epoch, path = "/runs/" + encodeURIComponent(id);
  const [run, events] = await Promise.all([
    request(path + "?compact=true&include_package=" + openPackage), request(path + "/events")
  ]);
  if (serial !== epoch) return;
  if (openPackage) setPackage(run.package);
  renderResults(run); renderDag(events);
  if (["pending","running"].includes(run.status)) {
    timer = setTimeout(handle(() => observe(id)),450);
  } else {
    const [rows, finalEvents] = await Promise.all([request(path + "/quarantine"),request(path + "/events")]);
    if (serial !== epoch) return;
    renderDag(finalEvents); renderReviews(rows);
    if (run.error_message) notice(run.error_message);
    await historyList();
  }
}
async function start(action) {
  if (busy) return;
  let serial = epoch;
  busy = true; buttons();
  try {
    const result = await action();
    if (serial !== epoch) return;
    resetView(result.run_id); serial = epoch;
    await historyList();
    if (serial === epoch) await observe(result.run_id);
  } catch (error) {
    if (serial === epoch) throw error;
  } finally { busy = false; buttons(); }
}
$("intake-form").onsubmit = handle(async e => {
  e.preventDefault();
  const serial = epoch;
  await start(async () => {
    try { return await request("/runs/async","POST",payload()); }
    catch (error) {
      if (error.status === 409 && serial === epoch) {
        notice(error.message);
        const data = await request("/packages");
        if (serial === epoch) {
          const id = activePackage?.package_id;
          resetView(""); $("run-history-select").value = "";
          showCatalog(data,id);
          notice(error.message);
        }
      }
      throw error;
    }
  });
});
$("btn-rerun-quarantine").onclick = handle(() => {
  const id = runId;
  return start(async () => {
    for (const row of reviews) await saveRow(row,id);
    return request("/runs/" + encodeURIComponent(id) + "/quarantine/rerun","POST",{async_run:true});
  });
});
$("package-select").onchange = () => {
  resetView(""); $("run-history-select").value = ""; setPackage(catalog.find(p => p.package_dir === $("package-select").value));
};
$("run-history-select").onchange = handle(async e => {
  resetView(e.target.value); if (runId) await observe(runId,true);
});
$("btn-refresh-runs").onclick = handle(() => Promise.all([historyList(),refreshHealth(activePackage)]));
async function askCopilot(message) {
  if (chatPending || !message.trim()) return;
  const messages = $("copilot-messages");
  const buttons = ["btn-copilot-guide","btn-copilot-explain","btn-copilot-send"].map($);
  const context = {package_id:activePackage?.package_id,run_id:runId || undefined};
  chatPending = true; buttons.forEach(b => b.disabled = true);
  messages.append(el("p","你 · " + message));
  try {
    const data = await request("/copilot/chat","POST",{message,context});
    messages.append(el("p",["助手 · " + data.reply,...data.suggested_actions].join("\n")));
    if (data.tool_trace.some(t => t.name === "trigger_deployed_workflow")) await historyList();
  } catch (err) { messages.append(el("p","请求失败 · " + err.message)); }
  finally {
    chatPending = false; buttons.forEach(b => b.disabled = false); messages.scrollTop = messages.scrollHeight;
  }
}
$("copilot-form").onsubmit = handle(async e => {
  e.preventDefault(); const field = $("copilot-input"), message = field.value; field.value = ""; await askCopilot(message);
});
$("btn-copilot-guide").onclick = handle(() => askCopilot("填参引导"));
$("btn-copilot-explain").onclick = handle(() => askCopilot("解释当前异常行"));
function showCatalog(data, selectedId) {
  catalog = data.packages;
  $("package-select").replaceChildren(...catalog.map(p => option(p.name + " · v" + p.version,p.package_dir)));
  setPackage(catalog.find(p => p.package_id === selectedId) || catalog[0]);
}
handle(async () => {
  const [data,health,uploads] = await Promise.all([
    request("/packages"),fetch("/health").then(r => r.json()),request("/uploads"),historyList()
  ]);
  recentUploads = uploads;
  $("mode").textContent = health.sandbox_mode;
  showCatalog(data); renderReviews([]);
  if (data.errors.length) notice(data.errors.map(e => e.error).join(" / "));
  else if (!catalog.length) notice("暂无已部署工作流");
})();

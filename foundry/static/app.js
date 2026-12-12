"use strict";
const $ = id => document.getElementById(id);
const api = "/api/studio/";
const ns = "http://www.w3.org/2000/svg";
const types = {
  input_form: "输入表单", python_step: "脚本计算", http_step: "接口调用",
  llm_step: "模型判断", gate_step: "审核门禁"
};
let current, selected, templates, session, sequence = 0, matching = 0;
let opening = false, busy = false, polling = false, slotKey;
const cards = new Map();
const slots = [];

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function icon(id) {
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", "#" + id);
  svg.append(use);
  return svg;
}

function notice(message = "", error = false) {
  $("notice").hidden = !message;
  $("notice").textContent = message;
  $("notice").className = error ? "bad" : "ok";
}

async function request(path, body) {
  const response = await fetch(api + path, body === undefined ? {cache: "no-store"} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
  });
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401 && path !== "auth") await checkSession();
    const message = Array.isArray(data.detail)
      ? data.detail.map(e => e.loc.slice(1).join(".") + " 参数无效").join("，") : data.detail;
    throw new Error(message || "请求未完成");
  }
  return data;
}

function action(handler) {
  return async event => {
    event.preventDefault();
    try {
      await handler(event);
    } catch (err) {
      const dialog = document.querySelector("dialog[open]");
      if (dialog) dialog.querySelector(".bad").textContent = err.message;
      else notice(err.message, true);
    }
  };
}

async function checkSession() {
  session = await request("session");
  if (session.auth_required && !session.authenticated) {
    if (!$("login").open) $("login").showModal();
    return false;
  }
  return true;
}

async function projects() {
  const list = await request("projects");
  const choices = [...new Set([...list.recent, ...list.projects])];
  $("quick").replaceChildren(new Option("快速切换", ""));
  $("shortcuts").replaceChildren();
  for (const path of choices) {
    $("quick").add(new Option(path, path));
    const button = el("button", path);
    button.prepend(icon("folder"));
    button.onclick = action(() => openProject(path));
    $("shortcuts").append(button);
  }
  if (!choices.length) $("shortcuts").append(el("p", "工作区内还没有项目。选择上方模板新建，或在顶部输入已有项目的路径。"));
}

function options(items, preferred) {
  $("options").replaceChildren();
  for (const item of items) {
    const label = el("label", null, "choice row");
    const radio = el("input");
    radio.type = "radio";
    radio.name = "template_id";
    radio.value = item.template_id;
    radio.checked = item.template_id === (preferred || items[0].template_id);
    const detail = el("div");
    detail.append(el("strong", item.name), el("p", item.capabilities.join(" · ")));
    if (item.matched.length) detail.append(el("span", "命中 " + item.matched.join("、"), "ok"));
    if (item.missing.length) detail.append(el("span", "未覆盖 " + item.missing.join("、"), "warn"));
    label.append(radio, detail);
    $("options").append(label);
  }
}

function wizard(preferred) {
  matching++;
  $("wizard").reset();
  $("wizard").querySelector(".bad").textContent = "";
  options(templates, preferred);
  $("create").showModal();
}

async function start() {
  if (!await checkSession()) return;
  templates = (await request("templates")).templates;
  const hint = (session.lock_workspace ? "路径限于工作区 " : "相对路径起点为 ") + session.default_workspace;
  $("pathHint").textContent = hint + "。自动补齐 .lilies 后缀。";
  $("workspace").textContent = hint;
  $("tags").replaceChildren();
  for (const tag of new Set(templates.flatMap(t => t.capabilities))) {
    const label = el("label", tag);
    const box = el("input");
    box.type = "checkbox";
    box.value = tag;
    label.prepend(box);
    $("tags").append(label);
  }
  $("starters").replaceChildren();
  for (const [i, item] of templates.entries()) {
    const type = ["python_step", "http_step", "llm_step"][i];
    const button = el("button", null, type);
    button.append(icon(type), el("strong", item.name), el("p", item.capabilities.join(" · ")), el("span", "使用模板 →"));
    button.onclick = () => wizard(item.template_id);
    $("starters").append(button);
  }
  $("new").onclick = () => wizard();
  $("welcome").hidden = !!current;
  await projects();
  const path = new URLSearchParams(location.search).get("project");
  if (path) await openProject(path);
}

$("tags").onchange = action(async () => {
  const id = ++matching;
  const capabilities = Array.from($("tags").querySelectorAll(":checked"), box => box.value);
  const data = await request("templates/match", {capabilities});
  if (id === matching) options(data.templates);
});
$("cancel").onclick = () => $("create").close();
$("wizard").onsubmit = action(async () => {
  const data = Object.fromEntries(new FormData($("wizard")));
  const result = await request("project/init", {...data, package_id: data.package_id || null, name: data.name || null});
  $("create").close();
  await openProject(result.project);
});
$("login").oncancel = event => event.preventDefault();
$("signIn").onsubmit = action(async () => {
  await request("auth", {token: $("token").value});
  $("token").value = "";
  $("login").close();
  await start();
});

function files(items) {
  const tree = $("files");
  tree.replaceChildren();
  const folders = new Map([["", tree]]);
  function folder(path) {
    if (folders.has(path)) return folders.get(path);
    const parts = path.split("/");
    const title = el("summary", parts.pop() + "/");
    title.prepend(icon("folder"));
    const group = el("details");
    group.open = ["steps", "prompts"].includes(path);
    group.append(title);
    folder(parts.join("/")).append(group);
    folders.set(path, group);
    return group;
  }
  for (const item of items) {
    const parts = item.path.split("/");
    const row = el("div", null, "row entry");
    row.title = item.path;
    row.append(icon("file"), el("span", parts.pop()), el("small", item.size_bytes.toLocaleString() + " B"));
    folder(parts.join("/")).append(row);
  }
}

function field(parent, title, options, hint = "") {
  const label = el("label", title);
  const input = el(options ? "select" : "input");
  if (options) {
    for (const [value, name] of Object.entries(options)) input.add(new Option(name, value));
  } else {
    input.placeholder = hint;
    input.autocomplete = "off";
  }
  label.append(input);
  parent.append(label);
  return input;
}

function connection(name, model) {
  const group = el("div", null, "slot");
  const heading = el("h3", model ? "大模型槽位" : "HTTP 接口槽位");
  heading.append(el("code", name));
  group.append(heading);
  const mode = field(group, "连接模式", model ?
    {mock: "离线假数据 (Mock)", openai_compatible: "真实模型接口 (OpenAI 兼容)"} :
    {mock: "离线假数据 (Mock)", http: "真实测试接口 (HTTP)"});
  const fields = el("div");
  group.append(fields);
  const url = field(fields, model ? "模型接口地址 (endpoint_url)" : "接口地址 (base_url)", null,
    model ? "http://127.0.0.1:11434/v1" : "http://127.0.0.1:9001");
  const method = model ? field(fields, "模型名称 (served_model_name)", null, "请输入服务中的模型名") :
    field(fields, "鉴权方式", {none: "无密码", bearer: "令牌 (Bearer Token)", custom_header: "自定义请求头"});
  const header = model ? null : field(fields, "请求头名称", null, "X-Token");
  const secret = el("div");
  fields.append(secret);
  const source = field(secret, model ? "接口密钥（可选）" : "测试凭据",
    {inline_secret: "粘贴临时测试密码（仅驻留内存）", secret_env_var: "引用环境变量 env:VAR"});
  const key = field(secret, "凭据值");
  key.autocomplete = "new-password";
  function update() {
    fields.hidden = mode.value === "mock";
    if (header) header.parentElement.hidden = method.value !== "custom_header";
    secret.hidden = !model && method.value === "none";
    key.type = source.value === "inline_secret" ? "password" : "text";
    key.placeholder = key.type === "password" ? "仅在本次预览中使用" : "env:TEST_KEY";
    if (fields.hidden || secret.hidden) key.value = "";
  }
  mode.onchange = update;
  if (!model) method.onchange = update;
  source.onchange = () => { key.value = ""; update(); };
  update();
  $("connections").append(group);
  slots.push({model, name, key, read() {
    const data = {mode: mode.value};
    if (fields.hidden) return data;
    if (!url.value.trim()) throw new Error(name + " 缺少接口地址");
    if (model && !method.value.trim()) throw new Error(name + " 缺少模型名称");
    if (header && !header.parentElement.hidden && !header.value.trim()) throw new Error(name + " 缺少请求头名称");
    if (!model && !secret.hidden && !key.value) throw new Error(name + " 需要测试密码或环境变量");
    if (model) Object.assign(data, {endpoint_url: url.value.trim(), served_model_name: method.value.trim()});
    else Object.assign(data, {base_url: url.value.trim(), auth_mode: method.value,
                              auth_header_name: header.parentElement.hidden ? null : header.value.trim()});
    if (!secret.hidden && key.value) data[source.value] = key.value;
    return data;
  }});
}

function configure(state) {
  const signature = JSON.stringify([state.project, state.connector_slots, state.llm_slots]);
  if (signature === slotKey) return;
  slotKey = signature;
  $("connections").replaceChildren();
  slots.length = 0;
  state.connector_slots.forEach(slot => connection(slot.slot, false));
  state.llm_slots.forEach(name => connection(name, true));
}

function contract(node) {
  const cfg = node.config;
  switch (node.type) {
    case "http_step": return cfg.method === "GET" ? "GET · " + cfg.path :
      [cfg.method, cfg.records_key && "仅消费 " + cfg.records_key, "幂等"].filter(Boolean).join(" · ");
    case "python_step": return cfg.script.split("/").pop();
    case "llm_step": return "JSON Schema";
    case "input_form": return [cfg.inputs.length && "数据输入", cfg.column_mappings.length && "列名映射",
      cfg.parameters.length && "参数设置"].filter(Boolean).join(" · ") || "输入";
    case "gate_step": return [...new Set(cfg.conservation_rules.map(r => r.kind === "row_count" ?
      "行数守恒" : "数值守恒"))].join(" · ") || "异常分流";
  }
}

function inspect(node) {
  selected = node.id;
  cards.forEach((card, id) => card.setAttribute("aria-pressed", String(id === selected)));
  const panel = $("detail");
  const title = el("div", null, "row " + node.type);
  title.append(icon(node.type), el("strong", node.title || types[node.type]));
  const cfg = node.config;
  const meta = el("dl");
  function line(name, value) {
    if (value) meta.append(el("dt", name), el("dd", value));
  }
  line("节点标识", node.id);
  line("节点类型", node.type);
  line("上游依赖", node.depends_on.join("、") || "流程起点");
  line("下游节点", current.edges.filter(e => e.source === node.id).map(e => e.target).join("、") || "流程终点");
  line("脚本文件", cfg.script);
  line("输入绑定", cfg.source_step || cfg.inputs?.map(s => s.key).join("、"));
  line("输出字段", cfg.output_keys?.join("、") || cfg.output_field);
  line("记录字段", cfg.records_key);
  line("接口槽位", cfg.connector_slot);
  line("模型槽位", cfg.model_slot);
  line("提示文件", cfg.prompt_template);
  panel.replaceChildren(title, meta);
  if (node.contract_hash) panel.append(el("h3", "契约哈希 · Canonical Contract Hash"), el("code", node.contract_hash));
  panel.append(el("h3", "配置与约束"), el("pre", JSON.stringify(cfg, null, 2)));
}

function connect() {
  const svg = $("links");
  svg.replaceChildren();
  if (!current?.valid) return;
  const base = svg.getBoundingClientRect();
  for (const edge of current.edges) {
    const a = cards.get(edge.source).getBoundingClientRect();
    const b = cards.get(edge.target).getBoundingClientRect();
    const x = a.left + a.width / 2 - base.left, y = a.bottom - base.top;
    const u = b.left + b.width / 2 - base.left, v = b.top - base.top;
    const path = document.createElementNS(ns, "path");
    const mid = (y + v) / 2;
    path.setAttribute("d", `M${x} ${y} C${x} ${mid} ${u} ${mid} ${u} ${v - 3} m-4 -5 l4 5 4 -5`);
    svg.append(path);
  }
}

function graph(state) {
  const ranks = new Map(), rows = [];
  cards.clear();
  $("nodes").replaceChildren();
  $("detail").replaceChildren();
  $("projectTitle").textContent = state.valid ?
    [state.package_meta.name, "v" + state.package_meta.version, state.nodes.length + " 个节点"].join("   /   ") : "等待修复";
  if (!state.valid) {
    $("nodes").append(el("p", "编译未通过，请查看下方诊断。"));
    $("detail").append(el("p", "修复后自动更新节点契约。"));
    return connect();
  }
  for (const node of state.nodes) {
    const rank = Math.max(0, ...node.depends_on.map(p => ranks.get(p) + 1));
    ranks.set(node.id, rank);
    if (!rows[rank]) {
      rows[rank] = el("div", null, "rank");
      $("nodes").append(rows[rank]);
    }
    const button = el("button", null, "node " + node.type);
    const name = el("div");
    name.append(el("strong", node.title || types[node.type]), el("code", node.id));
    const labels = el("div", null, "labels");
    labels.append(el("small", types[node.type]), el("span", contract(node)));
    button.append(icon(node.type), name, labels);
    button.onclick = () => inspect(node);
    cards.set(node.id, button);
    rows[rank].append(button);
  }
  inspect(state.nodes.find(n => n.id === selected) || state.nodes[0]);
  connect();
}
new ResizeObserver(connect).observe($("nodes"));

function revisions() {
  const {project, revision, preview, last_bundle: bundle, valid} = current;
  function pill(id, label, data) {
    const same = data && data.project === project && data.revision === revision;
    const other = data && data.project !== project;
    $(id).className = data ? (same ? "ok" : "warn") : "";
    $(id).title = data ? data.project + " · " + data.revision : "";
    const value = data ? (other ? "其他项目" : data.revision.slice(0, 8)) : "—";
    $(id).textContent = label + "  " + value + (data?.preview_id ? "  #" + data.preview_id : "");
  }
  pill("source", "源码修订", current);
  pill("preview", "当前预览", preview);
  pill("latest", "最近打包", bundle);
  $("sync").disabled = $("export").disabled = busy || !valid || opening;
  $("live").hidden = !preview;
  if (preview) {
    $("live").href = "/";
    $("live").textContent = "企业端预览 #" + preview.preview_id + " · " +
      (preview.project !== project ? "其他项目" : preview.revision === revision ? "已同步" : "源码已更新") + " ↗";
    $("live").title = preview.project;
  }
  const download = $("download");
  download.setAttribute("aria-disabled", String(!bundle));
  if (!bundle) {
    download.removeAttribute("href");
    $("receipt").textContent = "还没有交付包。导出后可在这里核对文件和校验值。";
  } else if (download.getAttribute("href") !== bundle.download_url) {
    download.href = bundle.download_url;
    const link = el("a", "点击下载 .lilies.tar");
    link.href = bundle.download_url;
    $("receipt").replaceChildren(el("code", bundle.path),
      el("p", bundle.size_bytes.toLocaleString() + " 字节 · SHA-256"), el("code", bundle.sha256), link);
  }
}

function display(state) {
  const changed = current?.project !== state.project;
  if (changed) {
    selected = null;
    $("sandbox").value = "subprocess_dev";
  }
  current = state;
  $("welcome").hidden = true;
  document.querySelector("main").hidden = false;
  $("poll").textContent = "实时投影";
  $("poll").className = "ok";
  if (changed || !state.unchanged) {
    files(state.files);
    configure(state);
    graph(state);
    $("command").textContent = state.pytest_command;
    $("status").textContent = state.valid ? "静态编译校验通过" : "校验未通过";
    $("status").className = state.valid ? "ok" : "bad";
    $("copyErrors").hidden = state.valid;
    $("errors").replaceChildren(...state.diagnostics.map(d =>
      el("p", [d.file, d.field, d.message].filter(Boolean).join(" · "), "bad")));
    if (state.valid) $("errors").append(el("p", state.files.length + " 个源码文件 · " + state.nodes.length +
      " 个节点 · " + state.edges.length + " 条依赖关系"));
  }
  revisions();
}

async function openProject(project) {
  const id = ++sequence;
  opening = true;
  if (current) revisions();
  notice();
  try {
    const state = await request("project/state?" + new URLSearchParams({project, force: 1}));
    if (id !== sequence) return;
    $("path").value = state.project;
    history.replaceState(null, "", "?" + new URLSearchParams({project: state.project}));
    display(state);
    await projects();
  } catch (err) {
    if (id === sequence) {
      if (current) $("path").value = current.project;
      $("quick").value = "";
      notice(err.message, true);
    }
  } finally {
    if (id === sequence) {
      opening = false;
      if (current) revisions();
    }
  }
}

async function poll(force = false) {
  if (!current || opening || $("login").open || (polling && !force)) return;
  const id = ++sequence;
  polling = true;
  try {
    const query = new URLSearchParams({project: current.project, since: current.revision, force: force ? 1 : 0});
    const state = await request("project/state?" + query);
    if (id === sequence) display(state);
  } catch (err) {
    if (id === sequence) {
      $("poll").textContent = "连接中断";
      $("poll").className = "bad";
      notice(err.message, true);
    }
  } finally {
    polling = false;
  }
}

async function build(preview) {
  const {project, revision} = current;
  const body = {project, expected_revision: revision};
  if (preview) {
    body.sandbox_mode = $("sandbox").value;
    for (const [key, model] of [["llm_models", true], ["connectors", false]]) {
      body[key] = Object.fromEntries(slots.filter(s => s.model === model).map(s => [s.name, s.read()]));
    }
  }
  busy = true;
  revisions();
  notice(preview ? "正在创建隔离预览…" : "正在生成交付包…");
  try {
    const data = await request("project/" + (preview ? "preview" : "bundle"), body);
    if (project !== current.project) return;
    if (preview) {
      slots.forEach(s => { if (s.key.type === "password") s.key.value = ""; });
      notice("已同步企业端预览 #" + data.preview_id + "，可在左侧重新打开。");
      window.open("/", "_blank", "noopener");
    } else notice("已导出 " + data.filename);
  } finally {
    busy = false;
    revisions();
    await poll(true);
  }
}

async function copy(text) {
  if (navigator.clipboard) await navigator.clipboard.writeText(text);
  else {
    const area = el("textarea");
    area.value = text;
    document.body.append(area);
    area.select();
    const done = document.execCommand("copy");
    area.remove();
    if (!done) throw new Error("浏览器未允许复制，请手动选择文本。");
  }
  notice("已复制到剪贴板");
}

$("open").onsubmit = action(() => openProject($("path").value));
$("quick").onchange = action(() => { if ($("quick").value) return openProject($("quick").value); });
$("refresh").onclick = () => poll(true);
$("sync").onclick = action(() => build(true));
$("export").onclick = action(() => build(false));
$("copyCommand").onclick = action(() => copy(current.pytest_command));
$("copyErrors").onclick = action(() => copy(JSON.stringify(current.diagnostics, null, 2)));
start().catch(err => notice(err.message, true));
setInterval(poll, 1500);

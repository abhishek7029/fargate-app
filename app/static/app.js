/* global Terminal, FitAddon */

const $ = (id) => document.getElementById(id);

const state = {
  clusters: [],
  clusterName: null,
  tasks: [],
  selectedTask: null,
  ws: null,
  term: null,
  fit: null,
};

function setStatus(msg, kind) {
  const el = $("status");
  el.textContent = msg || "";
  el.classList.remove("error", "ok");
  if (kind) el.classList.add(kind);
}

async function fetchJSON(path, opts = {}) {
  const r = await fetch(path, {
    ...opts,
    credentials: "same-origin",
  });
  if (r.status === 401) {
    window.location.href = "/login";
    throw new Error("Not authenticated");
  }
  if (!r.ok) {
    const t = await r.text();
    throw new Error(t || r.statusText);
  }
  return r.json();
}

async function loadHealth() {
  try {
    const h = await fetchJSON("/api/health");
    const id = h.aws_identity;
    if (id && id.Arn) {
      $("identity").textContent = id.Arn;
    } else {
      $("identity").textContent = h.aws_identity_error || "Unknown AWS identity";
    }
  } catch (e) {
    $("identity").textContent = String(e.message || e);
  }
}

async function loadClusters() {
  state.clusters = await fetchJSON("/api/clusters");
  const sel = $("clusterSel");
  sel.innerHTML = "";
  for (const c of state.clusters) {
    const o = document.createElement("option");
    o.value = c.name;
    o.textContent = c.name;
    sel.appendChild(o);
  }
  if (state.clusters.length) {
    state.clusterName = state.clusters[0].name;
    sel.value = state.clusterName;
    await loadServices();
    await loadTasks();
  }
}

function clusterParam() {
  return encodeURIComponent(state.clusterName || "");
}

async function loadServices() {
  const svc = $("serviceSel");
  const first = svc.options[0];
  svc.innerHTML = "";
  svc.appendChild(first);
  if (!state.clusterName) return;
  const list = await fetchJSON(`/api/clusters/${clusterParam()}/services`);
  for (const s of list) {
    const o = document.createElement("option");
    o.value = s.name;
    o.textContent = s.name;
    svc.appendChild(o);
  }
}

async function loadTasks() {
  const ul = $("taskList");
  ul.innerHTML = "";
  state.selectedTask = null;
  $("containerSel").innerHTML = "";
  $("btnConnect").disabled = true;
  if (!state.clusterName) return;
  const svc = $("serviceSel").value;
  const q = svc ? `?service=${encodeURIComponent(svc)}` : "";
  setStatus("Loading tasks…");
  try {
    state.tasks = await fetchJSON(`/api/clusters/${clusterParam()}/tasks${q}`);
    for (const t of state.tasks) {
      const li = document.createElement("li");
      const short = t.taskId || (t.taskArn || "").split("/").pop();
      li.dataset.arn = t.taskArn;
      li.textContent = `${short}  ·  ${t.lastStatus || ""}  ·  ${t.group || ""}`;
      li.addEventListener("click", () => selectTask(li, t));
      ul.appendChild(li);
    }
    setStatus(`${state.tasks.length} running task(s).`, "ok");
  } catch (e) {
    setStatus(String(e.message || e), "error");
  }
}

function selectTask(li, task) {
  document.querySelectorAll("#taskList li").forEach((x) => x.classList.remove("active"));
  li.classList.add("active");
  state.selectedTask = task;
  const cs = $("containerSel");
  cs.innerHTML = "";
  for (const c of task.containers || []) {
    const o = document.createElement("option");
    o.value = c.name;
    o.textContent = `${c.name} (${c.lastStatus || "?"})`;
    cs.appendChild(o);
  }
  $("btnConnect").disabled = !(task.taskArn && cs.value);
  loadInspect();
}

async function loadInspect() {
  const pre = $("inspect");
  const t = state.selectedTask;
  if (!t || !state.clusterName) {
    pre.textContent = "Select a task.";
    return;
  }
  pre.textContent = "Loading…";
  try {
    const id = encodeURIComponent(t.taskId || t.taskArn.split("/").pop());
    const data = await fetchJSON(
      `/api/clusters/${clusterParam()}/tasks/${id}/inspect`
    );
    pre.textContent = JSON.stringify(data, null, 2);
  } catch (e) {
    pre.textContent = String(e.message || e);
  }
}

async function loadLogs() {
  const pre = $("logs");
  const t = state.selectedTask;
  const c = $("containerSel").value;
  if (!t || !state.clusterName || !c) {
    pre.textContent = "Select a task and container.";
    return;
  }
  pre.textContent = "Loading logs…";
  try {
    const id = encodeURIComponent(t.taskId || t.taskArn.split("/").pop());
    const data = await fetchJSON(
      `/api/clusters/${clusterParam()}/tasks/${id}/logs?container=${encodeURIComponent(c)}`
    );
    if (data.error) {
      pre.textContent = `Error: ${data.error}\n\n${JSON.stringify(data, null, 2)}`;
      return;
    }
    const lines = (data.events || [])
      .map((e) => `[${e.timestamp}] ${e.message}`)
      .join("\n");
    pre.textContent =
      `logGroup: ${data.logGroup}\nlogStream: ${data.logStream}\n\n` + lines;
  } catch (e) {
    pre.textContent = String(e.message || e);
  }
}

function initTerminal() {
  if (state.term) return;
  state.term = new Terminal({
    cursorBlink: true,
    fontFamily: "JetBrains Mono, Fira Code, monospace",
    theme: { background: "#0b0f14" },
  });
  const FitCtor =
    (typeof FitAddon !== "undefined" && FitAddon.FitAddon) ||
    (typeof window !== "undefined" &&
      window.FitAddon &&
      window.FitAddon.FitAddon);
  state.fit = FitCtor ? new FitCtor() : null;
  if (state.fit) {
    state.term.loadAddon(state.fit);
  }
  state.term.open($("terminal"));
  window.addEventListener("resize", () => {
    if (state.fit) {
      state.fit.fit();
    } else if (state.term) {
      const el = $("terminal");
      const approx = Math.max(40, Math.floor(el.clientWidth / 8.4));
      const rows = Math.max(12, Math.floor(el.clientHeight / 17));
      state.term.resize(approx, rows);
    }
    sendResize();
  });
}

function sendResize() {
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN || !state.term) return;
  const dims = { type: "resize", rows: state.term.rows, cols: state.term.cols };
  state.ws.send(JSON.stringify(dims));
}

function disconnect() {
  if (state.ws) {
    try {
      state.ws.close();
    } catch (_) {}
    state.ws = null;
  }
  $("btnDisconnect").disabled = true;
  $("btnConnect").disabled = !state.selectedTask;
}

async function connect() {
  disconnect();
  const t = state.selectedTask;
  const c = $("containerSel").value;
  const shell = $("shellCmd").value.trim() || "/bin/sh";
  if (!t || !c || !state.clusterName) return;

  // Preflight: confirm aws CLI + session-manager-plugin are in PATH on the server
  setStatus("Checking ECS Exec prerequisites…");
  try {
    const pre = await fetchJSON("/api/shell-preflight");
    if (!pre.ready) {
      setStatus(`Shell prerequisites missing on server: ${pre.hint}`, "error");
      return;
    }
  } catch (e) {
    setStatus(`Preflight check failed: ${e.message}`, "error");
    return;
  }

  initTerminal();
  state.term.clear();
  if (state.fit) {
    state.fit.fit();
  } else {
    const el = $("terminal");
    const approx = Math.max(40, Math.floor(el.clientWidth / 8.4));
    const rows = Math.max(12, Math.floor(el.clientHeight / 17));
    state.term.resize(approx, rows);
  }

  const taskId = encodeURIComponent(t.taskId || t.taskArn.split("/").pop());
  const q = new URLSearchParams({
    cluster: state.clusterName,
    task: taskId,
    container: c,
    shell,
    rows: String(state.term.rows),
    cols: String(state.term.cols),
  });
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}/ws/shell?${q.toString()}`;
  const ws = new WebSocket(url);
  state.ws = ws;
  $("btnDisconnect").disabled = false;
  $("btnConnect").disabled = true;
  setStatus("Connecting…");

  ws.binaryType = "arraybuffer";

  ws.addEventListener("open", () => {
    setStatus("WebSocket open — waiting for ECS Exec session…");
  });

  ws.addEventListener("message", (ev) => {
    if (typeof ev.data === "string") {
      try {
        const o = JSON.parse(ev.data);
        if (o.type === "ready") {
          setStatus("Session ready. Use the shell below.", "ok");
          sendResize();
        }
        if (o.type === "exit") {
          setStatus("Session ended.", "ok");
        }
        if (o.type === "error") {
          setStatus(o.message || "Error", "error");
        }
      } catch (_) {
        state.term.write(ev.data);
      }
    } else {
      const buf = new Uint8Array(ev.data);
      state.term.write(buf);
    }
  });

  state.term.onData((d) => {
    if (ws.readyState === WebSocket.OPEN) ws.send(new TextEncoder().encode(d));
  });

  ws.addEventListener("close", () => {
    setStatus("WebSocket closed.");
    $("btnDisconnect").disabled = true;
    $("btnConnect").disabled = !state.selectedTask;
    state.ws = null;
  });

  ws.addEventListener("error", () => {
    setStatus("WebSocket error.", "error");
  });
}

function setupTabs() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const name = btn.dataset.tab;
      document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
      $(`panel-${name}`).classList.add("active");
      if (name === "shell") {
        requestAnimationFrame(() => {
          if (state.fit) state.fit.fit();
          else if (state.term) {
            const el = $("terminal");
            const approx = Math.max(40, Math.floor(el.clientWidth / 8.4));
            const rows = Math.max(12, Math.floor(el.clientHeight / 17));
            state.term.resize(approx, rows);
            sendResize();
          }
        });
      }
      if (name === "logs") loadLogs();
    });
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  setupTabs();
  await loadHealth();
  try {
    await loadClusters();
  } catch (e) {
    setStatus(String(e.message || e), "error");
  }

  $("clusterSel").addEventListener("change", async (e) => {
    state.clusterName = e.target.value;
    await loadServices();
    await loadTasks();
  });

  $("serviceSel").addEventListener("change", () => loadTasks());
  $("btnRefreshTasks").addEventListener("click", () => loadTasks());
  $("containerSel").addEventListener("change", () => {
    $("btnConnect").disabled = !(state.selectedTask && $("containerSel").value);
  });

  $("btnConnect").addEventListener("click", connect);
  $("btnDisconnect").addEventListener("click", disconnect);
  $("btnRefreshLogs").addEventListener("click", () => loadLogs());
});

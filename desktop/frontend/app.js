"use strict";

const byId = (id) => document.getElementById(id);
const list = byId("jobs");
const drop = byId("drop");
const device = byId("device");
const pick = byId("pick");
const clear = byId("clear");
const start = byId("start");
const cancel = byId("cancel");
const notice = byId("notice");
let revision = -1;
let actionPending = false;
let actionError = "";
let snapshot = { jobs: [], running: false, active: -1 };

function controls() {
  const jobs = snapshot.jobs ?? [];
  const locked = actionPending || revision < 0 || snapshot.running;
  // Files can be added while the queue runs: they are picked up in turn.
  pick.disabled = actionPending || revision < 0;
  clear.disabled = locked || jobs.length === 0;
  start.disabled = locked || !jobs.some((job) => job.status !== "saved");
  start.hidden = snapshot.running;
  cancel.hidden = !snapshot.running;
  cancel.disabled = actionPending || snapshot.cancelling;
  cancel.textContent = snapshot.cancelling ? "Cancelling…" : "Cancel";
  device.disabled = locked || snapshot.cuda === false;
  const message = actionError || snapshot.notice || "";
  notice.hidden = !message;
  notice.textContent = message;
}

function render(state) {
  if (state.revision <= revision) return;
  if (revision < 0) {
    if (!state.cuda) device.querySelector('[value="cuda"]').remove();
    device.value = state.device;
  }
  revision = state.revision;
  snapshot = state;
  // The worker may switch to the CPU when the GPU cannot be used.
  if (state.running) device.value = state.device;
  const jobs = state.jobs ?? [];
  byId("count").textContent = jobs.length ? jobs.length : "";
  byId("empty").hidden = jobs.length > 0;
  list.replaceChildren(...jobs.map((job) => {
    const row = document.createElement("li");
    const content = document.createElement("div");
    const filename = document.createElement("strong");
    filename.textContent = job.name;
    filename.title = job.input;
    content.append(filename);
    if (job.output || job.error) {
      const detail = document.createElement("span");
      detail.className = "detail";
      detail.textContent = job.error || job.output.split(/[\\/]/).pop();
      detail.title = job.output || job.error;
      content.append(detail);
    }
    const status = document.createElement("span");
    status.className = "job-status " + job.status;
    status.textContent = { queued: "Queued", working: "Working", saved: "Saved", failed: "Failed" }[job.status];
    if (job.status === "working" && !job.busy && job.percent > 0) status.textContent += ` ${job.percent}%`;
    row.append(content, status);
    return row;
  }));
  const active = jobs[state.active];
  const working = active?.status === "working";
  const percent = active?.percent ?? 0;
  const stage = (working && active.stage) || (active?.status === "saved" ? "Subtitle saved" :
    active?.status === "failed" ? "Transcription failed" : "Ready");
  byId("stage").textContent = stage.charAt(0).toUpperCase() + stage.slice(1);
  const progress = byId("progress");
  if (working && active.busy) {
    progress.removeAttribute("value");
    byId("percent").textContent = "";
  } else {
    progress.value = percent;
    byId("percent").textContent = percent + "%";
  }
  timingJob = working ? active : null;
  if (working) {
    const waiting = jobs.filter((job) => job.status === "queued").length;
    timingPrefix = waiting ? `${waiting} more in queue` : "";
  }
  renderTiming();
  controls();
}

async function invoke(method, ...args) {
  if (actionPending) return;
  actionPending = true;
  actionError = "";
  controls();
  try {
    await window.mygo.call("Desktop." + method, ...args);
    render(await window.mygo.call("Desktop.Snapshot"));
  } catch (error) {
    actionError = error.message || String(error);
  } finally {
    actionPending = false;
    controls();
  }
}

let timingJob = null;
let timingPrefix = "";

function formatDuration(seconds) {
  seconds = Math.max(0, Math.round(seconds));
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min ${String(seconds % 60).padStart(2, "0")} s`;
  return `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, "0")} min`;
}

function renderTiming() {
  const parts = [];
  if (timingJob) {
    if (timingPrefix) parts.push(timingPrefix);
    if (timingJob.startedAt) parts.push(`${formatDuration((Date.now() - timingJob.startedAt) / 1000)} elapsed`);
    if (timingJob.eta >= 0 && !timingJob.busy) {
      parts.push(timingJob.eta < 60 ? "less than a minute left" : `about ${formatDuration(timingJob.eta)} left`);
    }
  }
  byId("timing").textContent = parts.join(" · ");
}
setInterval(renderTiming, 1000);

pick.addEventListener("click", () => invoke("PickFiles"));
cancel.addEventListener("click", () => invoke("Cancel"));
clear.addEventListener("click", () => invoke("Clear"));
start.addEventListener("click", () => invoke("Start", device.value));

// MyGO supplies actual paths through Window.OnFileDrop.
document.addEventListener("dragover", (event) => {
  if (!event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  drop.classList.add("over");
});
document.addEventListener("dragleave", (event) => {
  if (!event.relatedTarget) drop.classList.remove("over");
});
document.addEventListener("drop", (event) => {
  event.preventDefault();
  drop.classList.remove("over");
  actionError = "";
});

async function refresh() {
  try {
    render(await window.mygo.call("Desktop.Snapshot"));
  } catch (error) {
    if (revision < 0) {
      actionError = error.message || "Could not connect to Local SRT.";
      controls();
    }
  }
  setTimeout(refresh, snapshot.running ? 200 : 650);
}
refresh();

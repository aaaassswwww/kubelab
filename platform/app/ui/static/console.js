for (const form of document.querySelectorAll("form[data-pending]")) {
  const button = form.querySelector('button[type="submit"]');
  const label = button.textContent;
  let pending = false;

  form.addEventListener("submit", (event) => {
    if (pending) {
      event.preventDefault();
      return;
    }
    pending = true;
    button.disabled = true;
    button.textContent = form.dataset.pending;
  });
  window.addEventListener("pageshow", () => {
    pending = false;
    button.disabled = false;
    button.textContent = label;
  });
}

for (const form of document.querySelectorAll("form[data-selection]")) {
  const selectAll = form.querySelector("[data-select-all]");
  const selectedButton = form.querySelector("[data-delete-selected]");
  const choices = Array.from(form.querySelectorAll('input[name="names"]'));

  function updateSelection() {
    const count = choices.filter((choice) => choice.checked).length;
    selectAll.checked = count === choices.length;
    selectAll.indeterminate = count > 0 && count < choices.length;
    selectedButton.disabled = count === 0;
    selectedButton.textContent = count ? `删除所选 ${count} 个应用` : "删除所选";
  }

  form.querySelector("[data-select-control]").hidden = false;
  selectAll.addEventListener("change", () => {
    for (const choice of choices) {
      choice.checked = selectAll.checked;
    }
    updateSelection();
  });
  for (const choice of choices) {
    choice.addEventListener("change", updateSelection);
  }
  window.addEventListener("pageshow", updateSelection);
  updateSelection();
}

const refreshControl = document.querySelector("[data-status-refresh]");
if (refreshControl) {
  const toggle = refreshControl.querySelector("input");
  const note = refreshControl.querySelector("[data-refresh-note]");
  const link = document.querySelector("[data-refresh-now]");
  const regions = [...document.querySelectorAll("[data-refresh-region]")];
  const connectionLabels = {
    connecting: "正在连接…",
    connected: "已连接",
    retrying: "正在重连…",
  };
  let stream = null;
  let fallback = null;
  let connection = "connecting";
  let updatedAt = "";
  let refreshFailed = false;
  let updating = false;
  let needsRefresh = false;

  function renderNote() {
    const label = toggle.checked ? connectionLabels[connection] : "已暂停";
    const update = refreshFailed ? "读取状态失败" : updatedAt;
    note.textContent = update ? `${label} · ${update}` : label;
  }

  async function refreshStatus() {
    needsRefresh = true;
    if (updating) return;
    updating = true;
    try {
      while (needsRefresh) {
        needsRefresh = false;
        try {
          const response = await fetch(link.href, { cache: "no-store", signal: AbortSignal.timeout(15000) });
          const next = new DOMParser().parseFromString(await response.text(), "text/html");
          if (regions.some((region) => !next.getElementById(region.id))) {
            throw new Error("Missing status regions");
          }
          for (const region of regions) {
            const latest = next.getElementById(region.id);
            if (region.innerHTML === latest.innerHTML) continue;
            const focusedLink = region.contains(document.activeElement) ? document.activeElement.href : null;
            region.replaceChildren(...latest.childNodes);
            if (focusedLink) {
              [...region.querySelectorAll("a[href]")].find((item) => item.href === focusedLink)?.focus({ preventScroll: true });
            }
          }
          refreshFailed = !response.ok;
          if (response.ok) updatedAt = `更新于 ${new Date().toLocaleTimeString()}`;
        } catch {
          refreshFailed = true;
        }
        renderNote();
        if (!refreshFailed) document.dispatchEvent(new Event("kubelab-status-updated"));
      }
    } finally {
      updating = false;
    }
  }

  function refreshLoad() {
    document.dispatchEvent(new Event("kubelab-load-update"));
  }

  function connectLive() {
    if (stream || !toggle.checked) return;
    connection = "connecting";
    renderNote();
    const source = new EventSource(refreshControl.dataset.statusRefresh);
    stream = source;
    source.addEventListener("connection", (event) => {
      if (stream !== source) return;
      connection = event.data;
      renderNote();
    });
    source.addEventListener("status", () => {
      if (stream === source) void refreshStatus();
    });
    source.addEventListener("load", () => {
      if (stream === source) refreshLoad();
    });
    source.addEventListener("error", () => {
      if (stream !== source) return;
      connection = "retrying";
      renderNote();
    });
    fallback = window.setInterval(() => {
      if (!document.hidden) {
        void refreshStatus();
        refreshLoad();
      }
    }, 15000);
  }

  function disconnectLive() {
    stream?.close();
    stream = null;
    window.clearInterval(fallback);
    fallback = null;
  }

  refreshControl.hidden = false;
  link.addEventListener("click", (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    void refreshStatus();
    refreshLoad();
  });
  toggle.addEventListener("change", () => {
    if (toggle.checked) connectLive();
    else {
      disconnectLive();
      renderNote();
    }
  });
  window.addEventListener("pagehide", disconnectLive);
  window.addEventListener("pageshow", connectLive);
  connectLive();
}

const loadPanel = document.querySelector("[data-product-load]");
if (loadPanel) {
  const start = loadPanel.querySelector("[data-load-start]");
  const stop = loadPanel.querySelector("[data-load-stop]");
  const status = loadPanel.querySelector("[data-load-status]");
  const error = loadPanel.querySelector("[data-load-error]");
  const labels = {
    idle: "等待开始。",
    starting: "正在启动压力测试…",
    running: "压力测试进行中。",
    stopping: "正在停止压力测试…",
    completed: "压力测试已完成。可继续观察自动缩容。",
    failed: "压力测试失败。",
  };
  let job = null;
  let actionPending = false;
  let loading = false;
  let needsLoad = false;
  let revision = 0;
  const reportPanel = loadPanel.querySelector("[data-load-report]");
  const reportNotice = loadPanel.querySelector("[data-report-unavailable]");
  const reportDetails = reportPanel.querySelector("[data-report-details]");
  const reportRows = reportPanel.querySelector("[data-report-pods]");
  const number = new Intl.NumberFormat("zh-CN");
  let lastReport = null;
  let renderedReport = null;

  function renderReport() {
    // 任务 TTL 到期后保留已收到的快照。出现新 UID 时切换到新一轮。
    if (job?.uid && job.uid !== lastReport?.uid) lastReport = null;
    if (job?.report && !lastReport) lastReport = { uid: job.uid, report: job.report };
    const report = lastReport?.report;
    reportPanel.hidden = !report;
    reportNotice.hidden = Boolean(report) || !["completed", "failed"].includes(job?.phase);
    if (!report || report === renderedReport) return;
    renderedReport = report;

    for (const value of reportPanel.querySelectorAll("[data-report-field]")) {
      value.textContent = number.format(report[value.dataset.reportField]);
    }
    const pods = Object.entries(report.pods)
      .sort(([nameA, countA], [nameB, countB]) => countB - countA || nameA.localeCompare(nameB));
    reportPanel.querySelector("[data-report-unattributed]").hidden = pods.length > 0;
    reportDetails.hidden = pods.length === 0;
    reportRows.replaceChildren(...pods.map(([name, count]) => {
      const row = document.createElement("tr");
      const pod = document.createElement("th");
      pod.scope = "row";
      pod.textContent = name;
      const successes = document.createElement("td");
      successes.textContent = number.format(count);
      row.append(pod, successes);
      return row;
    }));
  }

  function renderLoad(action = null) {
    const active = ["starting", "running"].includes(job?.phase);
    start.disabled = actionPending || !job || active || job.phase === "stopping";
    stop.disabled = actionPending || !active;
    const message = job
      ? [labels[job.phase], job.detail].filter(Boolean).join(" ")
      : "暂时无法读取压力测试状态。";
    if (!actionPending && status.textContent !== message) status.textContent = message;
    renderReport();
    loadPanel.dispatchEvent(new CustomEvent("kubelab-load-state", { detail: { job, action } }));
  }

  async function requestLoad(options) {
    const response = await fetch(loadPanel.dataset.productLoad, {
      cache: "no-store",
      signal: AbortSignal.timeout(15000),
      ...options,
    });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "压力测试请求失败。");
    return result;
  }

  async function refreshLoad() {
    needsLoad = true;
    if (loading || actionPending) return;
    loading = true;
    try {
      while (needsLoad && !actionPending) {
        needsLoad = false;
        const current = revision;
        try {
          const next = await requestLoad();
          if (current === revision) job = next;
        } catch {
          if (current === revision) job = null;
        }
        renderLoad();
      }
    } finally {
      loading = false;
    }
  }

  async function runLoad(action) {
    if (actionPending) return;
    actionPending = true;
    revision += 1;
    error.hidden = true;
    status.textContent = action === "start" ? "正在提交压力测试…" : "正在停止压力测试…";
    renderLoad();
    let accepted = null;
    try {
      job = await requestLoad({
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, uid: job?.uid ?? "" }),
      });
      accepted = action;
    } catch (failure) {
      error.textContent = failure.message;
      error.hidden = false;
    } finally {
      actionPending = false;
      renderLoad(accepted);
      void refreshLoad();
    }
  }

  start.addEventListener("click", () => void runLoad("start"));
  stop.addEventListener("click", () => void runLoad("stop"));
  document.addEventListener("kubelab-load-update", () => void refreshLoad());
  void refreshLoad();
}

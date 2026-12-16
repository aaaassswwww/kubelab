(() => {
  const panel = document.querySelector("[data-store-acceptance]");
  if (!panel) return;

  const table = panel.querySelector("[data-acceptance-services]");
  const loadPanel = panel.querySelector("[data-product-load]");
  const status = panel.querySelector("[data-acceptance-status]");
  const hpaNote = panel.querySelector("[data-acceptance-hpa-note]");
  const download = panel.querySelector("[data-acceptance-download]");
  const fields = Object.fromEntries(
    [...panel.querySelectorAll("[data-acceptance-field]")].map((item) => [item.dataset.acceptanceField, item]),
  );
  const livePhases = new Set(["starting", "running", "stopping"]);
  const phaseNames = {
    starting: "启动中", running: "压测中", stopping: "停止中", completed: "已完成",
    failed: "失败", cancelled: "已取消", unavailable: "任务记录不可用",
  };
  const value = (item) => item ?? "—";
  const percentage = (item) => item == null ? "—" : `${item}%`;
  let latest = null;
  let run = null;
  let busy = false;
  let refreshError = "";

  function serviceCells(service) {
    const address = service.dns ? `${service.dns}${service.port ? `:${service.port}` : ""}` : "—";
    const endpointMessage = service.service_error || (service.ready_endpoints === 0 ? "无就绪端点" : "可用");
    return [
      service.title, address, value(service.deployment_ready), value(service.ready_endpoints),
      [service.deployment_error, endpointMessage].filter(Boolean).join(" · "),
    ];
  }

  function render() {
    status.textContent = refreshError || (latest ? `${latest.context} / ${latest.namespace} · ${latest.observed_at}` : "正在读取商城状态…");
    const hpa = latest?.hpa;
    hpaNote.textContent = latest?.hpa_error || hpa?.state || "等待指标。";
    fields.target.textContent = percentage(hpa?.target_cpu);
    fields.cpu.textContent = percentage(hpa?.cpu);
    fields.first.textContent = value(run?.firstReady);
    fields.peak.textContent = value(run?.peakReady);
    fields.replicas.textContent = `${value(hpa?.ready)} / ${value(hpa?.desired)}`;
    download.disabled = !latest;
  }

  function observe(snapshot) {
    const hpa = snapshot.hpa;
    if (!run?.collecting || !hpa?.enabled || run.phase === "stopping") return;
    // Job 的 Deployment owner 和此时 HPA 所属 Deployment 必须相同。
    if (!run.deploymentUid || run.deploymentUid !== hpa.deployment_uid) return;
    run.firstObserved ??= snapshot.observed_at;
    run.lastObserved = snapshot.observed_at;
    run.firstReady ??= hpa.ready;
    if (hpa.ready != null) run.peakReady = Math.max(run.peakReady ?? hpa.ready, hpa.ready);
    if (hpa.cpu != null) run.peakCpu = Math.max(run.peakCpu ?? hpa.cpu, hpa.cpu);
    run.lastHpa = hpa;
  }

  function readJob({ detail: { job, action } }) {
    if (!job) return;
    if (job.uid && run?.uid !== job.uid) {
      // 一轮 Job 的新 UID 始终清空前一轮计数和 HPA 观测。
      run = {
        uid: job.uid, deploymentUid: job.deployment_uid,
        collecting: livePhases.has(job.phase) && job.phase !== "stopping",
      };
    }
    if (job.uid && run) {
      run.phase = job.phase;
      run.detail = job.detail;
      if (job.phase === "failed") run.collecting = false;
      if (job.report) run.report = job.report;
    } else if (run && livePhases.has(run.phase)) {
      // 已收到的终态报告在 TTL 清理后仍保留。运行中的任务突然消失则标为未知。
      run.phase = action === "stop" || run.phase === "stopping" ? "cancelled" : "unavailable";
      run.collecting = false;
    }
    render();
    if (action) void refresh();
  }

  async function refresh() {
    if (busy) return;
    busy = true;
    const observedRun = run?.uid;
    try {
      const response = await fetch(panel.dataset.storeAcceptance, {
        cache: "no-store", signal: AbortSignal.timeout(15000),
      });
      const snapshot = await response.json();
      if (!response.ok) throw new Error(snapshot.detail || "读取验收状态失败");
      latest = snapshot;
      refreshError = "";
      table.replaceChildren(...snapshot.services.map((service) => {
        const row = document.createElement("tr");
        for (const [index, content] of serviceCells(service).entries()) {
          const cell = document.createElement(index ? "td" : "th");
          if (!index) cell.scope = "row";
          cell.textContent = content;
          row.append(cell);
        }
        return row;
      }));
      // 请求途中如果切换了 Job，本次返回的数据等下个周期再归入新任务。
      if (observedRun === run?.uid) observe(snapshot);
    } catch (error) {
      const label = latest ? "读取失败，保留上次快照" : "读取验收状态失败";
      refreshError = `${label} · ${error.message}`;
    } finally {
      busy = false;
      render();
    }
  }

  // 将集群返回的诊断转为一行纯文本，避免破坏 Markdown 表格结构。
  const md = (item) => String(value(item)).replace(/[&<>]/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;",
  })[c]).replace(/[\\|`*_\[\]]/g, "\\$&").replace(/\s+/g, " ").trim();
  const markdownRow = (cells) => `| ${cells.map(md).join(" | ")} |`;

  function markdown() {
    const lines = [
      "# KubeLab 商城验收报告", "",
      `集群 ${md(latest.context)} / 命名空间 ${md(latest.namespace)}`,
      `快照时间 ${md(latest.observed_at)}`,
    ];
    if (refreshError) lines.push(md(refreshError));
    lines.push("", "## 服务发现", "", "| 商城服务 | 集群内地址 | 就绪副本 | 就绪端点 | 诊断 |",
      "| --- | --- | ---: | ---: | --- |",
      ...latest.services.map((service) => markdownRow(serviceCells(service))),
      "", "## 商品伸缩观测", "");
    const hpa = run ? run.lastHpa : latest.hpa;
    const hpaState = hpa?.state ?? (run ? "本轮暂无 HPA 观测" : latest.hpa_error ?? "暂无 HPA 观测");
    lines.push(
      `- HPA 状态 ${md(hpaState)}`,
      `- CPU 目标 ${percentage(hpa?.target_cpu)}`,
      `- 最近 CPU 利用率 ${percentage(hpa?.cpu)}，每 Pod 平均用量 ${md(hpa?.millicores)} mCPU`,
      `- 首个就绪副本读数 ${md(run?.firstReady)}，观测峰值就绪副本 ${md(run?.peakReady)}`,
      `- 最近就绪 / 期望副本 ${md(hpa?.ready)} / ${md(hpa?.desired)}`,
      `- 本轮观测最高 CPU 利用率 ${percentage(run?.peakCpu)}`,
      `- 本轮观测时段 ${md(run?.firstObserved)} 至 ${md(run?.lastObserved)}`,
      "", "## 本轮商品压测", "",
    );
    if (!run) {
      lines.push("当前页面尚未观察到压测任务。");
    } else {
      lines.push(`- Job UID ${md(run.uid)}`, `- 任务状态 ${md(phaseNames[run.phase])}`);
      if (run.detail) lines.push(`- 诊断 ${md(run.detail)}`);
      const report = run.report;
      if (!report) {
        lines.push("- 成功数、失败数和 Pod 明细暂不可用。");
      } else {
        lines.push(
          `- 成功请求 ${report.succeeded}，失败请求 ${report.failed}，未识别 Pod 的成功请求 ${report.unattributed}`,
        );
        const pods = Object.entries(report.pods).sort(([a], [b]) => a.localeCompare(b));
        if (pods.length) lines.push("", "| 应答 Pod | 成功请求 |", "| --- | ---: |", ...pods.map(markdownRow));
      }
    }
    return lines.join("\n") + "\n";
  }

  loadPanel.addEventListener("kubelab-load-state", readJob);
  panel.querySelector("[data-acceptance-refresh]").addEventListener("click", () => {
    void refresh();
    document.dispatchEvent(new Event("kubelab-load-update"));
  });
  download.addEventListener("click", () => {
    if (!latest) return;
    const url = URL.createObjectURL(new Blob([markdown()], { type: "text/markdown;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `kubelab-store-acceptance-${latest.observed_at.slice(0, 10)}.md`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  });
  setInterval(() => {
    if (document.hidden) return;
    void refresh();
    document.dispatchEvent(new Event("kubelab-load-update"));
  }, 5000);
  void refresh();
})();

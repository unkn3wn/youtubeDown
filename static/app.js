(() => {
  const state = {
    downloadQueue: [],
    queueRunning: false,
    queuePaused: false,
    queueCurrentItemId: null,
    queueIdCounter: 1,
    queueFilters: { query: "", sort: "newest" },
    activeDownloadJobId: null,
    channelVideos: [],
  };

  const $ = (id) => document.getElementById(id);
  const nowStamp = () => new Date().toLocaleString();
  const bytesToHuman = (n) => {
    if (n < 1024) return `${n} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let value = n;
    let idx = -1;
    while (value >= 1024 && idx < units.length - 1) {
      value /= 1024;
      idx += 1;
    }
    return `${value.toFixed(value >= 10 ? 1 : 2)} ${units[idx]}`;
  };

  function showToast(message, type = "info") {
    const root = $("toast-root");
    const toast = document.createElement("div");
    toast.className = `toast ${type}`;
    toast.textContent = message;
    root.appendChild(toast);
    setTimeout(() => toast.remove(), 3600);
  }

  function withTimeout(ms) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), ms);
    return { controller, timer };
  }

  async function postJSON(url, body, timeoutMs = 45000) {
    const { controller, timer } = withTimeout(timeoutMs);
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || "Request failed");
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  async function getJSON(url, timeoutMs = 30000) {
    const { controller, timer } = withTimeout(timeoutMs);
    try {
      const res = await fetch(url, { signal: controller.signal });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || "Request failed");
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  function normalizeYouTubeUrl(input) {
    let parsed;
    try {
      parsed = new URL(String(input || "").trim());
    } catch {
      return "";
    }
    const host = parsed.hostname.toLowerCase();
    let videoId = "";
    let listId = "";
    if (host === "youtu.be" || host === "www.youtu.be") {
      videoId = parsed.pathname.replace(/^\//, "").split("/")[0] || "";
    } else if (host.endsWith("youtube.com")) {
      videoId = parsed.searchParams.get("v") || "";
      listId = parsed.searchParams.get("list") || "";
      if (!videoId) {
        const parts = parsed.pathname.split("/").filter(Boolean);
        const idx = parts.findIndex((p) => ["shorts", "embed", "live"].includes(p));
        if (idx !== -1 && parts[idx + 1]) videoId = parts[idx + 1];
      }
      if (!videoId && parsed.pathname) return parsed.toString();
    } else {
      return "";
    }
    const normalized = new URL("https://www.youtube.com/watch");
    if (videoId) normalized.searchParams.set("v", videoId);
    if (listId) normalized.searchParams.set("list", listId);
    return normalized.toString();
  }

  function parseVideoKey(url) {
    try {
      const parsed = new URL(url);
      return parsed.searchParams.get("v") || parsed.pathname;
    } catch {
      return String(url || "");
    }
  }

  function selectedQuality() {
    return $("quality").value || "best";
  }

  function setProgress(percent, text) {
    $("progress-wrap").classList.remove("hidden");
    $("progress-bar").style.width = `${Math.max(0, Math.min(100, Number(percent) || 0))}%`;
    $("progress-text").textContent = text || "";
  }

  function hideProgress() {
    $("progress-wrap").classList.add("hidden");
    $("progress-bar").style.width = "0%";
    $("cancel-btn").classList.add("hidden");
  }

  function renderSaveActions(downloadUrl, filename) {
    const root = $("save-actions");
    root.innerHTML = "";
    if (!downloadUrl) return;
    const open = document.createElement("a");
    open.href = downloadUrl;
    open.download = filename || "";
    open.innerHTML = `<button type="button">Save ${filename || "File"}</button>`;
    root.appendChild(open);
  }

  async function fetchJobStatus(jobId) {
    return getJSON(`/api/download-status?job_id=${encodeURIComponent(jobId)}`, 15000);
  }

  async function waitForDownload(jobId, onProgress = null) {
    const started = Date.now();
    while (Date.now() - started < 20 * 60 * 1000) {
      const status = await fetchJobStatus(jobId);
      const percent = Number(status.progress_percent || 0);
      if (status.status === "queued") setProgress(percent, "Queued...");
      if (status.status === "running") setProgress(percent, `Downloading ${percent.toFixed(1)}%${status.eta ? ` | ETA ${status.eta}` : ""}${status.speed ? ` | ${status.speed}` : ""}`);
      if (status.status === "canceling") setProgress(percent, `Canceling at ${percent.toFixed(1)}%...`);
      if (status.status === "completed") {
        setProgress(100, "Download complete");
        return status;
      }
      if (status.status === "canceled") throw new Error(status.error || "Download canceled.");
      if (status.status === "error") throw new Error(status.error || "Download failed.");
      if (typeof onProgress === "function") onProgress(status);
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
    throw new Error("Download status timed out.");
  }

  async function startDownloadFlow(url, format, options = {}) {
    const normalizedFormat = format === "mp3" ? "mp3" : "mp4";
    const quality = normalizedFormat === "mp3" ? "best" : selectedQuality();
    setProgress(0, "Starting download...");
    $("cancel-btn").classList.add("hidden");
    try {
      const started = await postJSON("/api/download-start", { url, format: normalizedFormat, quality }, 25000);
      state.activeDownloadJobId = started.job_id;
      $("cancel-btn").classList.remove("hidden");
      const result = await waitForDownload(started.job_id, options.onProgress || null);
      showToast(`Download complete: ${result.filename}`, "success");
      renderSaveActions(result.download_url, result.filename);
      state.activeDownloadJobId = null;
      $("cancel-btn").classList.add("hidden");
      loadDownloadsList().catch(() => {});
      return result;
    } catch (err) {
      state.activeDownloadJobId = null;
      $("cancel-btn").classList.add("hidden");
      showToast(err.message || "Download failed.", "error");
      throw err;
    }
  }

  function persistQueueState() {
    localStorage.setItem("youtube_tool_queue_v1", JSON.stringify(state.downloadQueue));
    postJSON("/api/queue-state", { queue: state.downloadQueue }, 15000).catch(() => {});
  }

  async function loadQueueState() {
    try {
      const remote = await getJSON("/api/queue-state", 10000);
      if (Array.isArray(remote.queue) && remote.queue.length) {
        state.downloadQueue = remote.queue;
      }
    } catch {
      const raw = localStorage.getItem("youtube_tool_queue_v1");
      state.downloadQueue = raw ? JSON.parse(raw) : [];
    }
    state.queueIdCounter = state.downloadQueue.length + 1;
    renderQueue();
  }

  function enqueueDownload(url, format, quality = selectedQuality(), source = "manual", title = "") {
    const normalizedUrl = normalizeYouTubeUrl(url) || String(url || "").trim();
    if (!normalizedUrl) return showToast("Enter a valid YouTube URL first.", "warning");
    const duplicate = state.downloadQueue.find((item) => item.videoKey === parseVideoKey(normalizedUrl) && item.format === format);
    if (duplicate) return showToast("That video and format are already queued.", "warning");
    state.downloadQueue.unshift({
      id: `q-${Date.now()}-${state.queueIdCounter++}`,
      url: normalizedUrl,
      title,
      format,
      quality: format === "mp3" ? "best" : quality,
      source,
      videoKey: parseVideoKey(normalizedUrl),
      status: "queued",
      retryCount: 0,
      addedAt: nowStamp(),
      progressPercent: 0,
    });
    persistQueueState();
    renderQueue();
    showToast("Added to queue.", "success");
  }

  function queueCounts() {
    const total = state.downloadQueue.length;
    const done = state.downloadQueue.filter((item) => item.status === "completed").length;
    return {
      total,
      done,
      progressPercent: total ? Math.round((done / total) * 100) : 0,
      queued: state.downloadQueue.filter((item) => item.status === "queued").length,
      running: state.downloadQueue.filter((item) => item.status === "running").length,
      completed: state.downloadQueue.filter((item) => item.status === "completed").length,
      failed: state.downloadQueue.filter((item) => item.status === "failed").length,
      canceled: state.downloadQueue.filter((item) => item.status === "canceled").length,
    };
  }

  function renderQueue() {
    const list = $("queue-list");
    const summary = $("queue-summary");
    const counts = queueCounts();
    $("queue-progress-bar").style.width = `${counts.progressPercent}%`;
    $("queue-progress-text").textContent = `Queue progress: ${counts.progressPercent}% / 100 (${counts.done}/${counts.total} completed)`;
    summary.textContent = `Queued: ${counts.queued} | Running: ${counts.running} | Completed: ${counts.completed} | Failed: ${counts.failed} | Canceled: ${counts.canceled}`;
    if (!state.downloadQueue.length) {
      list.innerHTML = '<div class="item">No queued downloads yet.</div>';
      return;
    }
    const query = state.queueFilters.query.trim().toLowerCase();
    let items = state.downloadQueue.filter((item) => !query || `${item.url} ${item.title || ""} ${item.source}`.toLowerCase().includes(query));
    if (state.queueFilters.sort === "oldest") items = [...items].reverse();
    if (state.queueFilters.sort === "status") {
      const rank = { running: 0, queued: 1, failed: 2, canceled: 3, completed: 4 };
      items = [...items].sort((a, b) => (rank[a.status] ?? 9) - (rank[b.status] ?? 9));
    }
    list.innerHTML = "";
    for (const item of items) {
      const el = document.createElement("div");
      el.className = "item";
      el.innerHTML = `
        <div class="item-head">
          <div>
            <div class="item-title">${escapeHtml(item.title || item.url)}</div>
            <div class="item-meta">${escapeHtml(item.format.toUpperCase())} | quality: ${escapeHtml(item.quality)} | source: ${escapeHtml(item.source)} | retries: ${item.retryCount || 0}</div>
            <div class="item-meta">${escapeHtml(item.url)}</div>
          </div>
          <span class="badge ${escapeHtml(item.status)}">${escapeHtml(item.status)}</span>
        </div>
        <div class="progress-wrap">
          <div class="progress-track"><div class="progress-bar" style="width:${Math.max(0, Math.min(100, Number(item.progressPercent) || 0))}%"></div></div>
        </div>
        ${item.error ? `<div class="item-meta">Error: ${escapeHtml(item.error)}</div>` : ""}
      `;
      const actions = document.createElement("div");
      actions.className = "actions";
      if (item.status === "running" && item.id === state.queueCurrentItemId) {
        const cancel = button("Cancel Current", "danger", async () => {
          if (state.activeDownloadJobId) await postJSON("/api/download-cancel", { job_id: state.activeDownloadJobId }, 15000);
        });
        actions.appendChild(cancel);
      }
      if (["failed", "canceled"].includes(item.status)) {
        actions.appendChild(button("Retry", "secondary", () => {
          Object.assign(item, { status: "queued", error: "", progressPercent: 0 });
          persistQueueState();
          renderQueue();
        }));
      }
      if (item.status !== "running") {
        actions.appendChild(button("Remove", "secondary", () => {
          state.downloadQueue = state.downloadQueue.filter((q) => q.id !== item.id);
          persistQueueState();
          renderQueue();
        }));
      }
      el.appendChild(actions);
      list.appendChild(el);
    }
  }

  async function runQueue() {
    if (state.queueRunning) return;
    state.queueRunning = true;
    state.queuePaused = false;
    renderQueue();
    while (state.queueRunning && !state.queuePaused) {
      const item = state.downloadQueue.find((q) => q.status === "queued");
      if (!item) break;
      item.status = "running";
      item.startedAt = nowStamp();
      state.queueCurrentItemId = item.id;
      persistQueueState();
      renderQueue();
      try {
        const result = await startDownloadFlow(item.url, item.format, {
          onProgress: (progress) => {
            item.progressPercent = Number(progress.progress_percent || 0);
            item.progressEta = progress.eta || "";
            item.progressSpeed = progress.speed || "";
            renderQueue();
          },
        });
        Object.assign(item, { status: "completed", finishedAt: nowStamp(), filename: result.filename, downloadUrl: result.download_url, progressPercent: 100, error: "" });
      } catch (err) {
        item.retryCount = Number(item.retryCount || 0) + 1;
        const maxRetries = Math.max(0, Math.min(5, Number($("queue-retry-max").value || 2)));
        if (item.retryCount <= maxRetries) {
          item.status = "queued";
          item.error = `Retrying after error: ${err.message || "Download failed."}`;
        } else {
          item.status = "failed";
          item.error = err.message || "Download failed.";
        }
      }
      state.queueCurrentItemId = null;
      persistQueueState();
      renderQueue();
    }
    state.queueRunning = false;
    renderQueue();
  }

  function pauseQueue() {
    state.queuePaused = true;
    state.queueRunning = false;
    showToast("Queue paused.", "warning");
  }

  async function loadDownloadsList() {
    const data = await getJSON("/api/downloads-list");
    $("downloads-list-summary").textContent = `${data.count || 0} file(s) in downloads.`;
    const list = $("downloads-list");
    list.innerHTML = "";
    if (!data.files?.length) {
      list.innerHTML = '<div class="item">No downloads yet.</div>';
      return;
    }
    for (const file of data.files) {
      const el = document.createElement("div");
      el.className = "item";
      el.innerHTML = `
        <div class="item-head">
          <div>
            <div class="item-title">${escapeHtml(file.filename)}</div>
            <div class="item-meta">${bytesToHuman(file.size_bytes || 0)} | ${escapeHtml(file.updated_at || "")}</div>
          </div>
        </div>`;
      const actions = document.createElement("div");
      actions.className = "actions";
      const link = document.createElement("a");
      link.href = file.download_url;
      link.download = file.filename;
      link.innerHTML = '<button type="button">Save</button>';
      actions.appendChild(link);
      actions.appendChild(button("Delete", "danger", async () => {
        await postJSON("/api/downloads-delete", { filename: file.filename }, 15000);
        showToast("Deleted file.", "success");
        loadDownloadsList();
      }));
      el.appendChild(actions);
      list.appendChild(el);
    }
  }

  async function loadJobsList() {
    const data = await getJSON("/api/jobs-list");
    const list = $("jobs-list");
    list.innerHTML = "";
    if (!data.jobs?.length) {
      list.innerHTML = '<div class="item">No jobs yet.</div>';
      return;
    }
    for (const job of data.jobs) {
      const el = document.createElement("div");
      el.className = "item";
      el.innerHTML = `
        <div class="item-head">
          <div>
            <div class="item-title">${escapeHtml(job.filename || job.url)}</div>
            <div class="item-meta">${escapeHtml(job.format || "")} | ${escapeHtml(job.quality || "")} | ${escapeHtml(job.updated_at || "")}</div>
          </div>
          <span class="badge ${escapeHtml(job.status || "")}">${escapeHtml(job.status || "")}</span>
        </div>
        <div class="progress-wrap"><div class="progress-track"><div class="progress-bar" style="width:${Number(job.progress_percent || 0)}%"></div></div></div>
        ${job.error ? `<div class="item-meta">Error: ${escapeHtml(job.error)}</div>` : ""}
        ${Array.isArray(job.log_tail) && job.log_tail.length ? `<pre class="queue-log-tail">${escapeHtml(job.log_tail.slice(-8).join("\n"))}</pre>` : ""}
      `;
      list.appendChild(el);
    }
  }

  function renderChannelVideos(data) {
    state.channelVideos = data.videos || [];
    $("channel-summary").textContent = `${data.source || "Channel"} | ${data.count || 0} video(s)`;
    const list = $("channel-list");
    list.innerHTML = "";
    if (!state.channelVideos.length) {
      list.innerHTML = '<div class="item">No videos found.</div>';
      return;
    }
    for (const video of state.channelVideos) {
      const el = document.createElement("div");
      el.className = "item";
      el.innerHTML = `<div class="item-title">${escapeHtml(video.title || video.url)}</div><div class="item-meta">${escapeHtml(video.url)}</div>`;
      const actions = document.createElement("div");
      actions.className = "actions";
      actions.appendChild(button("Queue MP4", "secondary", () => enqueueDownload(video.url, "mp4", selectedQuality(), "channel", video.title)));
      actions.appendChild(button("Queue MP3", "secondary", () => enqueueDownload(video.url, "mp3", "best", "channel", video.title)));
      actions.appendChild(button("Download MP4", "", () => startDownloadFlow(video.url, "mp4")));
      el.appendChild(actions);
      list.appendChild(el);
    }
  }

  function button(text, cls, onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    if (cls) btn.className = cls;
    btn.textContent = text;
    btn.addEventListener("click", onClick);
    return btn;
  }

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch]);
  }

  async function exportQueueMp4Bundle() {
    const filenames = state.downloadQueue.filter((item) => item.status === "completed" && item.filename?.toLowerCase().endsWith(".mp4")).map((item) => item.filename);
    if (!filenames.length) return showToast("No completed MP4 queue items to bundle.", "warning");
    const result = await postJSON("/api/queue-export-mp4", { filenames }, 60000);
    renderSaveActions(result.download_url, result.filename);
    showToast(`Bundle created with ${result.included_count} file(s).`, "success");
  }

  function exportQueueJsonFile() {
    const blob = new Blob([JSON.stringify(state.downloadQueue, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `youtube-queue-${Date.now()}.json`;
    link.click();
    URL.revokeObjectURL(url);
  }

  async function importQueueJsonFile(file) {
    const text = await file.text();
    const parsed = JSON.parse(text);
    if (!Array.isArray(parsed)) throw new Error("Queue import must be a JSON array.");
    state.downloadQueue = parsed;
    persistQueueState();
    renderQueue();
  }

  function switchPage(page) {
    document.querySelectorAll(".page").forEach((el) => el.classList.add("hidden"));
    $(`page-${page}`)?.classList.remove("hidden");
    document.querySelectorAll(".tab").forEach((btn) => btn.classList.toggle("is-active", btn.dataset.page === page));
    if (page === "downloads") loadDownloadsList().catch((err) => showToast(err.message, "error"));
    if (page === "jobs") loadJobsList().catch((err) => showToast(err.message, "error"));
  }

  function bindEvents() {
    document.querySelectorAll(".tab").forEach((btn) => btn.addEventListener("click", () => switchPage(btn.dataset.page)));
    $("info-btn").addEventListener("click", async () => {
      const data = await postJSON("/api/video-info", { url: $("direct-url").value }, 40000);
      $("video-info").classList.remove("hidden");
      $("video-info").innerHTML = `<h3>${escapeHtml(data.title || "Untitled")}</h3><p class="muted">${escapeHtml(data.channel || "")} | ${data.duration || 0}s</p>${data.thumbnail ? `<img src="${escapeHtml(data.thumbnail)}" alt="" style="max-width:220px;border-radius:8px">` : ""}`;
    });
    $("download-mp4-btn").addEventListener("click", () => startDownloadFlow($("direct-url").value, "mp4"));
    $("download-mp3-btn").addEventListener("click", () => startDownloadFlow($("direct-url").value, "mp3"));
    $("queue-mp4-btn").addEventListener("click", () => enqueueDownload($("direct-url").value, "mp4"));
    $("queue-mp3-btn").addEventListener("click", () => enqueueDownload($("direct-url").value, "mp3", "best"));
    $("cancel-btn").addEventListener("click", async () => {
      if (state.activeDownloadJobId) await postJSON("/api/download-cancel", { job_id: state.activeDownloadJobId }, 15000);
    });
    $("channel-fetch-btn").addEventListener("click", async () => {
      const data = await postJSON("/api/channel-videos", { url: $("channel-url").value, max_results: $("channel-max").value }, 50000);
      renderChannelVideos(data);
    });
    $("channel-queue-mp4-btn").addEventListener("click", () => state.channelVideos.forEach((video) => enqueueDownload(video.url, "mp4", selectedQuality(), "channel", video.title)));
    $("channel-queue-mp3-btn").addEventListener("click", () => state.channelVideos.forEach((video) => enqueueDownload(video.url, "mp3", "best", "channel", video.title)));
    $("queue-start-btn").addEventListener("click", runQueue);
    $("queue-pause-btn").addEventListener("click", pauseQueue);
    $("queue-retry-failed-btn").addEventListener("click", () => {
      state.downloadQueue.forEach((item) => {
        if (item.status === "failed") Object.assign(item, { status: "queued", error: "", progressPercent: 0 });
      });
      persistQueueState();
      renderQueue();
    });
    $("queue-clear-finished-btn").addEventListener("click", () => {
      state.downloadQueue = state.downloadQueue.filter((item) => !["completed", "failed", "canceled"].includes(item.status));
      persistQueueState();
      renderQueue();
    });
    $("queue-clear-all-btn").addEventListener("click", () => {
      if (!confirm("Clear all queue items?")) return;
      state.downloadQueue = [];
      persistQueueState();
      renderQueue();
    });
    $("queue-search").addEventListener("input", (e) => {
      state.queueFilters.query = e.target.value || "";
      renderQueue();
    });
    $("queue-sort").addEventListener("change", (e) => {
      state.queueFilters.sort = e.target.value || "newest";
      renderQueue();
    });
    $("queue-export-json-btn").addEventListener("click", exportQueueJsonFile);
    $("queue-import-json-btn").addEventListener("click", () => $("queue-import-file").click());
    $("queue-import-file").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      await importQueueJsonFile(file);
      e.target.value = "";
    });
    $("queue-export-mp4-btn").addEventListener("click", exportQueueMp4Bundle);
    $("queue-clean-bundles-btn").addEventListener("click", async () => {
      const result = await postJSON("/api/bundles-cleanup", {}, 60000);
      showToast(`Deleted ${result.deleted?.length || 0} old bundle(s).`, "success");
    });
    $("downloads-refresh-btn").addEventListener("click", loadDownloadsList);
    $("downloads-cleanup-btn").addEventListener("click", async () => {
      const result = await postJSON("/api/downloads-cleanup", { keep_latest: $("downloads-keep-latest").value }, 60000);
      showToast(`Deleted ${result.deleted?.length || 0} old download(s).`, "success");
      loadDownloadsList();
    });
    $("jobs-refresh-btn").addEventListener("click", loadJobsList);
  }

  async function init() {
    bindEvents();
    hideProgress();
    try {
      const deps = await getJSON("/api/dependencies");
      const versions = await getJSON("/api/tool-versions");
      $("dependency-status").textContent = `yt-dlp: ${deps.yt_dlp ? versions.yt_dlp || "installed" : "missing"} | ffmpeg: ${deps.ffmpeg ? "installed" : "missing"} | Python: ${versions.python || "unknown"}`;
    } catch (err) {
      $("dependency-status").textContent = `Tool check failed: ${err.message}`;
    }
    await loadQueueState();
  }

  init().catch((err) => showToast(err.message || "App failed to start.", "error"));
})();

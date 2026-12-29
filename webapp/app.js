/* Personal Runner Mini App – live dashboard */
(function () {
  "use strict";

  const tg = window.Telegram?.WebApp;
  if (tg) {
    tg.ready();
    tg.expand();
    tg.setHeaderColor("#0a0a0f");
    tg.setBackgroundColor("#0a0a0f");
    try {
      tg.enableClosingConfirmation();
    } catch (e) {}
  }

  const API = window.location.origin + "/api";
  let currentPid = null;
  let pollTimer = null;
  let lastData = null;

  // ---------- Helpers ----------
  function $(id) {
    return document.getElementById(id);
  }

  function toast(msg, type = "") {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast show " + type;
    setTimeout(() => el.classList.remove("show"), 2800);
  }

  function formatBytes(b) {
    if (b == null || isNaN(b)) return "—";
    if (b < 1024) return b + " B";
    if (b < 1048576) return (b / 1024).toFixed(1) + " KB";
    if (b < 1073741824) return (b / 1048576).toFixed(1) + " MB";
    return (b / 1073741824).toFixed(2) + " GB";
  }

  function formatDuration(sec) {
    if (sec == null || sec < 0) return "0m";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m`;
  }

  function authHeaders() {
    const headers = { "Content-Type": "application/json" };
    if (tg?.initData) {
      headers["X-Telegram-Init-Data"] = tg.initData;
    }
    return headers;
  }

  // ---------- Fetch live data ----------
  async function fetchStatus() {
    try {
      const res = await fetch(API + "/status", {
        headers: authHeaders(),
        cache: "no-store",
      });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      lastData = data;
      render(data);
      $("header-status").textContent = "Connected · live";
      $("last-update").textContent =
        "Last update: " + new Date().toLocaleTimeString();
    } catch (err) {
      console.error(err);
      $("header-status").textContent = "Connection issue…";
      // keep last good data visible
    }
  }

  function render(data) {
    // Balance
    $("balance-value").textContent =
      "$" + (data.balance ?? 0).toFixed(2);

    // Host
    const h = data.host || {};
    $("host-ip").textContent = h.ip || "—";
    $("host-country").textContent = h.country
      ? `${h.country_code || ""} ${h.country}`.trim()
      : "—";
    $("host-city").textContent = [h.city, h.org || h.isp]
      .filter(Boolean)
      .join(" · ") || "—";
    $("host-cpu").textContent = (h.cpu_percent ?? 0).toFixed(1) + "%";
    $("host-ram").textContent =
      formatBytes(h.ram_used) + " / " + formatBytes(h.ram_total) +
      ` (${(h.ram_percent ?? 0).toFixed(0)}%)`;
    $("host-disk").textContent = formatBytes(h.disk_free);
    $("host-net").textContent =
      formatBytes(h.net_recv) + " ↓ / " + formatBytes(h.net_sent) + " ↑";
    $("host-uptime").textContent = formatDuration(h.uptime_sec);

    // Bars
    $("bar-cpu").style.width = Math.min(100, h.cpu_percent || 0) + "%";
    $("bar-ram").style.width = Math.min(100, h.ram_percent || 0) + "%";
    $("bar-disk").style.width =
      Math.min(100, h.disk_percent || 0) + "%";

    // Projects
    const list = $("projects-list");
    const projects = data.projects || [];
    $("project-count").textContent = projects.length;

    if (!projects.length) {
      list.innerHTML = `
        <div class="empty-state" id="empty-projects">
          <div class="empty-icon">📭</div>
          <p>No active projects</p>
          <p class="hint">Upload via the bot or use the button below</p>
        </div>`;
      return;
    }

    list.innerHTML = projects
      .map(
        (p, i) => `
      <div class="project-item" style="animation-delay:${i * 0.05}s"
           onclick="openProject(${p.pid})">
        <div class="project-top">
          <div class="project-name">${escapeHtml(p.file_name)}</div>
          <div class="project-pid">PID ${p.pid}</div>
        </div>
        <div class="project-metrics">
          <div class="metric">
            <span class="metric-label">CPU</span>
            <span class="metric-value">${(p.cpu || 0).toFixed(1)}%</span>
          </div>
          <div class="metric">
            <span class="metric-label">RAM</span>
            <span class="metric-value">${formatBytes(p.ram)}</span>
          </div>
          <div class="metric">
            <span class="metric-label">Traffic</span>
            <span class="metric-value">${formatBytes(p.traffic)}</span>
          </div>
        </div>
        <div class="project-footer">
          <span class="time-left">⏱ ${formatDuration(p.remaining_sec)} left</span>
          <span class="cost">💰 $${(p.cost || 0).toFixed(3)}</span>
        </div>
      </div>`
      )
      .join("");
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---------- Project modal ----------
  window.openProject = function (pid) {
    const p = (lastData?.projects || []).find((x) => x.pid === pid);
    if (!p) return;
    currentPid = pid;
    $("modal-title").textContent = p.file_name;
    $("modal-body").innerHTML = `
      <div class="detail-row"><span class="detail-label">PID</span><span>${p.pid}</span></div>
      <div class="detail-row"><span class="detail-label">CPU</span><span>${(p.cpu || 0).toFixed(1)}%</span></div>
      <div class="detail-row"><span class="detail-label">RAM</span><span>${formatBytes(p.ram)}</span></div>
      <div class="detail-row"><span class="detail-label">Traffic used</span><span>${formatBytes(p.traffic)}</span></div>
      <div class="detail-row"><span class="detail-label">Cost so far</span><span>$${(p.cost || 0).toFixed(4)}</span></div>
      <div class="detail-row"><span class="detail-label">Started</span><span>${p.started_at || "—"}</span></div>
      <div class="detail-row"><span class="detail-label">Expires</span><span>${p.expires_at || "—"}</span></div>
      <div class="detail-row"><span class="detail-label">Time left</span><span>${formatDuration(p.remaining_sec)}</span></div>
      <div class="detail-row"><span class="detail-label">Days until auto-delete</span><span>${(p.remaining_sec / 86400).toFixed(2)} d</span></div>
    `;
    $("project-modal").classList.add("open");
  };

  window.closeModal = function () {
    $("project-modal").classList.remove("open");
    currentPid = null;
  };

  window.stopProject = async function () {
    if (!currentPid) return;
    try {
      const res = await fetch(API + "/project/" + currentPid + "/stop", {
        method: "POST",
        headers: authHeaders(),
      });
      const data = await res.json();
      if (data.ok) {
        toast("Project stopped", "success");
        closeModal();
        fetchStatus();
      } else {
        toast(data.error || "Failed", "error");
      }
    } catch (e) {
      toast("Network error", "error");
    }
  };

  window.extendProject = async function () {
    if (!currentPid) return;
    try {
      const res = await fetch(API + "/project/" + currentPid + "/extend", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ hours: 1 }),
      });
      const data = await res.json();
      if (data.ok) {
        toast("Extended +1 hour", "success");
        fetchStatus();
        // refresh modal content
        openProject(currentPid);
      } else {
        toast(data.error || "Failed", "error");
      }
    } catch (e) {
      toast("Network error", "error");
    }
  };

  window.forceRefresh = function () {
    toast("Refreshing…");
    fetchStatus();
  };

  window.openBotUpload = function () {
    if (tg) {
      tg.openTelegramLink("https://t.me/" + (tg.initDataUnsafe?.user ? "" : "") + "");
      // Prefer switching back to bot
      try {
        tg.close();
      } catch (e) {}
    }
    toast("Open the bot and tap Upload & Run Project");
  };

  window.showTutorial = function () {
    if (tg) {
      tg.showPopup({
        title: "Tutorial",
        message:
          "1. Upload .py / .js / .ts / .go / .java / .php / .rs or a ZIP\n" +
          "2. Choose duration (hours or days)\n" +
          "3. Watch live CPU / RAM / traffic here\n" +
          "4. AI auto-heals crashed projects\n" +
          "5. Balance is deducted based on runtime",
        buttons: [{ type: "ok" }],
      });
    } else {
      alert(
        "Upload projects via the bot. Live stats refresh every 2 seconds. AI auto-heals errors."
      );
    }
  };

  // ---------- Start polling ----------
  fetchStatus();
  pollTimer = setInterval(fetchStatus, 2000);

  // Clean on page hide
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      clearInterval(pollTimer);
    } else {
      fetchStatus();
      pollTimer = setInterval(fetchStatus, 2000);
    }
  });
})();

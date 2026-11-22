// WAR-ALARM Situation Room Auto-Polling & Telemetry Update (T07, S-04)

document.addEventListener("DOMContentLoaded", () => {
  const pollIntervalMs = 15000;
  let lastSuccessTime = null;

  function formatUtcClock(dateObj) {
    return dateObj.toISOString().slice(11, 19) + " UTC";
  }

  function updatePollingIndicator(anyFailed) {
    const pollBox = document.getElementById("poll-gauge-box");
    const pollDot = document.getElementById("poll-status-dot");
    const pollText = document.getElementById("poll-last-updated");

    if (!anyFailed) {
      lastSuccessTime = formatUtcClock(new Date());
      if (pollDot) pollDot.className = "status-dot status-healthy";
      if (pollBox && pollBox.style) pollBox.style.borderColor = "var(--border-color)";
      if (pollText) {
        pollText.textContent = lastSuccessTime;
        if (pollText.style) pollText.style.color = "var(--text-main)";
      }
      return;
    }

    if (pollDot) pollDot.className = "status-dot status-degraded";
    if (pollBox && pollBox.style) pollBox.style.borderColor = "var(--color-degraded)";
    if (pollText) {
      pollText.textContent =
        "갱신 실패 (이전 수치 유지" + (lastSuccessTime ? " · " + lastSuccessTime : "") + ")";
      if (pollText.style) pollText.style.color = "var(--color-degraded)";
    }
  }

  function escapeHtml(raw) {
    if (raw === null || raw === undefined) return "";
    return String(raw)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderSourcesFreshnessTable(sources) {
    const tbody = document.getElementById("sources-freshness-tbody");
    if (!tbody || !Array.isArray(sources)) return;

    tbody.innerHTML = sources.map((src) => {
      const officialBadge = src.is_official
        ? ' <span style="font-size:0.7rem;color:var(--badge-info);">[공식]</span>'
        : "";
      const health = String(src.health_status || "").toLowerCase();
      let statusHtml = '<small style="color:var(--text-muted);">OFF</small>';
      if (health === "healthy") {
        statusHtml = '<span class="status-dot status-healthy"></span> <small>FRESH</small>';
      } else if (health === "degraded") {
        statusHtml = '<span class="status-dot status-degraded"></span> <small>STALE</small>';
      } else if (health === "down") {
        statusHtml = '<span class="status-dot status-unhealthy"></span> <small>DOWN</small>';
      }

      return (
        "<tr>" +
          "<td><strong>" + escapeHtml(src.name || src.id || "") + "</strong>" + officialBadge + "</td>" +
          "<td>" + escapeHtml(src.staleness_seconds ?? 0) + "s</td>" +
          "<td>" + escapeHtml(src.consecutive_failures ?? 0) + "</td>" +
          "<td>" + statusHtml + "</td>" +
        "</tr>"
      );
    }).join("");
  }

  function renderAlertOutboxCard(data) {
    if (!data || !data.queue_status) return;
    const qs = data.queue_status;

    const pendingEl = document.getElementById("outbox-card-pending");
    const processingEl = document.getElementById("outbox-card-processing");
    const retryWaitEl = document.getElementById("outbox-card-retry-wait");
    const sentEl = document.getElementById("outbox-card-sent");
    const deadEl = document.getElementById("outbox-card-dead-letter");
    const deadBoxEl = document.getElementById("outbox-card-dead-letter-box");

    if (pendingEl) pendingEl.textContent = String(qs.pending ?? 0);
    if (processingEl) processingEl.textContent = String(qs.processing ?? 0);
    if (retryWaitEl) retryWaitEl.textContent = String(qs.retry_wait ?? 0);
    if (sentEl) sentEl.textContent = String(qs.sent ?? 0);

    const deadCount = Number(qs.dead_letter ?? 0);
    if (deadEl) {
      deadEl.textContent = String(deadCount);
      if (deadEl.style) {
        deadEl.style.color = deadCount > 0 ? "var(--badge-crit)" : "var(--text-main)";
      }
    }
    if (deadBoxEl && deadBoxEl.style) {
      deadBoxEl.style.borderColor = deadCount > 0 ? "var(--badge-crit)" : "var(--border-color)";
    }
  }

  async function updateStatusTelemetry() {
    const hasStatusHeader = Boolean(
      document.getElementById("status-dot") ||
      document.getElementById("db-latency") ||
      document.getElementById("poll-gauge-box")
    );
    const hasSourcesTable = Boolean(document.getElementById("sources-freshness-tbody"));
    const hasOutboxCard = Boolean(document.getElementById("outbox-card-pending"));

    if (!hasStatusHeader && !hasSourcesTable && !hasOutboxCard) {
      return;
    }

    const tasks = [];
    if (hasStatusHeader) {
      tasks.push(
        fetch("/api/v1/status").then(async (resp) => {
          if (!resp.ok && resp.status !== 503) {
            throw new Error("Status HTTP " + resp.status);
          }
          const data = await resp.json();

          const dot = document.getElementById("status-dot");
          const text = document.getElementById("status-text");
          const dbLatency = document.getElementById("db-latency");
          const sourceSummary = document.getElementById("sources-summary");
          const outboxPending = document.getElementById("outbox-pending");
          const deadLetter = document.getElementById("dead-letter-count");

          if (dot && text && data.status) {
            dot.className = `status-dot status-${data.status}`;
            text.textContent = data.status.toUpperCase();
          }

          if (dbLatency && data.database) {
            dbLatency.textContent = data.database.latency_ms !== null ? `${data.database.latency_ms}ms` : "N/A";
          }

          if (sourceSummary && data.collectors) {
            const c = data.collectors;
            sourceSummary.textContent = `${c.healthy_sources}/${c.active_sources} Fresh`;
          }

          if (outboxPending && data.alert_pipeline) {
            outboxPending.textContent = data.alert_pipeline.pending_count;
          }

          if (deadLetter && data.alert_pipeline) {
            deadLetter.textContent = data.alert_pipeline.dead_letter_count;
          }
        })
      );
    }

    if (hasSourcesTable) {
      tasks.push(
        fetch("/api/v1/sources?is_enabled=true").then(async (resp) => {
          if (!resp.ok) {
            throw new Error("Sources HTTP " + resp.status);
          }
          const payload = await resp.json();
          renderSourcesFreshnessTable(payload.sources);
        })
      );
    }

    if (hasOutboxCard) {
      tasks.push(
        fetch("/api/v1/alerts/status").then(async (resp) => {
          if (!resp.ok) {
            throw new Error("Alerts status HTTP " + resp.status);
          }
          const payload = await resp.json();
          renderAlertOutboxCard(payload);
        })
      );
    }

    const results = await Promise.allSettled(tasks);
    let anyFailed = false;
    results.forEach((res) => {
      if (res.status === "rejected") {
        anyFailed = true;
        console.warn("Telemetry polling failed:", res.reason);
      }
    });
    updatePollingIndicator(anyFailed);
  }

  // Periodic poll every 15s
  setInterval(updateStatusTelemetry, pollIntervalMs);
});

// WAR-ALARM Situation Room Auto-Polling & Telemetry Update (T07)

document.addEventListener("DOMContentLoaded", () => {
  const pollIntervalMs = 15000;

  async function updateStatusTelemetry() {
    try {
      const resp = await fetch("/api/v1/status");
      if (!resp.ok && resp.status !== 503) return;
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
    } catch (err) {
      console.warn("Telemetry polling failed:", err);
    }
  }

  // Periodic poll every 15s
  setInterval(updateStatusTelemetry, pollIntervalMs);
});

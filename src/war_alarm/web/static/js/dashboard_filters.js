// WAR-ALARM dashboard filter persistence (T20 Step 1).
//
// The dashboard period/scope are SSR query params (`/?window=6h&scope=global&...`). Navigating to
// the admin console and back used to drop them. This file keeps the user's choice in localStorage
// (`waralarm.dashboard.filters.v1`) and:
//   1. on `/` without ?window=, redirects once to the saved filters (URL wins when present),
//   2. rewrites every "back to the dashboard" link (`[data-dashboard-link]`) with the saved query.
// Every storage access is wrapped in try/catch (private mode / blocked storage must not break the page).
(function () {
  "use strict";

  var STORAGE_KEY = "waralarm.dashboard.filters.v1";
  var WINDOWS = ["1h", "6h", "12h", "24h", "3d", "72h", "7d"];
  var SCOPES = ["korea_impact", "global", "korea", "all"];
  var DEFAULTS = { window: "24h", scope: "korea_impact", include_info: false, include_low: false };

  function readSaved() {
    try {
      var raw = window.localStorage.getItem(STORAGE_KEY);
      if (!raw) return null;
      var data = JSON.parse(raw);
      if (!data || typeof data !== "object") return null;
      if (WINDOWS.indexOf(data.window) === -1) return null;
      return {
        window: data.window,
        scope: SCOPES.indexOf(data.scope) === -1 ? DEFAULTS.scope : data.scope,
        include_info: data.include_info === true,
        include_low: data.include_low === true,
      };
    } catch (_e) {
      return null;
    }
  }

  function writeSaved(filters) {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(filters));
    } catch (_e) {
      /* storage unavailable: the page keeps working with URL-only filters */
    }
  }

  function toQuery(filters) {
    return (
      "window=" + encodeURIComponent(filters.window) +
      "&scope=" + encodeURIComponent(filters.scope) +
      "&include_info=" + (filters.include_info ? "true" : "false") +
      "&include_low=" + (filters.include_low ? "true" : "false")
    );
  }

  function isDefault(filters) {
    return (
      filters.window === DEFAULTS.window &&
      filters.scope === DEFAULTS.scope &&
      !filters.include_info &&
      !filters.include_low
    );
  }

  // 1) Redirect once when landing on "/" without ?window= and a saved choice exists.
  var onDashboard = window.location.pathname === "/";
  var params = new URLSearchParams(window.location.search);
  if (onDashboard && !params.has("window")) {
    var saved = readSaved();
    // Loop guard: after replace() the URL carries ?window=, and a default-valued save needs no hop at all.
    if (saved && !isDefault(saved)) {
      var merged = {
        window: saved.window,
        scope: params.has("scope") ? params.get("scope") : saved.scope,
        include_info: params.has("include_info") ? params.get("include_info") === "true" : saved.include_info,
        include_low: params.has("include_low") ? params.get("include_low") === "true" : saved.include_low,
      };
      window.location.replace("/?" + toQuery(merged));
    }
  }

  // 2) After the DOM is ready: persist what the server resolved, and refresh back-links.
  document.addEventListener("DOMContentLoaded", function () {
    var dataEl = document.getElementById("dashboard-filters-data");
    if (dataEl) {
      try {
        var resolved = JSON.parse(dataEl.textContent || "{}");
        if (WINDOWS.indexOf(resolved.window) !== -1) {
          writeSaved({
            window: resolved.window,
            scope: SCOPES.indexOf(resolved.scope) === -1 ? DEFAULTS.scope : resolved.scope,
            include_info: resolved.include_info === true,
            include_low: resolved.include_low === true,
          });
        }
      } catch (_e) {
        /* malformed payload: ignore */
      }
    }

    var current = readSaved();
    if (!current) return;
    var links = document.querySelectorAll("[data-dashboard-link]");
    for (var i = 0; i < links.length; i++) {
      links[i].setAttribute("href", "/?" + toQuery(current));
    }
  });

  window.WarAlarmFilters = { STORAGE_KEY: STORAGE_KEY, readSaved: readSaved, toQuery: toQuery };
})();

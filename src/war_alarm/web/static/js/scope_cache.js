// WAR-ALARM stale-while-revalidate cache for the dashboard's scope switch (T30 Step 4).
//
// 한반도 <-> 글로벌 (and period) links are plain navigations, so everything the page shows is fetched again after every
// switch. This module keeps the last response of each card per scope/period, paints it immediately on the next visit,
// and refreshes it in the background:
//   * memory Map + sessionStorage: the Map dedupes within a page, sessionStorage survives the navigation of a switch;
//   * load(): one request per URL at a time (callers share it), a newer URL of the same kind cancels the older one
//     (AbortController);
//   * swr(): paint cached value -> request -> paint fresh value, or one shared neutral failure message (no HTTP code,
//     no request id: those go to the console only, T27 Step 5);
//   * a small "갱신 중" badge while any revalidation is in flight.
// Every storage access is wrapped in try/catch (private mode / quota must never break the page).
(function (root) {
  "use strict";

  var PREFIX = "waralarm.scopecache.v1:";
  var MAX_AGE_MS = 30 * 60 * 1000;
  var MAX_ENTRY_CHARS = 700000;
  var FAILED_TEXT = "일시적으로 불러오지 못했습니다. 잠시 후 다시 시도합니다";
  var BADGE_ID = "scope-refreshing-badge";

  var mem = new Map(); // "kind|key" -> {t, data}
  var inflight = new Map(); // "kind|url" -> Promise
  var controllers = new Map(); // kind -> {url, ctrl}
  var painted = new Set(); // "kind|key" already painted on this page: later polls never repaint stale data
  var busy = 0;
  var marks = {}; // kind -> first paint {source: "cache" | "network", at: ms since navigation start, renderMs, fresh?}

  function nowMs() {
    return typeof performance !== "undefined" && performance.now ? performance.now() : Date.now();
  }

  function slot(kind, key) {
    return kind + "|" + key;
  }

  function storage() {
    try {
      return root.sessionStorage || null;
    } catch (_e) {
      return null;
    }
  }

  function evictOldest(store) {
    try {
      var oldestKey = null;
      var oldestT = Infinity;
      for (var i = 0; i < store.length; i++) {
        var k = store.key(i);
        if (!k || k.indexOf(PREFIX) !== 0) continue;
        var t = 0;
        try {
          t = (JSON.parse(store.getItem(k)) || {}).t || 0;
        } catch (_e) {
          t = 0;
        }
        if (t < oldestT) {
          oldestT = t;
          oldestKey = k;
        }
      }
      if (oldestKey) store.removeItem(oldestKey);
      return oldestKey !== null;
    } catch (_e) {
      return false;
    }
  }

  function get(kind, key) {
    var s = slot(kind, key);
    var hit = mem.get(s);
    if (!hit) {
      var store = storage();
      if (store) {
        try {
          var raw = store.getItem(PREFIX + s);
          if (raw) {
            var parsed = JSON.parse(raw);
            if (parsed && typeof parsed.t === "number" && "data" in parsed) {
              hit = parsed;
              mem.set(s, hit);
            }
          }
        } catch (_e) {
          hit = null;
        }
      }
    }
    if (!hit) return null;
    if (Date.now() - hit.t > MAX_AGE_MS) {
      mem.delete(s);
      return null;
    }
    return hit;
  }

  function set(kind, key, data) {
    var s = slot(kind, key);
    var entry = { t: Date.now(), data: data };
    mem.set(s, entry);
    var store = storage();
    if (!store) return;
    var text;
    try {
      text = JSON.stringify(entry);
    } catch (_e) {
      return;
    }
    if (text.length > MAX_ENTRY_CHARS) return; // too large to keep across navigations; the in-page Map still has it
    for (var attempt = 0; attempt < 6; attempt++) {
      try {
        store.setItem(PREFIX + s, text);
        return;
      } catch (_e) {
        if (!evictOldest(store)) return; // quota exhausted and nothing of ours left to drop
      }
    }
  }

  function setBadge() {
    try {
      var el = root.document && root.document.getElementById(BADGE_ID);
      if (!el) return;
      if (busy > 0) el.removeAttribute("hidden");
      else el.setAttribute("hidden", "");
    } catch (_e) {
      /* optional UI */
    }
  }

  function badgeVisible() {
    try {
      var el = root.document && root.document.getElementById(BADGE_ID);
      return !!el && !el.hasAttribute("hidden");
    } catch (_e) {
      return false;
    }
  }

  function begin() {
    busy += 1;
    setBadge();
  }

  function end() {
    busy = Math.max(0, busy - 1);
    setBadge();
  }

  // load(kind, key, url): shared request; resolves {ok, data, status, requestId, aborted, error}. Never rejects.
  function load(kind, key, url) {
    var flight = kind + "|" + url;
    if (inflight.has(flight)) return inflight.get(flight);

    var prev = controllers.get(kind);
    if (prev && prev.url !== url) {
      try {
        prev.ctrl.abort(); // a newer scope/period of the same card supersedes the older request
      } catch (_e) {
        /* already settled */
      }
    }
    var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    controllers.set(kind, { url: url, ctrl: ctrl || { abort: function () {} } });

    var p = root
      .fetch(url, ctrl ? { signal: ctrl.signal } : undefined)
      .then(function (resp) {
        if (!resp.ok) {
          return { ok: false, status: resp.status, requestId: resp.headers.get("X-Request-ID") || "-" };
        }
        return resp.json().then(function (data) {
          set(kind, key, data);
          return { ok: true, data: data, status: resp.status };
        });
      })
      .catch(function (err) {
        var aborted = !!(err && err.name === "AbortError");
        return { ok: false, aborted: aborted, error: err };
      })
      .then(function (result) {
        inflight.delete(flight);
        var cur = controllers.get(kind);
        if (cur && cur.url === url) controllers.delete(kind);
        return result;
      });
    inflight.set(flight, p);
    return p;
  }

  // swr({kind, key, url, render(data, {stale}), onFail({painted, status}), skipCache})
  function swr(opts) {
    var s = slot(opts.kind, opts.key);
    var didPaint = painted.has(s);
    begin(); // the badge goes up before a stale value is drawn, so stale data is never shown without it
    if (!didPaint && !opts.skipCache) {
      var cached = get(opts.kind, opts.key);
      if (cached) {
        var t0 = nowMs();
        try {
          opts.render(cached.data, { stale: true });
          didPaint = true;
          painted.add(s);
          marks[opts.kind] = { source: "cache", at: nowMs(), renderMs: nowMs() - t0, badgeUp: badgeVisible() };
        } catch (err) {
          console.warn("Cached " + opts.kind + " could not be drawn:", err);
        }
      }
    }
    return load(opts.kind, opts.key, opts.url).then(function (res) {
      try {
        if (res.aborted) return res;
        if (res.ok) {
          var t1 = nowMs();
          try {
            opts.render(res.data, { stale: false });
            painted.add(s);
            var fresh = { at: nowMs(), renderMs: nowMs() - t1 };
            if (marks[opts.kind]) marks[opts.kind].fresh = fresh; // keep the first paint (cache or network) as the headline
            else marks[opts.kind] = { source: "network", at: fresh.at, renderMs: fresh.renderMs, fresh: fresh };
          } catch (err) {
            console.warn("Failed to draw " + opts.kind + ":", err);
          }
          return res;
        }
        // Diagnostics only in the console; the page shows one neutral sentence.
        console.warn("Request failed:", opts.kind, res.status || (res.error && res.error.name) || "-", res.requestId || "-");
        if (typeof opts.onFail === "function") {
          try {
            opts.onFail({ painted: didPaint, status: res.status });
          } catch (_e) {
            /* failure display must never throw */
          }
        }
        return res;
      } finally {
        end(); // the badge stays up until the fresh value (or the failure sentence) is on screen
      }
    });
  }

  // prefetch(kind, key, url): warm the cache for another scope without drawing anything.
  function prefetch(kind, key, url) {
    if (get(kind, key) && Date.now() - get(kind, key).t < 20000) return Promise.resolve(null);
    return load(kind, key, url);
  }

  // Shared failure display: one neutral sentence in `el` unless something was already drawn (then keep the stale value).
  function showFailure(el, info, opts) {
    if (!el) return;
    if (info && info.painted) {
      el.setAttribute("data-refresh-failed", "true");
      return;
    }
    var o = opts || {};
    if (o.html) el.innerHTML = o.html;
    else el.textContent = FAILED_TEXT;
    el.setAttribute("data-load-state", "failed");
  }

  root.WarAlarmScopeCache = {
    FAILED_TEXT: FAILED_TEXT,
    BADGE_ID: BADGE_ID,
    get: get,
    set: set,
    load: load,
    swr: swr,
    prefetch: prefetch,
    showFailure: showFailure,
    marks: marks,
    _mem: mem,
    _inflight: inflight,
  };
})(typeof window !== "undefined" ? window : this);

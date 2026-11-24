/*
 * Display helpers shared with the server-side Jinja filters (T19 Step 2).
 * Behaviour MUST match src/war_alarm/web/display.py; tests/test_t19_display_noise_and_time.py runs both
 * implementations against the same fixtures (this file is also loadable from Node via module.exports).
 */
(function (root) {
  "use strict";

  var UNKNOWN = "미상";
  var EMPTY_TOKENS = { "": 1, none: 1, null: 1, nan: 1, undefined: 1 };
  var compiledRules = [];

  function displayValue(value, fallback) {
    var fb = fallback === undefined ? UNKNOWN : fallback;
    if (value === null || value === undefined) return fb;
    var text = String(value).trim();
    if (EMPTY_TOKENS[text.toLowerCase()]) return fb;
    return text;
  }

  // rules: [[pattern, replacement, requiredLiteral], ...] exported by the server (single source of truth).
  function setNoiseRules(rules) {
    compiledRules = (rules || []).map(function (r) {
      return [new RegExp(r[0], "g"), r[1], r[2]];
    });
  }

  function cleanDisplayText(value) {
    if (value === null || value === undefined) return "";
    var original = String(value);
    var text = original;
    for (var i = 0; i < compiledRules.length; i++) {
      var rule = compiledRules[i];
      if (rule[2] && original.indexOf(rule[2]) === -1) continue;
      rule[0].lastIndex = 0;
      text = text.replace(rule[0], rule[1]);
    }
    return text.trim();
  }

  function pad2(n) {
    return (n < 10 ? "0" : "") + n;
  }

  function parseTimestamp(value) {
    if (value === null || value === undefined) return null;
    if (value instanceof Date) return isNaN(value.getTime()) ? null : value;
    var text = String(value).trim();
    if (EMPTY_TOKENS[text.toLowerCase()]) return null;
    text = text.replace(" UTC", "Z").replace(/(\.\d{3})\d+/, "$1");
    if (/^\d{4}-\d{2}-\d{2}$/.test(text)) text += "T00:00:00";
    if (!/(Z|[+-]\d{2}:?\d{2})$/i.test(text)) text += "Z";
    var d = new Date(text);
    return isNaN(d.getTime()) ? null : d;
  }

  // "<relative> · MM/DD HH:MM KST" (YYYY/MM/DD when the year differs from now's KST year)
  function formatKst(value, nowMs) {
    var d = parseTimestamp(value);
    if (!d) return UNKNOWN;
    var now = nowMs === undefined ? Date.now() : nowMs;
    var seconds = (now - d.getTime()) / 1000;
    var relative;
    if (seconds < 60) relative = "방금 전";
    else if (seconds < 3600) relative = Math.floor(seconds / 60) + "분 전";
    else if (seconds < 86400) relative = Math.floor(seconds / 3600) + "시간 전";
    else relative = Math.floor(seconds / 86400) + "일 전";
    var k = new Date(d.getTime() + 9 * 3600 * 1000);
    var nowK = new Date(now + 9 * 3600 * 1000);
    var datePart = pad2(k.getUTCMonth() + 1) + "/" + pad2(k.getUTCDate());
    if (k.getUTCFullYear() !== nowK.getUTCFullYear()) datePart = k.getUTCFullYear() + "/" + datePart;
    return relative + " · " + datePart + " " + pad2(k.getUTCHours()) + ":" + pad2(k.getUTCMinutes()) + " KST";
  }

  var api = {
    UNKNOWN: UNKNOWN,
    displayValue: displayValue,
    setNoiseRules: setNoiseRules,
    cleanDisplayText: cleanDisplayText,
    formatKst: formatKst,
  };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    root.WarAlarmDisplay = api;
  }
})(typeof window !== "undefined" ? window : globalThis);

// WAR-ALARM loading-state fallback (T20 Step 4).
// A placeholder such as "수신 중..." must not stay forever: if an element marked `data-loading-placeholder` still shows its
// initial text after 10 s, say plainly that there is no data and put the likely cause in the tooltip.
(function () {
  "use strict";
  var TIMEOUT_MS = 10000;
  var DEFAULT_TEXT = "데이터 없음(키 미설정 또는 상류 장애)";

  document.addEventListener("DOMContentLoaded", function () {
    var nodes = document.querySelectorAll("[data-loading-placeholder]");
    var initial = [];
    for (var i = 0; i < nodes.length; i++) {
      initial.push((nodes[i].textContent || "").trim());
    }
    window.setTimeout(function () {
      for (var j = 0; j < nodes.length; j++) {
        var el = nodes[j];
        if ((el.textContent || "").trim() !== initial[j]) continue; // data arrived: leave it alone
        el.textContent = el.getAttribute("data-loading-short") || DEFAULT_TEXT;
        el.setAttribute("title", el.getAttribute("data-loading-cause") || DEFAULT_TEXT);
        el.setAttribute("data-loading-state", "empty");
      }
    }, TIMEOUT_MS);
  });
})();

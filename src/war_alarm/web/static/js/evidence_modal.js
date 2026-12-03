// WAR-ALARM "근거 보기" dialog (T28B Step 4).
//
// One accessible modal shared by the sensor/market cards and the tension chips:
//   * role="dialog", aria-modal="true", title wired through aria-labelledby;
//   * closes on Esc, on a click outside the panel and on the close button;
//   * focus moves into the dialog on open and returns to the opener on close
//     (the cards re-render every refresh, so the opener is re-found by its data-ev-open key);
//   * only one dialog exists at a time (opening another replaces the content);
//   * bottom sheet on narrow screens (CSS).
// `body` is HTML built by the caller's escaping renderer (evidenceBodyHtml); this file never
// interpolates raw strings into markup except through textContent.
(function () {
  "use strict";

  var root = null;
  var panel = null;
  var titleEl = null;
  var bodyEl = null;
  var closeBtn = null;
  var current = null; // {key, trigger}
  var previousOverflow = "";

  var FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  function build() {
    if (root) return;
    root = document.createElement("div");
    root.id = "ev-modal";
    root.className = "ev-modal";
    root.hidden = true;

    panel = document.createElement("div");
    panel.className = "ev-modal-panel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-labelledby", "ev-modal-title");
    panel.tabIndex = -1;

    var head = document.createElement("div");
    head.className = "ev-modal-head";
    titleEl = document.createElement("h2");
    titleEl.id = "ev-modal-title";
    titleEl.className = "ev-modal-title";
    closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "ev-modal-close";
    closeBtn.setAttribute("aria-label", "근거 창 닫기");
    closeBtn.textContent = "닫기 ✕";
    head.appendChild(titleEl);
    head.appendChild(closeBtn);

    bodyEl = document.createElement("div");
    bodyEl.className = "ev-modal-body";

    panel.appendChild(head);
    panel.appendChild(bodyEl);
    root.appendChild(panel);
    document.body.appendChild(root);

    closeBtn.addEventListener("click", function () { close(); });
    // A press that starts AND ends on the dimmed backdrop closes; a drag that ends outside a text selection does not.
    root.addEventListener("mousedown", function (e) { root._downOnBackdrop = e.target === root; });
    root.addEventListener("click", function (e) {
      if (e.target === root && root._downOnBackdrop !== false) close();
    });
    document.addEventListener("keydown", onKeydown, true);
  }

  function onKeydown(e) {
    if (!root || root.hidden) return;
    if (e.key === "Escape" || e.key === "Esc") {
      e.preventDefault();
      e.stopPropagation();
      close();
      return;
    }
    if (e.key !== "Tab") return;
    var items = Array.prototype.filter.call(panel.querySelectorAll(FOCUSABLE), function (el) {
      return el.offsetParent !== null || el === closeBtn;
    });
    if (!items.length) { e.preventDefault(); panel.focus(); return; }
    // Move focus ourselves (browsers differ on whether links are Tab stops, e.g. WebKit): a native Tab could leave the dialog.
    e.preventDefault();
    var idx = items.indexOf(document.activeElement);
    var next = e.shiftKey ? (idx <= 0 ? items.length - 1 : idx - 1) : (idx === items.length - 1 ? 0 : idx + 1);
    items[next].focus();
  }

  // open({key, title, html, trigger}) — `html` must already be escaped by the caller.
  function open(opts) {
    build();
    var wasOpen = !root.hidden;
    titleEl.textContent = opts.title || "근거";
    bodyEl.innerHTML = opts.html || "";
    current = { key: opts.key || "", trigger: wasOpen && current ? current.trigger : (opts.trigger || document.activeElement) };
    if (opts.trigger && wasOpen) current.trigger = opts.trigger;
    if (!wasOpen) {
      previousOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
      root.hidden = false;
    }
    bodyEl.scrollTop = 0;
    closeBtn.focus();
  }

  // Refresh the content of the open dialog for `key` (periodic data refresh) without stealing focus.
  function update(key, title, html) {
    if (!root || root.hidden || !current || current.key !== key) return;
    titleEl.textContent = title || titleEl.textContent;
    bodyEl.innerHTML = html || "";
  }

  function close() {
    if (!root || root.hidden) return;
    root.hidden = true;
    document.body.style.overflow = previousOverflow;
    var trigger = current && current.trigger;
    var key = current && current.key;
    current = null;
    // The opener may have been re-rendered while the dialog was open: find its successor by key.
    if (!(trigger && trigger.isConnected) && key) {
      var sel = '[data-ev-open="' + String(key).replace(/"/g, '\\"') + '"], [data-tension-ev="' + String(key).replace(/^tension:/, "").replace(/"/g, '\\"') + '"]';
      try { trigger = document.querySelector(sel); } catch (_e) { trigger = null; }
    }
    if (trigger && typeof trigger.focus === "function") trigger.focus();
  }

  function isOpen() { return !!root && !root.hidden; }
  function currentKey() { return current ? current.key : null; }

  window.WarAlarmEvidenceModal = { open: open, update: update, close: close, isOpen: isOpen, currentKey: currentKey };
})();

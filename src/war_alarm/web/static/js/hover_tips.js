/* Instant hover / focus / tap tooltip for any element with a data-tip attribute (T21).
 * Native `title` tooltips wait about a second, never show on touch, and are skipped inside SVG in some browsers.
 * Text may contain "\n" for line breaks. Works for HTML and SVG elements alike (event delegation).
 */
(function () {
  "use strict";
  var tip = document.createElement("div");
  tip.className = "hover-tip";
  tip.setAttribute("role", "tooltip");
  tip.hidden = true;
  document.body.appendChild(tip);
  var current = null;
  var hideTimer = null;

  function place(x, y) {
    var w = tip.offsetWidth;
    var h = tip.offsetHeight;
    var left = Math.min(Math.max(8, x + 12), window.innerWidth - w - 8);
    var top = y - h - 14;
    if (top < 8) top = y + 18;
    tip.style.left = left + "px";
    tip.style.top = top + "px";
  }

  function show(el, x, y) {
    var text = el.getAttribute("data-tip");
    if (!text) return;
    current = el;
    tip.textContent = text;
    tip.hidden = false;
    place(x, y);
  }

  function hide() {
    current = null;
    tip.hidden = true;
  }

  function target(ev) {
    var node = ev.target;
    return node && node.closest ? node.closest("[data-tip]") : null;
  }

  document.addEventListener("mouseover", function (ev) {
    var el = target(ev);
    if (el) show(el, ev.clientX, ev.clientY);
  });
  document.addEventListener("mousemove", function (ev) {
    var el = target(ev);
    if (!el) { if (current) hide(); return; }
    if (el !== current) show(el, ev.clientX, ev.clientY);
    else place(ev.clientX, ev.clientY);
  });
  document.addEventListener("mouseout", function (ev) {
    if (current && !ev.relatedTarget) hide();
  });
  document.addEventListener("focusin", function (ev) {
    var el = target(ev);
    if (!el) return;
    var r = el.getBoundingClientRect();
    show(el, r.left + r.width / 2, r.top);
  });
  document.addEventListener("focusout", hide);
  document.addEventListener("touchstart", function (ev) {
    var el = target(ev);
    if (!el) { hide(); return; }
    var t = ev.touches[0];
    show(el, t.clientX, t.clientY);
    clearTimeout(hideTimer);
    hideTimer = setTimeout(hide, 2800);
  }, { passive: true });
  document.addEventListener("keydown", function (ev) { if (ev.key === "Escape") hide(); });
  window.addEventListener("scroll", hide, { passive: true });
})();

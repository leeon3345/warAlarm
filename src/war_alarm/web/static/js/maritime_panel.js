/* 해상 동향 panel (T21 Step 3). Reads /api/v1/analysis/maritime and draws four cards as inline SVG (no chart library, no CDN).
 *
 * Wording rule: describe what changed and what moved in the same period; never claim why.
 * A collection gap is drawn as an empty hatched span, never as zero.
 */
(function () {
  "use strict";
  var panel = document.getElementById("maritime-trend-panel");
  if (!panel) return;

  var W = 320;
  var PAD_L = 4;
  var PAD_R = 4;
  var state = { window: "7d", loaded: false, loading: false, data: null };

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmt(value, digits) {
    if (value == null) return "–";
    var n = Number(value);
    if (!isFinite(n)) return "–";
    return n.toLocaleString("ko-KR", { maximumFractionDigits: digits == null ? 1 : digits });
  }

  function pct(value) {
    return value == null ? "–" : (Number(value) * 100).toFixed(1) + "%";
  }

  function chipHtml(chip) {
    var c = chip || { kind: "insufficient", text: "표본 부족" };
    return '<span class="mt-chip mt-chip-' + esc(c.kind) + '">' + esc(c.text) + "</span>";
  }

  function scaleY(values, h, padTop, padBottom, minZero) {
    var present = values.filter(function (v) { return v != null; });
    var lo = minZero ? 0 : Math.min.apply(null, present.concat([0]));
    var hi = Math.max.apply(null, present.concat([minZero ? 0 : 1e-9]));
    if (!present.length) { lo = 0; hi = 1; }
    if (hi === lo) hi = lo + 1;
    return function (v) { return h - padBottom - ((v - lo) / (hi - lo)) * (h - padTop - padBottom); };
  }

  function xTime(ms, t0, t1) {
    if (t1 <= t0) return PAD_L;
    return PAD_L + ((ms - t0) / (t1 - t0)) * (W - PAD_L - PAD_R);
  }

  function dayStartMs(iso) { return Date.parse(iso + "T00:00:00+09:00"); }

  function eventMarkers(events, t0, t1, h) {
    return (events || []).map(function (ev) {
      var ms = Date.parse(ev.time);
      if (!isFinite(ms) || ms < t0 || ms > t1) return "";
      var x = xTime(ms, t0, t1).toFixed(1);
      var label = "#" + ev.id + " " + ev.title;
      return (
        '<a class="mt-event" href="/incidents/' + esc(ev.id) + '" aria-label="' + esc(label) + '" data-tip="' + esc("사건 " + label + "\n" + fmtAxis(ms, true) + " · 클릭하면 상세") + '">' +
        '<rect x="' + (x - 6) + '" y="0" width="12" height="' + h + '" fill="transparent"></rect>' +
        '<line x1="' + x + '" x2="' + x + '" y1="0" y2="' + h + '" stroke-dasharray="3 3"></line></a>'
      );
    }).join("");
  }

  /* Hatched spans where a bucket has no valid sample: shown as empty, not as zero. */
  function gapSpans(series, t0, t1, h) {
    var out = [];
    for (var i = 0; i < series.length; i++) {
      if (!series[i].gap) continue;
      var start = Date.parse(series[i].t);
      var end = i + 1 < series.length ? Date.parse(series[i + 1].t) : t1;
      var x0 = xTime(start, t0, t1);
      var x1 = xTime(end, t0, t1);
      out.push('<rect class="mt-gap" x="' + x0.toFixed(1) + '" y="0" width="' + Math.max(0.6, x1 - x0).toFixed(1) + '" height="' + h + '"></rect>');
    }
    return out.join("");
  }

  function linePath(series, t0, t1, y, key) {
    var d = "";
    var pen = false;
    for (var i = 0; i < series.length; i++) {
      var v = series[i][key == null ? "v" : key];
      if (v == null) { pen = false; continue; }
      var x = xTime(Date.parse(series[i].t || series[i].date), t0, t1);
      d += (pen ? "L" : "M") + x.toFixed(1) + " " + y(v).toFixed(1);
      pen = true;
    }
    return d;
  }

  function baselineLine(baseline, y) {
    if (baseline == null) return "";
    var yy = y(baseline).toFixed(1);
    return '<line class="mt-baseline" x1="' + PAD_L + '" x2="' + (W - PAD_R) + '" y1="' + yy + '" y2="' + yy + '" stroke-dasharray="4 3"></line>';
  }

  function svgWrap(h, inner, label) {
    return '<svg class="mt-chart" viewBox="0 0 ' + W + " " + h + '" preserveAspectRatio="none" role="img" aria-label="' + esc(label) + '">' + inner + "</svg>";
  }

  /* Rough date labels under a chart (KST). Short spans also show the hour. */
  function fmtAxis(ms, withHour) {
    var parts = {};
    new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", hourCycle: "h23" })
      .formatToParts(new Date(ms)).forEach(function (p) { parts[p.type] = p.value; });
    return parts.month + "/" + parts.day + (withHour ? " " + parts.hour + "시" : "");
  }

  function axisHtml(t0, t1) {
    var withHour = t1 - t0 <= 4 * 86400000;
    var mid = t0 + (t1 - t0) / 2;
    return '<div class="mt-axis" aria-hidden="true"><span>' + esc(fmtAxis(t0, withHour)) + "</span><span>" + esc(fmtAxis(mid, withHour)) + "</span><span>" + esc(fmtAxis(t1, withHour)) + "</span></div>";
  }

  function emptyChart(text) { return '<div class="mt-empty">' + esc(text) + "</div>"; }

  /* ① / ② daily GFW cards: bars + moving average, faded delay zone */
  function dailyChart(card, events, opts) {
    var days = card.series || [];
    var hasData = days.some(function (d) { return d.v != null; });
    if (!hasData) return emptyChart(card.reason || "표본 부족");
    var h = 92;
    var t0 = dayStartMs(days[0].date);
    var t1 = dayStartMs(days[days.length - 1].date) + 86400000;
    var y = scaleY(days.map(function (d) { return d.v; }), h, 6, 4, true);
    var colW = (W - PAD_L - PAD_R) / days.length;
    var barW = Math.max(2, colW * 0.62);
    var unit = opts.unit || "";
    function val(x) { return opts.pctValue ? pct(x) : fmt(x, 0) + unit; }
    var bars = days.map(function (d) {
      var cx = xTime(dayStartMs(d.date) + 43200000, t0, t1);
      var tip = d.date + "\n" + (d.v == null ? "값 없음" : val(d.v)) + (d.ma != null ? "\n7일 평균 " + val(d.ma) : "") + (d.lagged ? "\nGFW 지연 구간(자료 미확정)" : "");
      var bar = "";
      if (d.v != null) {
        var top = y(d.v);
        bar = '<rect class="mt-bar' + (d.lagged ? " is-lagged" : "") + '" x="' + (cx - barW / 2).toFixed(1) + '" y="' + top.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + (h - 4 - top).toFixed(1) + '"></rect>';
      }
      return bar + '<rect class="mt-hit" x="' + (cx - colW / 2).toFixed(1) + '" y="0" width="' + colW.toFixed(1) + '" height="' + h + '" data-tip="' + esc(tip) + '"></rect>';
    }).join("");
    var ma = days.map(function (d) { return { t: d.date + "T12:00:00+09:00", v: d.ma }; });
    var inner = baselineLine(card.baseline, y) +
      '<path class="mt-ma" d="' + linePath(ma, t0, t1, y) + '"></path>' + bars + eventMarkers(events, t0, t1, h);
    return svgWrap(h, inner, card.label + " 일별 추이") + axisHtml(t0, t1 - 86400000 + 43200000);
  }

  /* ③ / ④ snapshot-based line with hatched gaps */
  function lineChart(card, events, h, cls, unit) {
    var series = card.series || [];
    if (!series.some(function (p) { return p.v != null; })) return emptyChart(card.status === "gap" ? "수집 공백" : (card.reason || "표본 부족"));
    var t0 = Date.parse(series[0].t);
    var step = series.length > 1 ? Date.parse(series[1].t) - t0 : 3600000;
    var t1 = Date.parse(series[series.length - 1].t) + step;
    var y = scaleY(series.map(function (p) { return p.v; }), h, 5, 4, true);
    var parts = segmentPaths(series, t0, t1, y, cls || "");
    var hits = series.map(function (p, i) {
      var start = Date.parse(p.t);
      var end = i + 1 < series.length ? Date.parse(series[i + 1].t) : t1;
      var x0 = xTime(start, t0, t1);
      var x1 = xTime(end, t0, t1);
      var tip = fmtAxis(start, true) + " ~ " + fmtAxis(end, true) + "\n" + (p.v == null ? "수집 공백(측정값 없음)" : fmt(p.v, 0) + (unit || ""));
      return '<rect class="mt-hit" x="' + x0.toFixed(1) + '" y="0" width="' + Math.max(1, x1 - x0).toFixed(1) + '" height="' + h + '" data-tip="' + esc(tip) + '"></rect>';
    }).join("");
    var inner = gapSpans(series, t0, t1, h) + baselineLine(card.baseline, y) +
      '<path class="mt-line is-bridge ' + (cls || "") + '" d="' + parts.bridge + '" stroke-dasharray="3 3"></path>' +
      '<path class="mt-line ' + (cls || "") + '" d="' + parts.solid + '"></path>' + parts.dots + hits + eventMarkers(events, t0, t1, h);
    return svgWrap(h, inner, card.label + " 추이") + axisHtml(t0, t1);
  }

  /* Valid neighbours are joined by a solid line; a jump across empty buckets is drawn dashed, so the series reads as
     continuous without pretending the gap was measured. A lone valid bucket is a dot. */
  function segmentPaths(series, t0, t1, y, cls) {
    var solid = "";
    var bridge = "";
    var dots = "";
    var prev = null;
    var prevIdx = -2;
    for (var i = 0; i < series.length; i++) {
      var v = series[i].v;
      if (v == null) continue;
      var x = xTime(Date.parse(series[i].t), t0, t1);
      var yy = y(v);
      var next = i + 1 < series.length && series[i + 1].v != null;
      if (prev) {
        var seg = "M" + prev.x.toFixed(1) + " " + prev.y.toFixed(1) + "L" + x.toFixed(1) + " " + yy.toFixed(1);
        if (i - prevIdx === 1) solid += seg; else bridge += seg;
      }
      if (!prev && !next || (prev && i - prevIdx > 1 && !next)) dots += '<circle class="mt-dot ' + cls + '" cx="' + x.toFixed(1) + '" cy="' + yy.toFixed(1) + '" r="1.8"></circle>';
      prev = { x: x, y: yy };
      prevIdx = i;
    }
    return { solid: solid, bridge: bridge, dots: dots };
  }

  function brentChart(points) {
    if (!points || points.length < 2) return emptyChart("유가 시계열 없음");
    var h = 34;
    var t0 = dayStartMs(points[0].date);
    var t1 = dayStartMs(points[points.length - 1].date) + 86400000;
    var y = scaleY(points.map(function (p) { return p.pct; }), h, 4, 4, false);
    var series = points.map(function (p) { return { t: p.date + "T12:00:00+09:00", v: p.pct }; });
    var zero = y(0).toFixed(1);
    var colW = (W - PAD_L - PAD_R) / points.length;
    var hits = points.map(function (p) {
      var cx = xTime(dayStartMs(p.date) + 43200000, t0, t1);
      var tip = p.date + "\n브렌트유 " + (p.pct >= 0 ? "+" : "") + p.pct.toFixed(1) + "% (첫날 대비)";
      return '<rect class="mt-hit" x="' + (cx - colW / 2).toFixed(1) + '" y="0" width="' + colW.toFixed(1) + '" height="' + h + '" data-tip="' + esc(tip) + '"></rect>';
    }).join("");
    return svgWrap(h, '<line class="mt-baseline" x1="' + PAD_L + '" x2="' + (W - PAD_R) + '" y1="' + zero + '" y2="' + zero + '" stroke-dasharray="2 3"></line><path class="mt-line is-brent" d="' + linePath(series, t0, t1, y) + '"></path>' + hits, "브렌트유 변화율") + axisHtml(t0, t1 - 43200000);
  }

  function valueLine(card, unitText, extra) {
    if (card.status !== "ok" && card.current == null) {
      return '<div class="mt-value mt-muted">' + esc(card.status === "gap" ? "수집 공백" : "표본 부족") + "</div>";
    }
    var ratio = card.status === "ok" && card.ratio != null ? " · 평시 " + fmt(card.baseline, 1) + unitText + " 대비 " + fmt(card.ratio, 1) + "×" : "";
    var z = card.status === "ok" && card.robust_z != null ? " · z " + fmt(card.robust_z, 1) : "";
    return '<div class="mt-value">' + esc(extra || fmt(card.current, 1) + unitText) + '<span class="mt-sub">' + esc(ratio + z) + "</span></div>";
  }

  function footnote(card) {
    var parts = [];
    var missing = card.extra && card.extra.display_days ? (card.series || []).filter(function (x) { return x.v == null; }).length : 0;
    if (missing) parts.push("값 없는 날 " + missing + "일(관측 없음 또는 SAR 탐지 5건 미만)은 막대를 그리지 않음");
    if (card.extra && card.extra.baseline_days) parts.push("기준선은 최근 " + card.extra.baseline_days + "일 전체 기준(지연 구간 제외)");
    if (card.reason && card.status !== "ok") parts.push(card.reason);
    else parts.push("유효 표본 " + card.valid_samples + (card.required_samples ? " / 최소 " + card.required_samples : ""));
    return '<div class="mt-foot">' + esc(parts.join(" · ")) + "</div>";
  }

  function cardShell(id, title, chip, definition, body) {
    return (
      '<article class="mt-card" id="' + id + '" aria-label="' + esc(title) + '">' +
      '<header class="mt-card-head"><h3 class="mt-card-title">' + esc(title) +
      ' <button type="button" class="mt-info" aria-expanded="false" aria-controls="' + id + '-def" aria-label="' + esc(title) + ' 정의 보기">ⓘ</button></h3>' + chipHtml(chip) + "</header>" +
      '<div class="mt-def" id="' + id + '-def" role="note" hidden>' + esc(definition) + "</div>" +
      body + "</article>"
    );
  }

  /* ⓘ opens the definition inline (works on touch and keyboard, unlike a native title tooltip). */
  document.getElementById("mt-grid").addEventListener("click", function (ev) {
    var btn = ev.target.closest ? ev.target.closest(".mt-info") : null;
    if (!btn) return;
    var box = document.getElementById(btn.getAttribute("aria-controls"));
    if (!box) return;
    var open = box.hidden;
    box.hidden = !open;
    btn.setAttribute("aria-expanded", open ? "true" : "false");
  });

  function gfwDays(card) {
    return (card.extra && card.extra.display_days) || 30;
  }

  function vesselsCard(v, ev, id, title, prefix) {
    var colls = (v.extra && v.extra.collection_by_day) || [];
    var bars = colls.map(function (c) {
      var hgt = c.rate == null ? 0 : Math.max(2, Math.round(c.rate * 26));
      return '<span class="mt-cov-bar' + (c.rate == null ? " is-none" : "") + '" style="height:' + (c.rate == null ? 2 : hgt) + 'px" tabindex="0" data-tip="' + esc(c.date + "\n" + (c.rate == null ? "스냅샷 없음" : "수집률 " + Math.round(c.rate * 100) + "% (" + c.snapshots + "건 중 공백 " + Math.round(c.snapshots * (1 - c.rate)) + "건)")) + '"></span>';
    }).join("");
    var w = (v.extra && v.extra.warships) || {};
    return cardShell(id, title, v.chip, v.definition,
      valueLine(v, "척", prefix + fmt(v.current, 0) + "척") + lineChart(v, ev, 70, "is-coastal", "척") +
      '<div class="mt-cov-row"><span class="mt-sub">일별 수집률</span><span class="mt-cov-bars">' + bars + "</span></div>" +
      '<div class="mt-ref" tabindex="0" data-tip="' + esc(w.note || "") + '">참고용 · AIS 군함 ' + esc(w.latest == null ? "–" : fmt(w.latest, 0) + "척") + " (대부분 AIS를 꺼서 실제 수가 아님)</div>" + footnote(v));
  }

  function koreaCards(m, ev) {
    var f = m.fishing;
    var d = m.dark_ratio;
    var t = m.tankers;
    var v = m.vessels;
    var html = "";

    html += cardShell("mt-card-fishing", "서해 중국어선 조업시간 (최근 " + gfwDays(f) + "일)", f.chip, f.definition,
      valueLine(f, " 시간/일") + dailyChart(f, ev, { unit: " 시간" }) +
      (f.series.some(function (x) { return x.v != null; }) ? '<div class="mt-legend"><span class="lg-bar">일별 조업시간</span><span class="lg-ma">7일 이동평균</span><span class="lg-base">30일 중앙값</span><span class="lg-lag">흐림 = GFW 지연 구간(최근 4일)</span></div>' : "") + footnote(f));

    html += cardShell("mt-card-dark", "다크 선박 비율 (SAR, 최근 " + gfwDays(d) + "일)", d.chip, d.definition,
      (d.status !== "ok" && d.current == null ? valueLine(d, "") : '<div class="mt-value">' + esc(pct(d.current)) + '<span class="mt-sub">' + esc(d.ratio != null ? " · 평시 " + pct(d.baseline) + " 대비 " + fmt(d.ratio, 1) + "×" : "") + "</span></div>") +
      dailyChart(d, ev, { pctValue: true }) + footnote(d));

    var tankBody =
      valueLine(t.korea, "척", "한국 주변 " + fmt(t.korea.current, 0) + "척") +
      lineChart(t.korea, ev, 40, "is-korea", "척") +
      '<div class="mt-mini-head">' + chipHtml(t.global.chip) + '<span class="mt-sub">글로벌 요충지 ' + esc(t.global.current == null ? "–" : fmt(t.global.current, 0) + "척") + (t.global.status === "ok" && t.global.ratio != null ? " · " + fmt(t.global.ratio, 1) + "×" : "") + "</span></div>" +
      lineChart(t.global, ev, 40, "is-global", "척") +
      '<div class="mt-mini-head"><span class="mt-sub">브렌트유 변화율 ' + (t.brent.length ? esc((t.brent[t.brent.length - 1].pct >= 0 ? "+" : "") + t.brent[t.brent.length - 1].pct.toFixed(1)) + "%" : "–") + " (같은 기간 함께 표시, 상관 미계산)</span></div>" +
      brentChart(t.brent) + footnote(t.korea);
    html += cardShell("mt-card-tankers", "유조선 통항과 유가", t.korea.chip, t.definition, tankBody);

    html += vesselsCard(v, ev, "mt-card-vessels", "연안 선박 수 변화 + 수집률", "연안 AIS ");

    return html;
  }

  /* Global scope: its own set of cards (chokepoints, GFW vessel presence there, tankers, AIS reception). */
  function globalCards(m, ev) {
    var act = m.activity;
    var cp = m.chokepoints;
    var t = m.tankers;
    var v = m.vessels;
    var html = "";

    html += cardShell("mt-card-activity", "요충지 해역 선박 활동량 (최근 " + gfwDays(act) + "일)", act.chip, act.definition,
      valueLine(act, " 시간/일") + dailyChart(act, ev, { unit: " 시간" }) +
      (act.series.some(function (x) { return x.v != null; }) ? '<div class="mt-legend"><span class="lg-bar">일별 선박 출현 시간</span><span class="lg-ma">7일 이동평균</span><span class="lg-base">30일 중앙값</span><span class="lg-lag">흐림 = GFW 지연 구간(최근 4일)</span></div>' : "") + footnote(act));

    var items = (cp.extra && cp.extra.items) || [];
    var maxNow = Math.max(1, Math.max.apply(null, items.map(function (i) { return i.tankers_now || 0; })));
    var haveNow = items.some(function (i) { return i.tankers_now != null; });
    var rows = items.map(function (i) {
      var now = i.tankers_now;
      var width = now == null ? 0 : Math.max(now > 0 ? 3 : 0, Math.round((now / maxNow) * 100));
      var ratio = i.status === "ok" && i.ratio != null ? " · " + fmt(i.ratio, 1) + "×" : "";
      var tip = i.name + "\n" + (now == null ? "현재 수신 값 없음" : "현재 유조선 " + now + "척 / 수신 선박 " + i.vessels_now + "척") + (i.status === "ok" ? "\n평시 " + fmt(i.baseline, 1) + "척 대비 " + fmt(i.ratio, 1) + "×" : "\n평시 대비: " + (i.reason || "표본 부족"));
      return '<div class="mt-rank-row" tabindex="0" data-tip="' + esc(tip) + '"><span class="mt-rank-name">' + esc(i.name) + '</span><span class="mt-rank-track"><span class="mt-rank-fill" style="width:' + width + '%"></span></span><span class="mt-rank-val">' + (now == null ? "–" : esc(now + "척")) + '<span class="mt-sub">' + esc(ratio) + "</span></span></div>";
    }).join("");
    html += cardShell("mt-card-chokepoints", "요충지별 유조선 현황", cp.chip, cp.definition,
      (haveNow ? '<div class="mt-rank-list">' + rows + "</div>" : emptyChart("AIS 수신 대기 중(요충지 선박 목록 없음)")) + footnote(cp));

    var tankBody =
      valueLine(t.global, "척", "요충지 유조선 " + fmt(t.global.current, 0) + "척") +
      lineChart(t.global, ev, 70, "is-global", "척") +
      '<div class="mt-mini-head"><span class="mt-sub">브렌트유 변화율 ' + (t.brent.length ? esc((t.brent[t.brent.length - 1].pct >= 0 ? "+" : "") + t.brent[t.brent.length - 1].pct.toFixed(1)) + "%" : "–") + " (같은 기간 함께 표시, 상관 미계산)</span></div>" +
      brentChart(t.brent) + footnote(t.global);
    html += cardShell("mt-card-tankers", "유조선 통항과 유가", t.global.chip, t.definition, tankBody);

    html += vesselsCard(v, ev, "mt-card-vessels", "요충지 AIS 수신 선박 + 수집률", "AIS 수신 ");
    return html;
  }

  function render(data) {
    var m = data.metrics;
    var ev = data.events || [];
    var cov = data.coverage || {};
    var covEl = document.getElementById("mt-coverage");
    if (covEl) {
      covEl.textContent = cov.rate == null ? "수집률 –" : "최근 " + (cov.window_days || 7) + "일 수집률 " + Math.round(cov.rate * 100) + "% (공백 " + cov.gap_snapshots + "/" + cov.snapshots + ")";
      covEl.className = "mt-chip mt-chip-" + (cov.rate != null && cov.rate < 0.8 ? "notable" : "normal");
    }

    var html = data.scope === "global" ? globalCards(m, ev) : koreaCards(m, ev);
    var sub = document.getElementById("mt-subtitle");
    if (sub) sub.textContent = data.scope === "global" ? "· 글로벌 해상 요충지 · 평시 대비 변화" : "· 한반도 연안·서해 · 평시 대비 변화";
    var v = m.vessels;
    document.getElementById("mt-grid").innerHTML = html;
    var startNote = document.getElementById("mt-start-note");
    if (startNote) {
      var ds = v.extra && v.extra.data_start;
      var ws = v.extra && v.extra.window_start;
      var trimmed = ds && ws && Date.parse(ds) - Date.parse(ws) > 86400000;
      startNote.textContent = trimmed
        ? "수집은 " + new Date(ds).toLocaleDateString("ko-KR", { month: "numeric", day: "numeric" }) + "부터 시작되어 그 이후 구간만 그렸습니다. 그 이전은 공백이 아니라 아직 수집하지 않은 기간입니다."
        : "";
    }
    var evNote = document.getElementById("mt-events-note");
    if (evNote) {
      evNote.textContent = ev.length ? "점선 = 같은 기간 해역 관련 사건 " + ev.length + "건 (클릭하면 사건 상세)" : "같은 기간 해역 관련 사건 없음";
    }
  }

  function showError(message) {
    document.getElementById("mt-grid").innerHTML = '<div class="mt-empty" role="status">' + esc(message) + "</div>";
  }

  function load() {
    if (state.loading) return;
    state.loading = true;
    var scope = panel.dataset.scope === "global" ? "global" : "korea_impact";
    var grid = document.getElementById("mt-grid");
    grid.setAttribute("aria-busy", "true");
    fetch("/api/v1/analysis/maritime?window=" + state.window + "&scope=" + scope, { headers: { Accept: "application/json" } })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) { state.data = data; state.loaded = true; render(data); })
      .catch(function () { showError("해상 동향을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."); })
      .then(function () { state.loading = false; grid.removeAttribute("aria-busy"); });
  }

  Array.prototype.forEach.call(panel.querySelectorAll("[data-mt-window]"), function (btn) {
    btn.addEventListener("click", function () {
      state.window = btn.dataset.mtWindow;
      Array.prototype.forEach.call(panel.querySelectorAll("[data-mt-window]"), function (b) {
        var on = b === btn;
        b.classList.toggle("is-active", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      });
      state.loaded = false;
      load();
    });
  });

  /* Load lazily: the analysis tab is hidden at page load, and the endpoint may call GFW (cached). */
  var tabPanel = document.getElementById("tabpanel-analysis");
  function maybeLoad() {
    if (tabPanel && !tabPanel.hidden && !state.loaded && !state.loading) load();
  }
  if (tabPanel) {
    new MutationObserver(maybeLoad).observe(tabPanel, { attributes: true, attributeFilter: ["hidden"] });
    maybeLoad();
  }
})();

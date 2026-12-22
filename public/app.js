// Retirement page: stacked-area balance chart with crosshair tooltip, plus confirm prompts.
(function () {
  "use strict";

  // Confirm prompts for destructive forms (no inline scripts: CSP is 'self' only).
  document.querySelectorAll("form[data-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (!window.confirm(f.getAttribute("data-confirm"))) e.preventDefault();
    });
  });

  // Count the hero total up from ~80% on load.
  var big = document.querySelector(".hero .big[data-count]");
  if (big && !(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches)) {
    var target = +big.dataset.count, start = target * 0.8, t0 = null, fmt = function (c) {
      var a = Math.abs(c) / 100;
      return (c < 0 ? "-" : "") + "$" + a.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    };
    big.setAttribute("aria-label", fmt(target));
    var step = function (ts) {
      if (t0 === null) t0 = ts;
      var p = Math.min(1, (ts - t0) / 900), e = 1 - Math.pow(1 - p, 3);
      big.textContent = fmt(Math.round(start + (target - start) * e));
      if (p < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  var el = document.getElementById("chart");
  if (!el) return;
  var NS = "http://www.w3.org/2000/svg";
  var legend = document.getElementById("legend");
  var url = el.dataset.account ? "/api/series?account=" + encodeURIComponent(el.dataset.account)
                               : "/api/series?view=" + encodeURIComponent(el.dataset.view || "combined");
  var data = null, rangeDays = 365;

  function money(c, short) {
    if (c === null || c === undefined) return "—";
    var v = c / 100, a = Math.abs(v), s = v < 0 ? "-" : "";
    if (short) {
      if (a >= 1e6) return s + "$" + (a / 1e6).toFixed(a >= 1e7 ? 0 : 1) + "M";
      if (a >= 1e3) return s + "$" + Math.round(a / 1e3) + "k";
      return s + "$" + Math.round(a);
    }
    return s + "$" + a.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function parseD(s) { var p = s.split("-"); return new Date(+p[0], +p[1] - 1, +p[2]); }
  function fmtD(s, withYear) {
    return parseD(s).toLocaleDateString("en-US", withYear === false ? { month: "short", year: "2-digit" }
                                                                    : { month: "short", day: "numeric", year: "numeric" });
  }
  function mk(tag, attrs, parent) {
    var n = document.createElementNS(NS, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }
  function niceStep(max) {
    var raw = max / 4, mag = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / mag;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * mag;
  }

  function draw() {
    el.innerHTML = "";
    var W = el.clientWidth, H = el.clientHeight;
    var svg = mk("svg", { viewBox: "0 0 " + W + " " + H, "aria-hidden": "true" }, el);
    var dates = data.dates, accts = data.accounts;
    var i0 = 0;
    if (rangeDays > 0 && dates.length) {
      var cut = new Date(); cut.setDate(cut.getDate() - rangeDays);
      while (i0 < dates.length - 1 && parseD(dates[i0]) < cut) i0++;
      if (i0 > 0) i0--; // keep one point before the window so the line enters from the left edge
    }
    var D = dates.slice(i0);
    if (!D.length) {
      var t = mk("text", { x: W / 2, y: H / 2, "text-anchor": "middle", "class": "empty-msg" }, svg);
      t.textContent = "No balances yet";
      return;
    }
    // stacked values (cents); null = account had no balance yet -> contributes 0
    var stacks = [], tops = D.map(function () { return 0; });
    // Oldest history at the bottom: a newly added account stacks on top, so its first balance
    // shows as its own band instead of making the account below it look like it jumped.
    function firstIdx(a) { for (var q = 0; q < a.values.length; q++) if (a.values[q] !== null) return q; return 1e9; }
    accts.slice().sort(function (a, b) { return firstIdx(a) - firstIdx(b) || a.id - b.id; }).forEach(function (a) {
      var vals = a.values.slice(i0), lo = tops.slice(), hi = [];
      for (var j = 0; j < D.length; j++) { hi[j] = lo[j] + (vals[j] || 0); tops[j] = hi[j]; }
      stacks.push({ a: a, lo: lo, hi: hi, vals: vals });
    });
    var maxV = Math.max.apply(null, tops.concat([1]));
    var step = niceStep(maxV), yMax = Math.ceil(maxV / step) * step;
    var padL = 52, padR = 10, padT = 8, padB = 24, iw = W - padL - padR, ih = H - padT - padB;
    var t0 = parseD(D[0]).getTime(), t1 = parseD(D[D.length - 1]).getTime();
    var single = t1 === t0;
    // the latest balance holds "until now": leave a short run after the last date so a brand-new
    // account (one point) still shows as a band
    var tEnd = t1 + Math.max((t1 - t0) * 0.05, 86400000), xEnd = padL + iw;
    function x(j) { return single ? padL + iw / 2 : padL + (parseD(D[j]).getTime() - t0) / (tEnd - t0) * iw; }
    function y(v) { return padT + ih - v / yMax * ih; }

    for (var g = 0; g <= yMax + 1; g += step) {
      mk("line", { x1: padL, x2: W - padR, y1: y(g), y2: y(g), "class": "gridline" }, svg);
      var lab = mk("text", { x: padL - 8, y: y(g) + 4, "text-anchor": "end", "class": "axis" }, svg);
      lab.textContent = money(g, true);
    }
    var nTicks = Math.min(5, Math.max(2, Math.floor(iw / 90)));
    if (!single) {
      for (var k = 0; k < nTicks; k++) {
        var tt = k === nTicks - 1 ? t1 : t0 + (tEnd - t0) * k / (nTicks - 1), dd = new Date(tt);
        var tl = mk("text", { x: padL + iw * k / (nTicks - 1), y: H - 6, "text-anchor": k === 0 ? "start" : k === nTicks - 1 ? "end" : "middle", "class": "axis" }, svg);
        tl.textContent = dd.toLocaleDateString("en-US", { month: "short", year: "2-digit" });
      }
    } else {
      var sl = mk("text", { x: x(0), y: H - 6, "text-anchor": "middle", "class": "axis" }, svg);
      sl.textContent = fmtD(D[0]);
    }

    var defs = mk("defs", {}, svg);
    stacks.forEach(function (s, si) {
      var color = "var(--s" + s.a.slot + ")";
      if (single) {
        mk("rect", { x: x(0) - 14, width: 28, y: y(s.hi[0]), height: Math.max(0, y(s.lo[0]) - y(s.hi[0]) - 2), rx: 4, fill: color }, svg);
        return;
      }
      var gid = "g" + s.a.id;
      var grad = mk("linearGradient", { id: gid, x1: 0, y1: 0, x2: 0, y2: 1 }, defs);
      mk("stop", { offset: "0%", "stop-color": color, "stop-opacity": si === stacks.length - 1 ? 0.5 : 0.38 }, grad);
      mk("stop", { offset: "100%", "stop-color": color, "stop-opacity": 0.08 }, grad);
      // start where this account first has a balance; nothing at all -> draw nothing
      var first = 0;
      while (first < D.length && (s.vals[first] === null || s.vals[first] === undefined)) first++;
      if (first >= D.length) return;
      // Step-after: a balance holds until the next one, so draw flat then jump (no diagonal wedges
      // when an account first appears or a quarterly statement arrives).
      var last = D.length - 1, top = "M" + x(first).toFixed(1) + "," + y(s.hi[first]).toFixed(1), bot = "";
      for (var j = first + 1; j <= last; j++) top += "H" + x(j).toFixed(1) + "V" + y(s.hi[j]).toFixed(1);
      top += "H" + xEnd.toFixed(1);
      bot = "L" + xEnd.toFixed(1) + "," + y(s.lo[last]).toFixed(1) + "H" + x(last).toFixed(1);
      for (var j2 = last; j2 > first; j2--) bot += "V" + y(s.lo[j2 - 1]).toFixed(1) + "H" + x(j2 - 1).toFixed(1);
      mk("path", { d: top + bot + "Z", fill: "url(#" + gid + ")", stroke: "none", "class": "series-fill" }, svg);
      var line = mk("path", { d: top, fill: "none", stroke: color, "stroke-width": 2.5, "stroke-linejoin": "round", "stroke-linecap": "round", "class": "series-line" }, svg);
      line.style.setProperty("--len", Math.ceil(line.getTotalLength()) + 1);
    });
    var drawn = stacks.filter(function (s) { return s.vals[D.length - 1] !== null && s.vals[D.length - 1] !== undefined; });
    if (!single && drawn.length) {
      var lastS = drawn[drawn.length - 1], ex = xEnd, ey = y(lastS.hi[D.length - 1]);
      mk("circle", { cx: ex, cy: ey, r: 9, fill: "var(--s" + lastS.a.slot + ")", "fill-opacity": 0.22, "class": "end-dot" }, svg);
      mk("circle", { cx: ex, cy: ey, r: 4.5, fill: "var(--s" + lastS.a.slot + ")", stroke: "var(--surface)", "stroke-width": 2 }, svg);
    }

    // legend (>= 2 series); a single account is named by the page title
    if (legend) {
      legend.innerHTML = "";
      if (accts.length > 1) accts.forEach(function (a) {
        var s = document.createElement("span");
        s.innerHTML = '<span class="sw s' + a.slot + '"></span>';
        s.appendChild(document.createTextNode(a.label + (data.view === "combined" ? " (" + a.owner + ")" : "")));
        legend.appendChild(s);
      });
    }

    // crosshair + tooltip
    var cross = mk("line", { y1: padT, y2: padT + ih, "class": "cross", visibility: "hidden" }, svg);
    var dot = mk("circle", { r: 4, fill: "var(--text)", stroke: "var(--surface)", "stroke-width": 2, visibility: "hidden" }, svg);
    var tip = document.createElement("div"); tip.className = "tip"; tip.hidden = true; el.appendChild(tip);
    var hit = mk("rect", { x: padL, y: 0, width: iw, height: H, fill: "transparent" }, svg);
    function show(clientX) {
      var r = svg.getBoundingClientRect(), px = (clientX - r.left) * (W / r.width), best = 0, bd = Infinity;
      for (var j = 0; j < D.length; j++) { var dx = Math.abs(x(j) - px); if (dx < bd) { bd = dx; best = j; } }
      var cx = x(best);
      cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("visibility", "visible");
      dot.setAttribute("cx", cx); dot.setAttribute("cy", y(tops[best])); dot.setAttribute("visibility", "visible");
      var h = '<div class="d">' + fmtD(D[best]) + "</div>";
      stacks.slice().reverse().forEach(function (s) {
        if (s.vals[best] === null || s.vals[best] === undefined) return;
        var label = document.createElement("span"); label.textContent = s.a.label;
        h += '<div class="r"><span><span class="sw s' + s.a.slot + '"></span>' + label.innerHTML + "</span><span>" + money(s.vals[best]) + "</span></div>";
      });
      if (stacks.length > 1) h += '<div class="r t"><span>Total</span><span>' + money(tops[best]) + "</span></div>";
      tip.innerHTML = h; tip.hidden = false;
      var tw = tip.offsetWidth, left = cx * (r.width / W) + 12;
      if (left + tw > r.width) left = cx * (r.width / W) - tw - 12;
      tip.style.left = Math.max(0, left) + "px"; tip.style.top = "4px";
    }
    function hide() { cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); tip.hidden = true; }
    hit.addEventListener("pointermove", function (e) { show(e.clientX); });
    hit.addEventListener("pointerdown", function (e) { show(e.clientX); });
    hit.addEventListener("pointerleave", hide);
  }

  document.querySelectorAll(".ranges button").forEach(function (b) {
    b.addEventListener("click", function () {
      document.querySelectorAll(".ranges button").forEach(function (o) { o.classList.remove("on"); });
      b.classList.add("on"); rangeDays = +b.dataset.range; if (data) draw();
    });
  });
  if (el.dataset.account) rangeDays = 0;
  fetch(url, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (d) {
    data = d; draw();
    var t; window.addEventListener("resize", function () { clearTimeout(t); t = setTimeout(function () { el.classList.add("noanim"); draw(); }, 120); });
  });
})();

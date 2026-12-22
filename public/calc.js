// Retirement calculator: everything in today's dollars (real returns), yearly steps,
// plus a seeded Monte Carlo (1,000 markets) for the "chance it lasts" figures.
(function () {
  "use strict";
  var root = document.getElementById("calc");
  if (!root) return;
  var form = document.getElementById("calc-form");
  var NS = "http://www.w3.org/2000/svg";
  var KEY = "calc:" + root.dataset.view;
  var FIELDS = ["age", "retire", "until", "contrib", "spend", "ss", "ssage", "other", "ret", "retlate", "infl", "vol",
                "salary", "youpct", "matchpct", "mode"];
  var RUNS = 1000, TARGET = 0.9;
  var defaults = {};
  FIELDS.concat(["balance"]).forEach(function (f) { defaults[f] = form.elements[f].value; });

  // remembered inputs (this device only); the balance always comes fresh from the page
  try {
    var saved = JSON.parse(localStorage.getItem(KEY) || "{}");
    FIELDS.forEach(function (f) { if (saved[f] !== undefined && saved[f] !== "") form.elements[f].value = saved[f]; });
  } catch (e) { /* storage unavailable */ }

  function read() {
    var v = {};
    FIELDS.concat(["balance"]).forEach(function (f) {
      if (f === "mode") return;
      var x = parseFloat(form.elements[f].value); v[f] = isFinite(x) ? x : parseFloat(defaults[f]);
    });
    var mv = form.elements.mode.value;
    v.mode = mv === "usd" || mv === "hist" ? mv : "pct";
    if (v.mode === "hist" && !root.dataset.histChange) v.mode = "pct";
    if (v.mode === "hist") v.contrib = Math.max(histImplied(v.ret), 0);
    else if (v.mode === "pct") v.contrib = Math.max(v.salary, 0) * (Math.max(v.youpct, 0) + Math.max(v.matchpct, 0)) / 100 / 12;
    v.age = Math.round(Math.min(Math.max(v.age, 18), 100));
    v.retire = Math.round(Math.min(Math.max(v.retire, v.age), 100));
    v.until = Math.round(Math.min(Math.max(v.until, v.retire + 1), 110));
    v.ssage = Math.round(v.ssage);
    var real = function (nominalPct) { return (1 + nominalPct / 100) / (1 + v.infl / 100) - 1; };
    v.rPre = real(v.ret); v.rPost = real(v.retlate); v.sd = Math.max(v.vol, 0) / 100;
    return v;
  }

  // one path; returns balances by age (start of each year) and the age money ran out (or null)
  function path(v, spend, contrib, retire, returns) {
    var b = Math.max(v.balance, 0), out = [b], ranOut = null;
    for (var a = v.age, k = 0; a < v.until; a++, k++) {
      var r = returns ? returns[k] : (a < retire ? v.rPre : v.rPost);
      if (a < retire) {
        b = b * (1 + r) + 12 * contrib;
      } else {
        var need = 12 * (spend - v.other - (a >= v.ssage ? v.ss : 0));
        b -= Math.max(need, 0);
        if (b < 0) { if (ranOut === null) ranOut = a; b = 0; }
        b *= (1 + r);
      }
      out.push(b);
    }
    return { bal: out, ranOut: ranOut };
  }

  // seeded random returns so results don't jitter on every keystroke
  function markets(v, retire) {
    var s = 20261221, sims = [];
    function rnd() { s |= 0; s = s + 0x6D2B79F5 | 0; var t = Math.imul(s ^ s >>> 15, 1 | s); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; }
    function normal() { var u = 1 - rnd(), w = rnd(); return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * w); }
    for (var i = 0; i < RUNS; i++) {
      var rs = [];
      for (var a = v.age; a < v.until; a++) rs.push((a < retire ? v.rPre : v.rPost) + v.sd * normal());
      sims.push(rs);
    }
    return sims;
  }

  function chance(v, spend, contrib, retire, sims) {
    var ok = 0;
    for (var i = 0; i < sims.length; i++) if (path(v, spend, contrib, retire, sims[i]).ranOut === null) ok++;
    return ok / sims.length;
  }

  function search(lo, hi, good, iters) { // largest x in [lo,hi] with good(x) true (good is monotone decreasing in x)
    if (!good(lo)) return null;
    for (var i = 0; i < (iters || 22); i++) { var mid = (lo + hi) / 2; if (good(mid)) lo = mid; else hi = mid; }
    return lo;
  }

  function money(x, short) {
    var a = Math.abs(x), s = x < 0 ? "-" : "";
    if (short) {
      if (a >= 1e6) return s + "$" + (a / 1e6).toFixed(a >= 1e7 ? 0 : 1) + "M";
      if (a >= 1e3) return s + "$" + Math.round(a / 1e3) + "k";
    }
    return s + "$" + Math.round(a).toLocaleString("en-US");
  }
  function pct(p) { return Math.round(p * 100) + "%"; }
  function esc(t) { var d = document.createElement("span"); d.textContent = t; return d.innerHTML; }

  // savings implied by the page's own history: average monthly growth minus expected market growth
  function histImplied(retPct) {
    var ds = root.dataset;
    if (!ds.histChange) return null;
    return parseFloat(ds.histChange) - parseFloat(ds.histBase) * (Math.pow(1 + retPct / 100, 1 / 12) - 1);
  }

  function compute() {
    var v = read();
    var sims = markets(v, v.retire);
    var mid = path(v, v.spend, v.contrib, v.retire, null);
    var n = v.until - v.age + 1;
    // percentiles by age across simulated markets
    var paths = sims.map(function (rs) { return path(v, v.spend, v.contrib, v.retire, rs); });
    var p10 = [], p50 = [], p90 = [];
    for (var k = 0; k < n; k++) {
      var col = paths.map(function (p) { return p.bal[k]; }).sort(function (a, b) { return a - b; });
      p10.push(col[Math.floor(RUNS * 0.1)]); p50.push(col[Math.floor(RUNS * 0.5)]); p90.push(col[Math.floor(RUNS * 0.9)]);
    }
    var success = paths.filter(function (p) { return p.ranOut === null; }).length / RUNS;
    var kRet = v.retire - v.age;
    var firstNeed = 12 * Math.max(v.spend - v.other - (v.retire >= v.ssage ? v.ss : 0), 0);
    var wr = p50[kRet] > 0 ? firstNeed / p50[kRet] : null;

    // levers to reach TARGET
    var safeSpend = search(0, Math.max(v.spend * 3, 20000), function (sp) { return chance(v, sp, v.contrib, v.retire, sims) >= TARGET; }, 18);
    var needContrib = success >= TARGET ? 0 : search(0, 60000, function (c) { return chance(v, v.spend, c, v.retire, sims) < TARGET; }, 18);
    if (needContrib !== null && success < TARGET) needContrib = needContrib >= 59999 ? null : needContrib;
    var earliest = null, ladder = [];
    for (var ra = Math.max(v.age, 50); ra <= Math.min(v.until - 1, 75); ra++) {
      var c = ra === v.retire ? success : chance(v, v.spend, v.contrib, ra, markets(v, ra));
      ladder.push([ra, c]);
      if (earliest === null && c >= TARGET) earliest = ra;
    }
    if (earliest === null) {
      for (var rb = Math.max(v.age, 76); rb <= Math.min(v.until - 1, 80); rb++) {
        if (chance(v, v.spend, v.contrib, rb, markets(v, rb)) >= TARGET) { earliest = rb; break; }
      }
    }
    if (earliest === null && v.age < 50) {
      for (var rc = v.age; rc < 50; rc++) if (chance(v, v.spend, v.contrib, rc, markets(v, rc)) >= TARGET) { earliest = rc; break; }
    }
    return { v: v, mid: mid, p10: p10, p50: p50, p90: p90, success: success, wr: wr, safeSpend: safeSpend,
             needContrib: needContrib, earliest: earliest, kRet: kRet, ladder: ladder };
  }

  function tiles(R) {
    var v = R.v, st = R.success >= TARGET ? ["On track", "pos"] : R.success >= 0.75 ? ["Close", "gold"] : ["At risk", "neg"];
    var t = [
      ["At retirement (age " + v.retire + ")", money(R.p50[R.kRet]), "middle market · " + money(R.p10[R.kRet], true) + " to " + money(R.p90[R.kRet], true), ""],
      ["Chance it lasts to " + v.until, pct(R.success), st[0] + " · out of 1,000 simulated markets", st[1]],
      ["Spending it supports", R.safeSpend === null ? "—" : money(R.safeSpend) + "/mo", "with a " + pct(TARGET) + " chance, incl. income · goal " + money(v.spend) + "/mo", R.safeSpend !== null && R.safeSpend >= v.spend ? "pos" : "neg"],
      ["Middle market", R.mid.ranOut === null ? "Lasts past " + v.until : "Runs out at " + R.mid.ranOut, R.mid.ranOut === null ? money(R.p50[R.p50.length - 1]) + " left at " + v.until : "if returns are exactly average", R.mid.ranOut === null ? "pos" : "neg"],
      ["First-year withdrawal", R.wr === null ? "—" : (R.wr * 100).toFixed(1) + "%", "of savings at retirement · ~4% is a common guide", R.wr !== null && R.wr > 0.05 ? "neg" : ""],
      ["Earliest retirement", R.earliest === null ? "Not by 80" : "Age " + R.earliest, "for a " + pct(TARGET) + " chance at your spending", R.earliest !== null && R.earliest <= v.retire ? "pos" : ""]
    ];
    document.getElementById("calc-tiles").innerHTML = t.map(function (x) {
      return '<div class="stat ' + x[3] + '"><span class="stat-l">' + esc(x[0]) + '</span><span class="stat-v">' + esc(x[1]) +
        '</span><span class="stat-s">' + esc(x[2]) + "</span></div>";
    }).join("");
  }

  function plan(R) {
    var v = R.v, el = document.getElementById("calc-plan"), lines = [];
    if (R.success >= TARGET) {
      lines.push("You're on track: in " + pct(R.success) + " of simulated markets the money lasts to age " + v.until + ".");
      if (R.safeSpend !== null && R.safeSpend > v.spend) lines.push("You could spend up to about <b>" + money(R.safeSpend) + "/month</b> and keep a " + pct(TARGET) + " chance.");
      if (R.earliest !== null && R.earliest < v.retire) lines.push("Or retire as early as <b>" + R.earliest + "</b> at your current spending.");
    } else {
      lines.push("Right now the money lasts to " + v.until + " in " + pct(R.success) + " of simulated markets. Any one of these gets you to " + pct(TARGET) + ":");
      var opts = [];
      if (R.needContrib !== null) opts.push("Save <b>" + money(R.needContrib) + "/month</b> (" + money(R.needContrib - v.contrib) + " more than now" +
        (v.mode === "pct" && v.salary > 0 ? ", about " + ((R.needContrib * 12 / v.salary) * 100).toFixed(1) + "% of pay in total" : "") + ")");
      if (R.earliest !== null) opts.push("Retire at <b>" + R.earliest + "</b> instead of " + v.retire);
      if (R.safeSpend !== null) opts.push("Spend <b>" + money(R.safeSpend) + "/month</b> in retirement instead of " + money(v.spend));
      lines.push("<ul>" + opts.map(function (o) { return "<li>" + o + "</li>"; }).join("") + "</ul>");
    }
    lines.push('<span class="muted small">Income counted: Social Security ' + money(v.ss) + "/mo from " + v.ssage +
      (v.other ? ", other " + money(v.other) + "/mo" : "") + ". Real returns used: " + (v.rPre * 100).toFixed(1) + "% before, " +
      (v.rPost * 100).toFixed(1) + "% after retiring.</span>");
    el.innerHTML = "<h2>What it means</h2><p>" + lines.join("</p><p>") + "</p>";
  }

  function mk(tag, attrs, parent) { var n = document.createElementNS(NS, tag); for (var k in attrs) n.setAttribute(k, attrs[k]); if (parent) parent.appendChild(n); return n; }

  function chart(R) {
    var el = document.getElementById("calc-chart"); el.innerHTML = "";
    var W = el.clientWidth, H = el.clientHeight, v = R.v, n = R.p50.length;
    var padL = 54, padR = 10, padT = 10, padB = 24, iw = W - padL - padR, ih = H - padT - padB;
    var maxV = Math.max.apply(null, R.p90.concat(R.p50, [1]));
    var raw = maxV / 4, mag = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / mag;
    var step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * mag, top = Math.ceil(maxV / step) * step;
    var x = function (k) { return padL + k / (n - 1) * iw; }, y = function (val) { return padT + ih - val / top * ih; };
    var svg = mk("svg", { viewBox: "0 0 " + W + " " + H, "aria-hidden": "true" }, el);
    for (var g = 0; g <= top + 1; g += step) {
      mk("line", { x1: padL, x2: W - padR, y1: y(g), y2: y(g), "class": "gridline" }, svg);
      mk("text", { x: padL - 8, y: y(g) + 4, "text-anchor": "end", "class": "axis" }, svg).textContent = money(g, true);
    }
    var ticks = Math.min(6, Math.floor(iw / 60));
    for (var t = 0; t <= ticks; t++) {
      var k = Math.round(t * (n - 1) / ticks);
      mk("text", { x: x(k), y: H - 6, "text-anchor": t === 0 ? "start" : t === ticks ? "end" : "middle", "class": "axis" }, svg).textContent = v.age + k;
    }
    // retirement marker
    var xr = x(R.kRet);
    mk("line", { x1: xr, x2: xr, y1: padT, y2: padT + ih, "class": "cross" }, svg);
    mk("text", { x: xr + 4, y: padT + 12, "class": "axis" }, svg).textContent = "retire " + v.retire;
    // band p10..p90, then middle line
    var band = "";
    for (var i = 0; i < n; i++) band += (i ? "L" : "M") + x(i).toFixed(1) + "," + y(R.p90[i]).toFixed(1);
    for (var j = n - 1; j >= 0; j--) band += "L" + x(j).toFixed(1) + "," + y(R.p10[j]).toFixed(1);
    mk("path", { d: band + "Z", fill: "var(--s1)", "fill-opacity": "0.16", stroke: "none" }, svg);
    var line = "";
    for (var q = 0; q < n; q++) line += (q ? "L" : "M") + x(q).toFixed(1) + "," + y(R.p50[q]).toFixed(1);
    mk("path", { d: line, fill: "none", stroke: "var(--s1)", "stroke-width": 2.5, "stroke-linejoin": "round" }, svg);
    document.getElementById("calc-legend").innerHTML =
      '<span><span class="sw s1"></span>Middle outcome</span><span><span class="sw band-sw"></span>Range: bad 10% to good 10% of markets</span>';
    // hover
    var cross = mk("line", { y1: padT, y2: padT + ih, "class": "cross", visibility: "hidden" }, svg);
    var dot = mk("circle", { r: 4, fill: "var(--s1)", stroke: "var(--surface)", "stroke-width": 2, visibility: "hidden" }, svg);
    var tip = document.createElement("div"); tip.className = "tip"; tip.hidden = true; el.appendChild(tip);
    var hit = mk("rect", { x: padL, y: 0, width: iw, height: H, fill: "transparent" }, svg);
    function show(cx) {
      var r = svg.getBoundingClientRect(), px = (cx - r.left) * (W / r.width), k = Math.round((px - padL) / iw * (n - 1));
      k = Math.max(0, Math.min(n - 1, k));
      cross.setAttribute("x1", x(k)); cross.setAttribute("x2", x(k)); cross.setAttribute("visibility", "visible");
      dot.setAttribute("cx", x(k)); dot.setAttribute("cy", y(R.p50[k])); dot.setAttribute("visibility", "visible");
      tip.innerHTML = '<div class="d">Age ' + (v.age + k) + "</div>" +
        '<div class="r"><span>Good markets</span><span>' + money(R.p90[k]) + "</span></div>" +
        '<div class="r"><span>Middle</span><span>' + money(R.p50[k]) + "</span></div>" +
        '<div class="r"><span>Bad markets</span><span>' + money(R.p10[k]) + "</span></div>";
      tip.hidden = false;
      var left = x(k) * (r.width / W) + 12; if (left + tip.offsetWidth > r.width) left = x(k) * (r.width / W) - tip.offsetWidth - 12;
      tip.style.left = Math.max(0, left) + "px"; tip.style.top = "4px";
    }
    hit.addEventListener("pointermove", function (e) { show(e.clientX); });
    hit.addEventListener("pointerdown", function (e) { show(e.clientX); });
    hit.addEventListener("pointerleave", function () { cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); tip.hidden = true; });
  }

  function verdict(R) {
    var v = R.v, el = document.getElementById("calc-verdict"), save = money(v.contrib) + "/month";
    var cls, head, body;
    if (R.success >= TARGET) {
      cls = "pos"; head = "Yes: you can retire at " + v.retire + ".";
      body = "Saving " + save + " as you do now, the money lasts to " + v.until + " in " + pct(R.success) + " of simulated markets" +
        (R.earliest !== null && R.earliest < v.retire ? ", and " + R.earliest + " would already work." : ".");
    } else if (R.success >= 0.75) {
      cls = "gold"; head = "Probably, with some risk, at " + v.retire + ".";
      body = "At " + save + " it works in " + pct(R.success) + " of simulated markets. " +
        (R.earliest !== null ? "For a " + pct(TARGET) + " chance, retire at " + R.earliest + "." : "");
    } else {
      cls = "neg"; head = "Not yet at " + v.retire + " on your current savings.";
      body = "At " + save + " the money lasts to " + v.until + " in only " + pct(R.success) + " of simulated markets. " +
        (R.earliest !== null ? "Keeping today's savings rate, " + R.earliest + " is the earliest age with a " + pct(TARGET) + " chance." :
                               "Keeping today's savings rate, no age up to 80 reaches a " + pct(TARGET) + " chance.");
    }
    el.className = "verdict " + cls;
    el.innerHTML = '<span class="v-icon" aria-hidden="true">' + (cls === "pos" ? "✓" : cls === "gold" ? "≈" : "!") + "</span><div><b>" +
      esc(head) + "</b><p>" + esc(body) + "</p></div>";
  }

  function ladder(R) {
    document.getElementById("calc-ladder").innerHTML = R.ladder.map(function (x) {
      var c = x[1] >= TARGET ? "pos" : x[1] >= 0.75 ? "gold" : "neg";
      return '<div class="rung ' + c + (x[0] === R.v.retire ? " mine" : "") + '" title="Retire at ' + x[0] + ": " + pct(x[1]) + '">' +
        '<span class="r-age">' + x[0] + '</span><span class="r-pct">' + pct(x[1]) + "</span></div>";
    }).join("");
  }

  function savingsUi(R) {
    var v = R.v;
    form.dataset.mode = v.mode;
    var d = document.getElementById("derived-contrib");
    if (d) d.textContent = "= " + money(v.contrib) + "/month (" + money(v.contrib * 12) + "/year), " +
      (Math.max(v.youpct, 0) + Math.max(v.matchpct, 0)).toFixed(1).replace(/\.0$/, "") + "% of pay";
    var h = document.getElementById("hist-est"), ds = root.dataset;
    if (!ds.histChange) {
      h.innerHTML = '<p class="muted small">Once this page has about 6 months of balances, it will also estimate your savings from your own history.</p>';
      return;
    }
    var mGrowth = Math.pow(1 + v.ret / 100, 1 / 12) - 1, implied = parseFloat(ds.histChange) - parseFloat(ds.histBase) * mGrowth;
    h.innerHTML = '<p class="muted small">From your history: balances grew ' + money(parseFloat(ds.histChange)) + "/month over the last " +
      ds.histMonths + " months. Taking out ~" + v.ret + "% yearly market growth leaves about <b>" + money(implied) +
      "/month</b> of new savings" + (implied > 0 ? '. <button type="button" class="link" id="use-hist">Use this</button>' :
      " (markets fell; this estimate isn't useful right now).") + "</p>";
    var u = document.getElementById("use-hist");
    if (u) u.addEventListener("click", function () { form.elements.mode.value = "hist"; run(); });
    if (v.mode === "hist") {
      h.innerHTML = '<p class="muted small">Using your history: balances grew ' + money(parseFloat(ds.histChange)) + "/month over the last " +
        ds.histMonths + " months; taking out ~" + v.ret + "% yearly market growth leaves <b>" + money(implied) + "/month</b> of new savings" +
        (implied > 0 ? "." : ". That's not positive (markets fell), so the plan assumes $0/month: switch to Percent of pay for now.") +
        " It changes with the return assumption under Market assumptions.</p>";
    }
  }

  var last = null, timer = null;
  function run() {
    last = compute(); savingsUi(last); verdict(last); ladder(last); tiles(last); plan(last); chart(last);
    try { var o = {}; FIELDS.forEach(function (f) { o[f] = form.elements[f].value; }); localStorage.setItem(KEY, JSON.stringify(o)); } catch (e) { /* ignore */ }
  }
  form.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(run, 200); });
  form.addEventListener("submit", function (e) { e.preventDefault(); run(); });
  document.getElementById("calc-reset").addEventListener("click", function () {
    FIELDS.concat(["balance"]).forEach(function (f) { form.elements[f].value = defaults[f]; });
    try { localStorage.removeItem(KEY); } catch (e) { /* ignore */ }
    run();
  });
  var rt; window.addEventListener("resize", function () { clearTimeout(rt); rt = setTimeout(function () { if (last) chart(last); }, 150); });
  run();
})();

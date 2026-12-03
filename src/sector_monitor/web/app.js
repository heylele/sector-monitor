/* 업종 모니터 대시보드 그리기. 데이터는 각 페이지의 window.DATA 에 들어 있다. */
(function () {
  "use strict";

  // 계열 색: 검증된 기본 팔레트 순서(파랑·주황·청록·노랑·자홍). 순위가 아니라 '고른 순서/종목'에 고정.
  var SLOTS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"];
  var NEUTRAL = "#4a5568";      // 단일 계열(지수·PER·비중)
  var CONTEXT = "#d4d4d4";      // 선택하지 않은 업종(배경선)
  var UP = "#d7263d", DOWN = "#1f5fbf";
  var FONT = '"Pretendard","Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",sans-serif';
  var PERIODS = { "1M": [0, 1], "3M": [0, 3], "1Y": [1, 0], "3Y": [3, 0] };
  var CFG = { responsive: true, displayModeBar: false, scrollZoom: false, locale: "ko" };

  function isMobile() { return window.matchMedia("(max-width: 640px)").matches; }

  function layout(extra) {
    var base = {
      margin: { l: 48, r: 14, t: 10, b: 40 },
      paper_bgcolor: "#fff", plot_bgcolor: "#fff",
      font: { family: FONT, size: 12, color: "#191919" },
      xaxis: { gridcolor: "#f1f1f1", linecolor: "#cfcfcf", tickfont: { color: "#666" }, fixedrange: true },
      yaxis: { gridcolor: "#ececec", zeroline: false, tickfont: { color: "#666" }, fixedrange: true },
      hoverlabel: { bgcolor: "#fff", bordercolor: "#cfcfcf", font: { family: FONT, color: "#191919" } },
      legend: { orientation: "h", x: 0, y: -0.14, font: { size: 12 } },
      dragmode: false, hovermode: "x unified",
    };
    for (var k in extra) {
      if (base[k] && typeof base[k] === "object" && !Array.isArray(base[k])) base[k] = Object.assign({}, base[k], extra[k]);
      else base[k] = extra[k];
    }
    return base;
  }

  function cutoff(last, period) {
    var p = last.split("-").map(Number), d = new Date(Date.UTC(p[0], p[1] - 1, p[2]));
    var o = PERIODS[period];
    d.setUTCFullYear(d.getUTCFullYear() - o[0]);
    d.setUTCMonth(d.getUTCMonth() - o[1]);
    return d.toISOString().slice(0, 10);
  }

  // 기간 첫날 = 100 으로 다시 맞춘다(README 결정 6).
  function rebase(x, y, cut) {
    for (var j = 0; j < x.length; j++) if (x[j] >= cut && y[j] != null && y[j] > 0) break;
    if (j >= x.length) return { x: [], y: [] };
    var b = y[j];
    return { x: x.slice(j), y: y.slice(j).map(function (v) { return v == null ? null : (v / b) * 100; }) };
  }

  function segButtons(el, values, current, onPick) {
    el.innerHTML = "";
    values.forEach(function (v) {
      var b = document.createElement("button");
      b.type = "button"; b.textContent = v[1]; b.dataset.v = v[0];
      if (v[0] === current) b.className = "on";
      b.onclick = function () {
        Array.prototype.forEach.call(el.children, function (c) { c.className = c === b ? "on" : ""; });
        onPick(v[0]);
      };
      el.appendChild(b);
    });
  }

  var PERIOD_BTNS = [["1M", "1개월"], ["3M", "3개월"], ["1Y", "1년"], ["3Y", "3년"]];

  // series: [{name, x, y, color|null}] — color 가 null 이면 배경선(호버 없음)
  function drawRebased(el, series, period, last) {
    var cut = cutoff(last, period), traces = [], ann = [], showLabels = !isMobile();
    series.forEach(function (s) {
      var r = rebase(s.x, s.y, cut);
      if (!s.color) {
        traces.unshift({ x: r.x, y: r.y, mode: "lines", line: { color: CONTEXT, width: 1 },
          hoverinfo: "skip", showlegend: false, name: s.name });
        return;
      }
      traces.push({ x: r.x, y: r.y, mode: "lines", name: s.name, line: { color: s.color, width: 2 },
        hovertemplate: "%{y:.1f}<extra>" + s.name + "</extra>" });
      if (showLabels && r.y.length) {
        ann.push({ x: r.x[r.x.length - 1], y: r.y[r.y.length - 1], text: s.name, showarrow: false,
          xanchor: "left", xshift: 4, font: { size: 11, color: "#444" } });
      }
    });
    var longest = ann.reduce(function (m, a) { return Math.max(m, a.text.length); }, 0);
    Plotly.react(el, traces, layout({
      margin: { l: 44, r: showLabels ? Math.min(140, 20 + longest * 12) : 12, t: 10, b: 40 },
      yaxis: { title: { text: "기간 첫날 = 100", font: { size: 11, color: "#666" } } },
      shapes: [{ type: "line", xref: "paper", x0: 0, x1: 1, y0: 100, y1: 100,
        line: { color: "#9a9a9a", width: 1, dash: "dot" } }],
      annotations: ann,
    }), CFG).then(function () { declutter(el, ann); });
  }

  // 선 끝 이름표가 겹치지 않게 위아래로 벌린다(최소 간격 GAP 픽셀, 그래프 영역 안에서).
  var GAP = 15;
  function declutter(el, ann) {
    if (ann.length < 2 || !el._fullLayout) return;
    var ya = el._fullLayout.yaxis, h = el._fullLayout._size.h;
    var items = ann.map(function (a, i) { return { i: i, px0: ya.l2p(a.y), px: ya.l2p(a.y) }; });
    items.sort(function (a, b) { return a.px - b.px; });
    var k;
    for (k = 1; k < items.length; k++) items[k].px = Math.max(items[k].px, items[k - 1].px + GAP);
    items[items.length - 1].px = Math.min(items[items.length - 1].px, h);
    for (k = items.length - 2; k >= 0; k--) items[k].px = Math.min(items[k].px, items[k + 1].px - GAP);
    var moved = false;
    items.forEach(function (it) {
      var shift = Math.round(it.px0 - it.px);
      if (shift !== 0) moved = true;
      ann[it.i] = Object.assign({}, ann[it.i], { yshift: shift });
    });
    if (moved) Plotly.relayout(el, { annotations: ann });
  }

  // ------------------------------------------------------------- 첫 화면

  function overview(D) {
    var state = { period: "1Y", weight: "cw", picked: D.default_pick.slice() };
    var slotOf = {};
    state.picked.forEach(function (n, i) { slotOf[n] = i; });
    var chipsEl = document.getElementById("chips");

    function freeSlot() {
      var used = {}; state.picked.forEach(function (n) { used[slotOf[n]] = 1; });
      for (var i = 0; i < 4; i++) if (!used[i]) return i;
      return 0;
    }
    function renderChips() {
      chipsEl.innerHTML = "";
      D.sectors.forEach(function (s) {
        var on = state.picked.indexOf(s.name) >= 0, b = document.createElement("button");
        b.type = "button"; b.className = on ? "on" : "";
        b.innerHTML = '<span class="dot"' + (on ? ' style="background:' + SLOTS[slotOf[s.name]] + '"' : "") + "></span>" + s.name;
        b.setAttribute("aria-pressed", on);
        b.onclick = function () {
          var i = state.picked.indexOf(s.name);
          if (i >= 0) { state.picked.splice(i, 1); }
          else {
            if (state.picked.length >= 4) state.picked.shift();   // 최대 4개까지 색으로 구분
            slotOf[s.name] = freeSlot(); state.picked.push(s.name);
          }
          renderChips(); drawIndex();
        };
        chipsEl.appendChild(b);
      });
    }
    function drawIndex() {
      var series = D.sectors.map(function (s) {
        var on = state.picked.indexOf(s.name) >= 0;
        return { name: s.name, x: s.x, y: s[state.weight], color: on ? SLOTS[slotOf[s.name]] : null };
      });
      drawRebased(document.getElementById("idx"), series, state.period, D.last_date);
    }
    function drawHeat() {
      var rows = D.flow.slice().sort(function (a, b) { return (b[state.weight]["1M"] || -9) - (a[state.weight]["1M"] || -9); });
      var cols = [["1W", "1주"], ["1M", "1개월"], ["3M", "3개월"], ["1Y", "1년"]], z = [], text = [];
      // 기간마다 움직임 크기가 달라서(1년은 수십 %) 색 진하기는 열마다 그 열의 최대 변동폭 기준으로 맞춘다
      var colMax = cols.map(function (c) {
        return rows.reduce(function (mx, r) { var v = r[state.weight][c[0]]; return v == null ? mx : Math.max(mx, Math.abs(v)); }, 0.05);
      });
      rows.forEach(function (r) {
        var zr = [], tr = [];
        cols.forEach(function (c, j) {
          var v = r[state.weight][c[0]];
          zr.push(v == null ? null : (v / colMax[j]) * 100);
          tr.push(v == null ? "–" : (v > 0 ? "+" : "") + (v * 100).toFixed(1) + "%");
        });
        z.push(zr); text.push(tr);
      });
      var m = 100;
      var el = document.getElementById("heat");
      el.style.height = (rows.length * 38 + 50) + "px";
      Plotly.react(el, [{
        type: "heatmap", z: z, x: cols.map(function (c) { return c[1]; }), y: rows.map(function (r) { return r.name; }),
        text: text, texttemplate: "%{text}", textfont: { size: 13 }, xgap: 2, ygap: 2,
        zmin: -m, zmax: m, zmid: 0, showscale: false,
        colorscale: [[0, "#1757ac"], [0.25, "#84b9f3"], [0.5, "#efefef"], [0.75, "#f4a3a3"], [1, "#c62828"]],
        hovertemplate: "%{y} · %{x} 수익률 %{text}<br>눌러서 업종 상세 보기<extra></extra>",
      }], layout({
        margin: { l: 96, r: 8, t: 30, b: 8 }, hovermode: "closest",
        xaxis: { side: "top", gridcolor: "#fff", linecolor: "#fff", tickfont: { size: 13, color: "#191919" } },
        yaxis: { autorange: "reversed", gridcolor: "#fff", tickfont: { size: 13, color: "#191919" } },
      }), CFG);
      el.removeAllListeners && el.removeAllListeners("plotly_click");
      el.on("plotly_click", function (ev) {
        var name = ev.points[0].y, row = D.flow.filter(function (r) { return r.name === name; })[0];
        if (row) location.href = row.url;
      });
    }

    segButtons(document.getElementById("period"), PERIOD_BTNS, state.period, function (v) { state.period = v; drawIndex(); });
    segButtons(document.getElementById("weight"), [["cw", "시총가중"], ["ew", "동일가중"]], state.weight,
      function (v) { state.weight = v; drawIndex(); drawHeat(); });
    renderChips(); drawIndex(); drawHeat();
  }

  // ------------------------------------------------------------- 업종 대비 저평가·고평가

  function escHtml(t) {
    return String(t).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; });
  }
  function perTxt(v) { return v == null ? "–" : v.toFixed(1) + "배"; }
  function signPct(d) { return (d > 0 ? "+" : "") + Math.round(d * 100) + "%"; }
  function relTag(k, d) {
    if (d == null) return '<span class="muted">–</span>';
    if (!k) return '<span class="muted">' + signPct(d) + "</span>";
    return '<span class="tag ' + (k === "cheap" ? "good" : "bad") + '">' + (k === "cheap" ? "저평가 " : "고평가 ") + signPct(d) + "</span>";
  }

  function relView(V) {
    var st = { basis: "median", col: "per" };
    var NAMES = { median: "업종 중앙값", mean: "업종 평균", sector: "업종 PER(합산)" };
    var desc = document.getElementById("rel-desc"), box = document.getElementById("rel-lists");
    function draw() {
      var b = V.bench[st.col][st.basis], th = V.th;
      var colName = st.col === "per" ? "최근 4분기 PER" : "예상 PER(" + V.fy + ")";
      desc.innerHTML = b == null
        ? NAMES[st.basis] + "을 계산할 수 없습니다(PER 있는 기업이 3곳 미만이거나 업종 합산 이익이 적자)."
        : "<b>" + colName + "</b>을 <b>" + NAMES[st.basis] + " " + perTxt(b) + "</b>와 비교합니다. ±" + Math.round(th * 100) + "% 넘게 차이 나면 강조합니다.";
      var cheap = [], rich = [];
      V.rows.forEach(function (r) {
        var v = r[st.col], k = null, d = null;
        if (v != null && v > 0 && b != null && b > 0) {
          d = v / b - 1; k = d <= -th ? "cheap" : d >= th ? "rich" : null;
          if (k === "cheap") cheap.push([r, d, v]); else if (k === "rich") rich.push([r, d, v]);
        }
        var cell = document.querySelector('td.rel[data-t="' + r.t + '"]');
        if (cell) {
          cell.innerHTML = relTag(k, d);
          if (d == null) delete cell.dataset.v; else cell.dataset.v = d;
        }
      });
      Array.prototype.forEach.call(document.querySelectorAll(".rel-basis"), function (e) {
        e.textContent = (st.col === "per" ? "" : "예상 PER, ") + NAMES[st.basis].replace("업종 ", "") + " 대비";
      });
      cheap.sort(function (a, b) { return a[1] - b[1]; });
      rich.sort(function (a, b) { return b[1] - a[1]; });
      function ul(xs) {
        if (!xs.length) return '<ul class="hl"><li class="muted">해당 기업 없음</li></ul>';
        return '<ul class="hl">' + xs.map(function (x) {
          return "<li><b>" + escHtml(x[0].name) + '</b><span class="v">' + colName + " " + perTxt(x[2]) + "</span>" + relTag(x[1] < 0 ? "cheap" : "rich", x[1]) + "</li>";
        }).join("") + "</ul>";
      }
      box.innerHTML = b == null ? "" :
        "<div><h3>🟢 기준보다 싼 기업 (저평가)</h3>" + ul(cheap) + "</div><div><h3>🟠 기준보다 비싼 기업 (고평가)</h3>" + ul(rich) + "</div>";
    }
    segButtons(document.getElementById("rel-basis"), [["median", "중앙값"], ["mean", "평균"], ["sector", "업종 PER"]], st.basis,
      function (v) { st.basis = v; draw(); });
    segButtons(document.getElementById("rel-col"), [["per", "최근 4분기"], ["per_e", "예상(" + V.fy + ")"]], st.col,
      function (v) { st.col = v; draw(); });
    draw();
  }

  // 공시 분류 단추
  function discFilter() {
    var box = document.getElementById("disc-filter"), list = document.getElementById("disc-list");
    if (!box || !list) return;
    Array.prototype.forEach.call(box.querySelectorAll("button"), function (b) {
      b.onclick = function () {
        Array.prototype.forEach.call(box.children, function (c) { c.className = c === b ? "on" : ""; });
        var cat = b.dataset.cat;
        Array.prototype.forEach.call(list.children, function (li) {
          li.style.display = !cat || li.dataset.cat === cat ? "" : "none";
        });
      };
    });
  }

  // ------------------------------------------------------------- 업종 상세

  function sector(D) {
    discFilter();
    if (D.val && document.getElementById("rel-lists")) relView(D.val);
    // (1) 시총 상위 5개 주가 추이
    var period = "1Y";
    var top = D.top5.map(function (s, i) { return { name: s.name, x: s.x, y: s.y, color: SLOTS[i] }; });
    function drawTop() { drawRebased(document.getElementById("top5"), top, period, D.last_date); }
    segButtons(document.getElementById("period"), PERIOD_BTNS, period, function (v) { period = v; drawTop(); });
    if (top.length) drawTop();

    // (2) 시총 비중
    var sh = D.share.slice().reverse();
    var shEl = document.getElementById("share");
    shEl.style.height = Math.max(220, sh.length * 26 + 50) + "px";
    Plotly.react(shEl, [{
      type: "bar", orientation: "h", x: sh.map(function (r) { return r.share * 100; }), y: sh.map(function (r) { return r.name; }),
      marker: { color: NEUTRAL }, text: sh.map(function (r) { return (r.share * 100).toFixed(1) + "%"; }),
      textposition: "outside", cliponaxis: false,
      customdata: sh.map(function (r) { return r.cap_label; }),
      hovertemplate: "%{y}<br>비중 %{x:.1f}% · 시총 %{customdata}<extra></extra>",
    }], layout({
      margin: { l: 110, r: 50, t: 6, b: 30 }, hovermode: "closest", bargap: 0.25,
      xaxis: { ticksuffix: "%", rangemode: "tozero" }, yaxis: { gridcolor: "#fff", tickfont: { size: 12, color: "#191919" } },
    }), CFG);

    // (3) 업종지수 + 분기 이익(이중축) — 요구사항(SPEC 3단계)에 따른 구성
    var c = D.combo, bars = c.q;
    Plotly.react(document.getElementById("combo"), [
      { type: "bar", x: bars.map(function (q) { return q.x; }), y: bars.map(function (q) { return q.v; }),
        yaxis: "y2", name: c.metric_label + "(조원, 오른쪽)", width: 60 * 86400000,
        marker: { color: bars.map(function (q) { return q.complete ? "rgba(244,114,48,0.55)" : "rgba(244,114,48,0.22)"; }),
          line: { color: "#f47230", width: bars.map(function (q) { return q.complete ? 0 : 1; }) } },
        customdata: bars.map(function (q) { return [q.label, q.complete ? "" : " (일부 기업 미공시)"]; }),
        hovertemplate: "%{customdata[0]} " + c.metric_label + " %{y:.2f}조원%{customdata[1]}<extra></extra>" },
      { type: "scatter", mode: "lines", x: c.x, y: c.index, name: "업종지수(왼쪽)", line: { color: NEUTRAL, width: 2 },
        hovertemplate: "%{x|%Y-%m-%d} 지수 %{y:.1f}<extra></extra>" },
    ], layout({
      margin: { l: 44, r: 50, t: 10, b: 40 }, hovermode: "closest",
      yaxis: { title: { text: "업종지수", font: { size: 11, color: "#666" } } },
      yaxis2: { overlaying: "y", side: "right", tickmode: "auto", ticksuffix: "", tickformat: ",.1f", showgrid: false, zeroline: true, zerolinecolor: "#cfcfcf",
        tickfont: { color: "#b25418" }, title: { text: "조원", font: { size: 11, color: "#b25418" } }, fixedrange: true },
    }), CFG);

    // (4) 업종 PER
    var perEl = document.getElementById("per");
    if (D.per.y.some(function (v) { return v != null; })) {
      var fwdShapes = [], fwdAnn = [];
      if (D.per.fwd != null) {   // 지금의 예상 PER(증권사 추정치 기준)을 점선으로
        fwdShapes.push({ type: "line", xref: "paper", x0: 0, x1: 1, y0: D.per.fwd, y1: D.per.fwd,
          line: { color: "#f47230", width: 1.5, dash: "dash" } });
        fwdAnn.push({ xref: "paper", x: 0, y: D.per.fwd, text: D.per.fwd_label, showarrow: false,
          xanchor: "left", yanchor: "bottom", font: { size: 11, color: "#b25418" }, bgcolor: "rgba(255,255,255,0.8)" });
      }
      Plotly.react(perEl, [{
        type: "scatter", mode: "lines", x: D.per.x, y: D.per.y, connectgaps: false, line: { color: NEUTRAL, width: 2 },
        customdata: D.per.cov, name: "PER(최근 4분기)",
        hovertemplate: "%{x|%Y-%m-%d} PER %{y:.1f}배<br>실적 있는 종목 시총 비중 %{customdata:.0%}<extra></extra>",
      }], layout({ hovermode: "closest", yaxis: { ticksuffix: "배" }, shapes: fwdShapes, annotations: fwdAnn }), CFG);
    } else {
      perEl.className += " empty"; perEl.style.height = "auto";
      perEl.textContent = "PER을 계산할 실적이 아직 없습니다.";
    }

    // (5) 시차 분석
    var lagEl = document.getElementById("lag");
    var L = D.lag;
    if (L.length && L.some(function (r) { return r.corr != null; })) {
      Plotly.react(lagEl, [{
        type: "bar", x: L.map(function (r) { return r.tick; }), y: L.map(function (r) { return r.corr; }),
        marker: { color: L.map(function (r) { return r.corr >= 0 ? UP : DOWN; }) },
        text: L.map(function (r) { return r.corr == null ? "" : r.corr.toFixed(2); }), textposition: "outside", cliponaxis: false,
        customdata: L.map(function (r) { return [r.desc, r.n]; }),
        hovertemplate: "%{customdata[0]}<br>상관계수 %{y:.2f} · 표본 %{customdata[1]}개<extra></extra>",
      }], layout({
        hovermode: "closest", margin: { l: 44, r: 10, t: 16, b: 50 },
        yaxis: { range: [-1.1, 1.1], zeroline: true, zerolinecolor: "#9a9a9a", dtick: 0.5 },
        xaxis: { type: "category", tickangle: 0, tickfont: { size: 12, color: "#444" },
          title: { text: "← 주가가 늦게 · 시차(분기) · 주가가 먼저 →", font: { size: 11, color: "#666" } } },
      }), CFG);
    } else {
      lagEl.className += " empty"; lagEl.style.height = "auto";
      lagEl.textContent = "시차 분석에 쓸 분기 표본이 부족합니다.";
    }
  }

  // 표 제목을 누르면 정렬(숫자는 data-v 값으로, 빈 값은 항상 맨 아래)
  function sortable() {
    Array.prototype.forEach.call(document.querySelectorAll("table.sortable"), function (t) {
      Array.prototype.forEach.call(t.querySelectorAll("th.sort"), function (th) {
        th.onclick = function () {
          var col = +th.dataset.col, desc = !th.classList.contains("desc");
          Array.prototype.forEach.call(t.querySelectorAll("th.sort"), function (h) { h.classList.remove("asc", "desc"); });
          th.classList.add(desc ? "desc" : "asc");
          var body = t.tBodies[0], rows = Array.prototype.slice.call(body.rows);
          rows.sort(function (a, b) {
            var x = a.cells[col].dataset.v, y = b.cells[col].dataset.v;
            if (x == null) return y == null ? 0 : 1;
            if (y == null) return -1;
            var nx = parseFloat(x), ny = parseFloat(y), r;
            r = (isNaN(nx) || isNaN(ny)) ? x.localeCompare(y, "ko") : nx - ny;
            return desc ? -r : r;
          });
          rows.forEach(function (r) { body.appendChild(r); });
        };
      });
    });
  }
  document.addEventListener("DOMContentLoaded", sortable);
  if (document.readyState !== "loading") sortable();

  window.SM = { overview: overview, sector: sector };
})();

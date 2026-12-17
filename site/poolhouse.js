(function () {
  "use strict";
  var NS = "http://www.w3.org/2000/svg";
  var svg = document.getElementById("scene");
  var L = {
    caust: document.getElementById("caustics"),
    palmsBack: document.getElementById("palmsBack"),
    palmsFront: document.getElementById("palmsFront"),
    routes: document.getElementById("routes"),
    ripples: document.getElementById("ripples"),
    floats: document.getElementById("floats"),
    agents: document.getElementById("agents"),
    dots: document.getElementById("dots"),
  };
  var house = document.getElementById("house");
  var tok = document.getElementById("tok");
  var doorText = document.getElementById("doorText");
  var pipe = document.getElementById("pipeLine");
  var statusEl = document.getElementById("status");
  var buttons = Array.prototype.slice.call(
    document.querySelectorAll(".toggle button"),
  );

  var C = {
    ink: "#1d2a35",
    card: "#fffaf1",
    coral: "#e8613c",
    lav: "#9a8cf2",
    yellow: "#f5c84b",
    mint: "#7fcfa4",
    hole: "#2aa2b4",
  };
  var SERVERS = [
    { name: "GitHub", kind: "ring", x: 605, y: 471 },
    { name: "Sentry", kind: "buoy", x: 762, y: 574 },
    { name: "Context7", kind: "lilo", x: 832, y: 448 },
  ];
  var AGENTS = [
    { name: "Claude Code 1", y: 398, color: C.coral },
    { name: "Claude Code 2", y: 458, color: C.lav },
    { name: "Codex", y: 518, color: C.yellow },
    { name: "Hermes", y: 578, color: C.mint },
    { name: "Night job", y: 638, color: "#ffffff" },
  ];
  var ROWS = [432, 516, 598];
  var JIT = [
    [4, -6, 3],
    [-5, 5, -4],
    [6, 2, -6],
    [-3, -5, 4],
    [2, 6, -2],
  ];
  var DOOR = { x: 406, y: 330 };
  var PIPE_END = { x: 594, y: 392 };
  var SPEED = 390;

  var state = { mode: "shared", count: 5 };
  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var visible = true,
    epoch = 0,
    active = 0;
  var refs,
    timers = { auto: null, nc: null, req: null, toast: null };

  function el(tag, attrs, parent) {
    var e = document.createElementNS(NS, tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function clear(g) {
    while (g.firstChild) g.removeChild(g.firstChild);
  }
  function r(n) {
    return Math.round(n * 10) / 10;
  }

  /* ---------- static decoration ---------- */
  function waves() {
    var ys = [392, 416, 442, 468, 496, 524, 552, 580, 608];
    ys.forEach(function (y, i) {
      var d = "M380 " + y + " q15 -5 30 0";
      for (var k = 0; k < 23; k++) d += " t30 0";
      el(
        "path",
        {
          d: d,
          class: "caust" + (i % 2 ? " b" : ""),
          fill: "none",
          stroke: "#fff",
          "stroke-width": 2,
          opacity: i % 2 ? 0.16 : 0.26,
          "stroke-linecap": "round",
        },
        L.caust,
      );
    });
  }
  function palm(layer, x, base, h, lean, s) {
    var tx = x + lean,
      ty = base - h;
    el(
      "path",
      {
        d:
          "M" +
          x +
          " " +
          base +
          " Q " +
          (x + lean * 0.15) +
          " " +
          (base - h * 0.55) +
          " " +
          tx +
          " " +
          ty,
        fill: "none",
        stroke: C.ink,
        "stroke-width": 12 * s,
        "stroke-linecap": "round",
      },
      layer,
    );
    el(
      "path",
      {
        d:
          "M" +
          x +
          " " +
          base +
          " Q " +
          (x + lean * 0.15) +
          " " +
          (base - h * 0.55) +
          " " +
          tx +
          " " +
          ty,
        fill: "none",
        stroke: "#9a6c4c",
        "stroke-width": 7 * s,
        "stroke-linecap": "round",
      },
      layer,
    );
    var g = el(
      "g",
      { transform: "translate(" + tx + " " + ty + ") scale(" + s + ")" },
      layer,
    );
    var f = el(
      "g",
      {
        class: "fronds",
        style: "animation-delay:-" + (Math.random() * 6).toFixed(2) + "s",
      },
      g,
    );
    var leaf = "M0 0 Q 34 -26 82 4 Q 40 -6 0 0Z";
    [
      [-28, "#2f6b55"],
      [6, "#3c7d63"],
      [38, "#2f6b55"],
    ].forEach(function (a) {
      el(
        "path",
        {
          d: leaf,
          transform: "rotate(" + a[0] + ")",
          fill: a[1],
          stroke: C.ink,
          "stroke-width": 2,
          "stroke-linejoin": "round",
        },
        f,
      );
      el(
        "path",
        {
          d: leaf,
          transform: "scale(-1 1) rotate(" + (a[0] + 6) + ")",
          fill: a[1],
          stroke: C.ink,
          "stroke-width": 2,
          "stroke-linejoin": "round",
        },
        f,
      );
    });
    el(
      "path",
      {
        d: leaf,
        transform: "rotate(-82) scale(.8)",
        fill: "#3c7d63",
        stroke: C.ink,
        "stroke-width": 2,
      },
      f,
    );
    el(
      "circle",
      {
        cx: -5,
        cy: 6,
        r: 6,
        fill: "#7a5238",
        stroke: C.ink,
        "stroke-width": 1.5,
      },
      f,
    );
    el(
      "circle",
      {
        cx: 6,
        cy: 7,
        r: 6,
        fill: "#7a5238",
        stroke: C.ink,
        "stroke-width": 1.5,
      },
      f,
    );
  }

  /* ---------- floats (servers) ---------- */
  function shape(g, kind) {
    if (kind === "ring") {
      el(
        "ellipse",
        { cy: 13, rx: 62, ry: 11, fill: "#0b5468", opacity: 0.28 },
        g,
      );
      el(
        "ellipse",
        { rx: 60, ry: 23, fill: C.lav, stroke: C.ink, "stroke-width": 2.5 },
        g,
      );
      el(
        "ellipse",
        {
          cy: -1,
          rx: 25,
          ry: 8.5,
          fill: C.hole,
          stroke: C.ink,
          "stroke-width": 2,
        },
        g,
      );
      el(
        "path",
        {
          d: "M-46 -7 Q-30 -19 0 -20",
          fill: "none",
          stroke: "#fff",
          "stroke-width": 4,
          "stroke-linecap": "round",
          opacity: 0.7,
        },
        g,
      );
    } else if (kind === "buoy") {
      el(
        "ellipse",
        { cy: 12, rx: 54, ry: 10, fill: "#0b5468", opacity: 0.28 },
        g,
      );
      el(
        "ellipse",
        { rx: 44, ry: 17, fill: "none", stroke: "#fff6ea", "stroke-width": 16 },
        g,
      );
      el(
        "ellipse",
        {
          rx: 44,
          ry: 17,
          fill: "none",
          stroke: C.coral,
          "stroke-width": 16,
          pathLength: 100,
          "stroke-dasharray": "12.5 12.5",
        },
        g,
      );
      el(
        "ellipse",
        { rx: 52, ry: 25, fill: "none", stroke: C.ink, "stroke-width": 2.5 },
        g,
      );
      el(
        "ellipse",
        { rx: 36, ry: 9, fill: C.hole, stroke: C.ink, "stroke-width": 2 },
        g,
      );
      el(
        "path",
        {
          d: "M-40 -12 Q-22 -22 4 -23",
          fill: "none",
          stroke: "#fff",
          "stroke-width": 3.5,
          "stroke-linecap": "round",
          opacity: 0.75,
        },
        g,
      );
    } else {
      el(
        "ellipse",
        { cy: 18, rx: 94, ry: 10, fill: "#0b5468", opacity: 0.28 },
        g,
      );
      el(
        "rect",
        {
          x: -88,
          y: -20,
          width: 176,
          height: 40,
          rx: 18,
          fill: C.mint,
          stroke: C.ink,
          "stroke-width": 2.5,
        },
        g,
      );
      [-30, 0, 30, 60].forEach(function (x) {
        el(
          "path",
          {
            d: "M" + x + " -15 V15",
            stroke: "#4c9d77",
            "stroke-width": 3,
            "stroke-linecap": "round",
          },
          g,
        );
      });
      el(
        "rect",
        {
          x: -82,
          y: -15,
          width: 38,
          height: 30,
          rx: 12,
          fill: "#bdeed4",
          stroke: C.ink,
          "stroke-width": 2,
        },
        g,
      );
      el(
        "path",
        {
          d: "M-36 -13 H74",
          stroke: "#fff",
          "stroke-width": 3,
          "stroke-linecap": "round",
          opacity: 0.6,
        },
        g,
      );
    }
  }

  function pill(g, x, y, text, fs, anchor) {
    var t = el("text", { class: "lbl", "font-size": fs }, g);
    t.textContent = text;
    var w = t.getComputedTextLength() || text.length * fs * 0.58;
    var px = fs * 0.62,
      h = fs * 1.62;
    var left = anchor === "middle" ? x - w / 2 - px : x;
    var rect = el("rect", {
      class: "pill",
      x: r(left),
      y: r(y - h / 2),
      width: r(w + px * 2),
      height: r(h),
      rx: r(h / 2),
    });
    g.insertBefore(rect, t);
    t.setAttribute("x", r(left + px));
    t.setAttribute("y", r(y + fs * 0.36));
    return w + px * 2;
  }

  function copyPos(i, j) {
    return {
      x: (j === 2 ? 525 + i * 100 : 548 + i * 94) + JIT[i][j],
      y: ROWS[j] + JIT[(i + j) % 5][(j + 1) % 3],
    };
  }

  /* ---------- build ---------- */
  function build() {
    epoch++;
    ["routes", "ripples", "floats", "agents", "dots"].forEach(function (k) {
      clear(L[k]);
    });
    active = 0;
    refs = { seg1: [], seg3: [], direct: [], copies: [], shared: [] };
    var fs = svg.clientWidth < 500 ? 30 : 24;

    // agents (chaise lounges)
    var ports = [];
    AGENTS.forEach(function (a, i) {
      var y = a.y;
      var g = el("g", { class: "agent" + (a.nc ? " newcomer" : "") }, L.agents);
      el(
        "ellipse",
        { cx: 80, cy: y + 16, rx: 46, ry: 5, fill: C.ink, opacity: 0.12 },
        g,
      );
      el(
        "path",
        {
          d:
            "M60 " +
            (y + 2) +
            " L55 " +
            (y + 15) +
            " M102 " +
            (y + 2) +
            " L107 " +
            (y + 15),
          stroke: C.ink,
          "stroke-width": 3,
          "stroke-linecap": "round",
        },
        g,
      );
      var lounge = "M44 " + (y - 30) + " L62 " + y + " L108 " + y;
      el(
        "path",
        {
          d: lounge,
          fill: "none",
          stroke: C.ink,
          "stroke-width": 13,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        },
        g,
      );
      el(
        "path",
        {
          d: lounge,
          fill: "none",
          stroke: a.color,
          "stroke-width": 8,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        },
        g,
      );
      el(
        "path",
        {
          d: "M54 " + (y - 25) + " L66 " + (y - 10) + " L99 " + (y - 10),
          fill: "none",
          stroke: C.ink,
          "stroke-width": 9,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        },
        g,
      );
      el("circle", { cx: 49, cy: y - 34, r: 8, fill: C.ink }, g);
      el(
        "path",
        {
          d: "M45 " + (y - 36) + " H55",
          stroke: C.coral,
          "stroke-width": 3,
          "stroke-linecap": "round",
        },
        g,
      );
      el(
        "path",
        {
          d: "M80 " + (y - 12) + " L90 " + (y - 28),
          stroke: C.ink,
          "stroke-width": 7,
          "stroke-linecap": "round",
        },
        g,
      );
      el(
        "path",
        {
          d: "M81 " + (y - 14) + " L89 " + (y - 26),
          stroke: "#bff0ea",
          "stroke-width": 3,
          "stroke-linecap": "round",
        },
        g,
      );
      var w = pill(g, 120, y - 16, a.name, fs, "start");
      var port = { x: 120 + w + 11, y: y - 16 };
      el("circle", { cx: port.x, cy: port.y, r: 4.5, fill: C.ink }, g);
      ports.push(port);
    });

    // routes: shared (agent -> door), water (pipe -> float), direct (agent -> own copy)
    AGENTS.forEach(function (a, i) {
      var p = ports[i];
      refs.seg1[i] = el(
        "path",
        {
          class: "route shared" + (a.nc ? " nc" : ""),
          d:
            "M" +
            p.x +
            " " +
            p.y +
            " C " +
            (p.x + 70) +
            " " +
            p.y +
            ", " +
            (DOOR.x - 40) +
            " " +
            (DOOR.y + 34) +
            ", " +
            DOOR.x +
            " " +
            DOOR.y,
        },
        L.routes,
      );
      refs.direct[i] = [];
      SERVERS.forEach(function (s, j) {
        var c = copyPos(i, j);
        refs.direct[i][j] = el(
          "path",
          {
            class: "route direct" + (a.nc ? " nc" : ""),
            d:
              "M" +
              p.x +
              " " +
              p.y +
              " C " +
              (p.x + 110) +
              " " +
              p.y +
              ", " +
              (c.x - 110) +
              " " +
              c.y +
              ", " +
              c.x +
              " " +
              c.y,
          },
          L.routes,
        );
      });
    });
    SERVERS.forEach(function (s, j) {
      refs.seg3[j] = el(
        "path",
        {
          class: "route shared water",
          d:
            "M" +
            PIPE_END.x +
            " " +
            PIPE_END.y +
            " Q " +
            r((PIPE_END.x + s.x) / 2) +
            " " +
            (Math.max(PIPE_END.y, s.y) + 26) +
            " " +
            s.x +
            " " +
            s.y,
        },
        L.routes,
      );
    });

    // copies: one per agent per server (drawn row by row so lower floats overlap)
    for (var j = 0; j < SERVERS.length; j++) {
      for (var i = 0; i < AGENTS.length; i++) {
        if (!refs.copies[i]) refs.copies[i] = [];
        var c = copyPos(i, j);
        var outer = el(
          "g",
          { transform: "translate(" + c.x + " " + c.y + ")" },
          L.floats,
        );
        var inner = el(
          "g",
          {
            class: "copy" + (AGENTS[i].nc ? " nc" : ""),
            style: "transition-delay:" + (i * 3 + j) * 28 + "ms",
          },
          outer,
        );
        inner.style.setProperty("--dx", SERVERS[j].x - c.x + "px");
        inner.style.setProperty("--dy", SERVERS[j].y - c.y + "px");
        var bob = el(
          "g",
          {
            class: "bob",
            style: "animation-delay:-" + (Math.random() * 3.6).toFixed(2) + "s",
          },
          inner,
        );
        var hitw = el("g", {}, bob);
        shape(el("g", { transform: "scale(.58)" }, hitw), SERVERS[j].kind);
        refs.copies[i][j] = { hit: hitw, x: c.x, y: c.y };
      }
    }

    // shared floats: one per server, labelled
    SERVERS.map(function (s, j) {
      return j;
    })
      .sort(function (a, b) {
        return SERVERS[a].y - SERVERS[b].y;
      })
      .forEach(function (j) {
        var s = SERVERS[j];
        var outer = el(
          "g",
          { transform: "translate(" + s.x + " " + s.y + ")" },
          L.floats,
        );
        var inner = el(
          "g",
          {
            class: "shared-f",
            style: "transition-delay:" + (300 + j * 90) + "ms",
          },
          outer,
        );
        var bob = el(
          "g",
          {
            class: "bob",
            style: "animation-delay:-" + (Math.random() * 3.6).toFixed(2) + "s",
          },
          inner,
        );
        var hitw = el("g", {}, bob);
        shape(hitw, s.kind);
        pill(bob, 0, -46, s.name, j === 2 ? Math.min(fs, 25) : fs, "middle");
        refs.shared[j] = { hit: hitw, x: s.x, y: s.y };
      });
  }

  const plus = document.querySelector("#plus"),
    minus = document.querySelector("#minus"),
    toggle = document.querySelector("#pause");
  let paused = false;
  function render() {
    ++epoch;
    active = 0;
    clear(L.dots);
    clear(L.ripples);
    const shared = state.mode === "shared",
      n = state.count;
    svg.classList.toggle("mode-before", !shared);
    svg.classList.toggle("mode-shared", shared);
    doorText.textContent = shared ? "OPEN" : "CLOSED";
    buttons.forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.mode === state.mode)),
    );
    [...L.agents.children].forEach((g, i) => {
      g.classList.toggle("off", i >= n);
      refs.seg1[i].classList.toggle("off", i >= n);
      refs.direct[i].forEach((path) => path.classList.toggle("off", i >= n));
      refs.copies[i].forEach((copy) =>
        copy.hit.parentNode.parentNode.classList.toggle("off", i >= n),
      );
    });
    plus.disabled = n === AGENTS.length;
    minus.disabled = n === 1;
    document.getElementById("sessions").textContent =
      n + " session" + (n === 1 ? "" : "s");
    statusEl.classList.toggle("shared", shared);
    statusEl.innerHTML =
      '<span class="icon"></span>' +
      (shared
        ? (n > 1 ? n * 3 + " processes → " : "") +
          "<b>3 MCP servers + 1 gateway</b>"
        : "<b>" + n * 3 + " server processes</b> · 3 per session");
    if (running()) trip();
  }
  function running() {
    return visible && !document.hidden && !reduced && !paused;
  }
  function wait(ms, ep) {
    return new Promise(function (res) {
      setTimeout(function () {
        res(ep === epoch);
      }, ms);
    });
  }
  function along(path, rev, dot, ep) {
    return new Promise(function (res) {
      var len = path.getTotalLength(),
        dur = Math.max(220, (len / SPEED) * 1000),
        t0 = null;
      function place(k) {
        var p = path.getPointAtLength((rev ? 1 - k : k) * len);
        dot.setAttribute(
          "transform",
          "translate(" + r(p.x) + " " + r(p.y) + ")",
        );
      }
      place(0);
      function frame(ts) {
        if (ep !== epoch) {
          res(false);
          return;
        }
        if (t0 === null) t0 = ts;
        var k = Math.min(1, (ts - t0) / dur);
        place(k);
        if (k < 1) requestAnimationFrame(frame);
        else res(true);
      }
      requestAnimationFrame(frame);
    });
  }
  function hit(f, scale) {
    f.hit.classList.remove("hit");
    void f.hit.getBoundingClientRect();
    f.hit.classList.add("hit");
    var g = el(
      "g",
      {
        transform:
          "translate(" + f.x + " " + (f.y + 4) + ") scale(" + scale + ")",
      },
      L.ripples,
    );
    el("ellipse", { class: "ripple", rx: 50, ry: 17 }, g);
    setTimeout(function () {
      g.remove();
    }, 1050);
  }
  function flashHouse() {
    house.classList.add("flash");
    tok.classList.add("on");
    clearTimeout(timers.flash);
    clearTimeout(timers.tok);
    timers.flash = setTimeout(function () {
      house.classList.remove("flash");
    }, 360);
    timers.tok = setTimeout(function () {
      tok.classList.remove("on");
    }, 700);
  }

  async function trip() {
    var pick = [];
    AGENTS.forEach(function (a, i) {
      if (i < state.count) pick.push(i);
    });
    var i = pick[Math.floor(Math.random() * pick.length)];
    var j = Math.floor(Math.random() * SERVERS.length);
    var ep = epoch;
    var dot = el("g", { class: "dot" }, L.dots);
    el("circle", { r: 7 }, dot);
    active++;
    try {
      if (state.mode === "shared") {
        if (!(await along(refs.seg1[i], false, dot, ep))) return;
        dot.setAttribute("opacity", 0);
        flashHouse();
        if (!(await wait(300, ep))) return;
        dot.setAttribute("opacity", 1);
        if (!(await along(pipe, false, dot, ep))) return;
        if (!(await along(refs.seg3[j], false, dot, ep))) return;
        hit(refs.shared[j], 1);
        dot.classList.add("res");
        if (!(await wait(170, ep))) return;
        if (!(await along(refs.seg3[j], true, dot, ep))) return;
        if (!(await along(pipe, true, dot, ep))) return;
        dot.setAttribute("opacity", 0);
        if (!(await wait(180, ep))) return;
        dot.setAttribute("opacity", 1);
        await along(refs.seg1[i], true, dot, ep);
      } else {
        if (!(await along(refs.direct[i][j], false, dot, ep))) return;
        hit(refs.copies[i][j], 0.6);
        dot.classList.add("res");
        if (!(await wait(170, ep))) return;
        await along(refs.direct[i][j], true, dot, ep);
      }
    } finally {
      if (dot.parentNode) dot.parentNode.removeChild(dot);
      if (ep === epoch) active = Math.max(0, active - 1);
    }
  }
  function tick() {
    if (running() && active < 7) trip();
  }

  function updateMotion() {
    paused = toggle.getAttribute("aria-pressed") === "true";
    reduced = mq.matches;
    svg.classList.toggle("stopped", paused || reduced);
    toggle.setAttribute(
      "aria-label",
      paused ? "Resume animation" : "Pause animation",
    );
    if (!running()) {
      ++epoch;
      active = 0;
      clear(L.dots);
      clear(L.ripples);
      tok.classList.remove("on");
      house.classList.remove("flash");
    }
  }
  var mq = matchMedia("(prefers-reduced-motion: reduce)");
  mq.addEventListener("change", updateMotion);
  toggle.onclick = () => {
    toggle.setAttribute("aria-pressed", String(!paused));
    updateMotion();
  };
  buttons.forEach(
    (b) =>
      (b.onclick = () => {
        state.mode = b.dataset.mode;
        render();
      }),
  );
  plus.onclick = () => {
    state.count = Math.min(5, state.count + 1);
    render();
  };
  minus.onclick = () => {
    state.count = Math.max(1, state.count - 1);
    render();
  };
  if ("IntersectionObserver" in window)
    new IntersectionObserver((entries) => {
      visible = entries[0].isIntersecting;
      updateMotion();
    }).observe(svg);
  document.addEventListener("visibilitychange", updateMotion);
  let small = svg.clientWidth < 500;
  new ResizeObserver(() => {
    if (small !== svg.clientWidth < 500) {
      small = !small;
      build();
      render();
    }
  }).observe(svg);
  waves();
  palm(L.palmsBack, 616, 338, 206, 16, 1);
  palm(L.palmsBack, 262, 330, 150, -14, 0.8);
  palm(L.palmsFront, 978, 350, 250, -30, 1.1);
  const demo = document.querySelector(".demo");
  let previewTimer;
  function cancelPreview() {
    clearTimeout(previewTimer);
    previewTimer = null;
  }
  ["pointerdown", "focusin", "keydown", "click"].forEach((event) =>
    demo.addEventListener(event, cancelPreview, { capture: true }),
  );
  mq.addEventListener("change", () => {
    if (reduced && previewTimer) {
      cancelPreview();
      state.mode = "shared";
      render();
    }
  });
  if (!reduced) {
    state.mode = "before";
    previewTimer = setTimeout(() => {
      previewTimer = null;
      state.mode = "shared";
      render();
    }, 2600);
  }
  build();
  updateMotion();
  render();
  setInterval(tick, 1020);
  const access = {
    reviewer: [
      [1, 1, 0],
      "Compare a pull request with the error reported in Sentry.",
    ],
    planner: [
      [1, 0, 1],
      "Check a GitHub issue against the latest library docs.",
    ],
    builder: [
      [1, 1, 1],
      "Trace an error from Sentry to the code and check the API docs.",
    ],
  };
  const modes = [...document.querySelectorAll("[data-role]")];
  function selectRole(key) {
    const [rules, note] = access[key];
    modes.forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.role === key)),
    );
    document.querySelectorAll(".tools").forEach((t, i) => {
      t.classList.toggle("unavailable", !rules[i]);
      t.querySelector(".allowed").textContent = rules[i]
        ? "✓ Allowed"
        : "No access";
    });
    document.querySelector("#job").textContent = note;
  }
  modes.forEach((b) => (b.onclick = () => selectRole(b.dataset.role)));
  selectRole("reviewer");
  const steps = [...document.querySelectorAll("[data-step]")];
  const choices = [...document.querySelectorAll(".pick input")];
  const byId = (id) => document.getElementById(id);
  const advance = byId("next"),
    copyBtn = byId("copyBtn");
  const server = byId("server");
  const recipes = {
    github: [
      "GitHub",
      "Share the official GitHub server in read-only mode. Two agents can review the same pull request without launching separate copies.",
      "“List the open pull requests in my repository and summarize the newest one.”",
    ],
    context7: [
      "Context7",
      "Give your agents current library docs. The local Context7 server runs with Node.js and supports public lookups without an API key.",
      "“Use Context7 to look up how to define a route in FastAPI.”",
    ],
    sentry: [
      "Sentry",
      "Use the Sentry CLI to share one signed-in account. Choose a project that all your agents should be able to access.",
      "“Which unresolved issue in my Sentry project has the most events?”",
    ],
    linear: [
      "Streamlinear",
      "This recipe shares a local Streamlinear process. Already using Linear’s hosted MCP? Keep that connection direct.",
      "“Find ENG-123 in Linear. What’s its title and status?”",
    ],
    custom: [
      "custom server",
      "Start with the included Python check-in server. Swap its command for your own stateless stdio server when you’re ready.",
      "“Call check_in with guest set to Sam. What process ID replied?”",
    ],
  };
  function clientSnippets(key) {
    const url = "http://127.0.0.1:18790/servers/" + key + "/mcp";
    return {
      claude: [
        ".mcp.json",
        JSON.stringify(
          {
            mcpServers: {
              [key]: {
                type: "http",
                url,
                headers: { Authorization: "Bearer ${POOLHOUSE_CLAUDE}" },
              },
            },
          },
          null,
          2,
        ),
      ],
      codex: [
        "~/.codex/config.toml",
        "[mcp_servers." +
          key +
          ']\nurl = "' +
          url +
          '"\nbearer_token_env_var = "POOLHOUSE_CODEX"',
      ],
      hermes: [
        "~/.hermes/config.yaml",
        "mcp_servers:\n  " +
          key +
          ':\n    url: "' +
          url +
          '"\n    headers:\n      Authorization: "Bearer ${POOLHOUSE_HERMES}"',
      ],
    };
  }
  let current = 0,
    timer;
  function showStep(i) {
    current = i;
    const key = server.value;
    const snippets = clientSnippets(key);
    const [name, blurb, prompt] = recipes[key];
    byId("serverChoice").hidden = i === 0;
    byId("recipeBlurb").textContent = blurb;
    byId("prompt").textContent = prompt;
    byId("recipeLink").textContent = name + " recipe";
    byId("recipeLink").href =
      "https://github.com/pjatx/poolhouse/blob/main/COOKBOOK.md#" + key;

    const client = choices.find((c) => c.checked).value;
    const samples = [
      [
        "Terminal · macOS or Linux",
        "git clone https://github.com/pjatx/poolhouse.git\ncd poolhouse\nuv run --locked demo.py",
        "Look for the same process ID next to builder and reviewer.",
      ],
      [
        "Terminal · poolhouse",
        "uv run --locked poolhouse.py examples/" + key + ".json",
        "Leave this terminal open. Press Ctrl-C when you’re done.",
      ],
      [
        ...snippets[client],
        "Merge this entry with your existing settings. Restart your client with POOLHOUSE_" +
          client.toUpperCase() +
          " set.",
      ],
    ];
    steps.forEach((s, k) => s.setAttribute("aria-pressed", String(k === i)));
    document
      .querySelectorAll("[data-panel]")
      .forEach((p, k) => (p.hidden = k !== i));
    advance.textContent = [
      "Next, pick a server →",
      "Next, connect a client →",
      "← Back to the demo",
    ][i];
    const [filename, code, tip] = samples[i];
    byId("filename").textContent = filename;
    byId("code").textContent = code;
    byId("tip").textContent = tip;
    clearTimeout(timer);
    copyBtn.textContent = "Copy";
  }
  steps.forEach((s, i) => (s.onclick = () => showStep(i)));
  advance.onclick = () => {
    showStep((current + 1) % 3);
    steps[current].focus({ preventScroll: true });
    document.querySelector(".steps").scrollIntoView({ block: "nearest" });
  };
  choices.forEach((c) => (c.onchange = () => showStep(2)));
  server.onchange = () => showStep(current);
  showStep(0);
  copyBtn.onclick = async () => {
    let ok = false;
    if (location.protocol !== "file:" && navigator.clipboard) {
      try {
        await navigator.clipboard.writeText(byId("code").textContent);
        ok = true;
      } catch {}
    }
    if (!ok) {
      const sel = window.getSelection(),
        range = document.createRange();
      range.selectNodeContents(byId("code"));
      sel.removeAllRanges();
      sel.addRange(range);
      try {
        ok = document.execCommand("copy");
      } catch {}
      if (ok) sel.removeAllRanges();
    }
    copyBtn.textContent = ok ? "Copied" : "Select & copy";
    clearTimeout(timer);
    timer = setTimeout(() => (copyBtn.textContent = "Copy"), 1800);
  };
})();

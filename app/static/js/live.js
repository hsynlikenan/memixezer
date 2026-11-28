/* Public big-screen scoreboard: polls /live/<token>/data.json and re-renders with textContent only. */
(function () {
  "use strict";
  var t = window.t || function (k, p) { return p ? k.replace(/\{(\w+)\}/g, function (m, n) { return n in p ? p[n] : m; }) : k; };
  var root = document.getElementById("live");
  if (!root) return;

  var endpoint = root.dataset.endpoint;
  var seconds = Math.min(30, Math.max(15, Number(root.dataset.interval) || 20));
  var table = document.getElementById("live-table");
  var tbody = table.tBodies[0];
  var hiddenMsg = document.getElementById("live-hidden");
  var emptyMsg = document.getElementById("live-empty");
  var eventEl = document.getElementById("live-event");
  var dot = document.getElementById("live-dot");
  var stateEl = document.getElementById("live-state");
  var updated = document.getElementById("live-updated");
  var timer = null;
  var inflight = false;
  var prev = {};

  Array.prototype.forEach.call(tbody.rows, function (tr) {
    prev[tr.cells[1].textContent] = tr.cells[3].textContent;
  });

  function cell(text, cls) {
    var td = document.createElement("td");
    if (cls) td.className = cls;
    td.textContent = text;
    return td;
  }

  function render(data) {
    var hidden = !!data.hidden;
    var entries = data.entries || [];
    hiddenMsg.classList.toggle("hidden", !hidden);
    table.classList.toggle("hidden", hidden);
    emptyMsg.classList.toggle("hidden", hidden || entries.length > 0);
    eventEl.textContent = data.event ? data.event.title : "";

    var frozen = !!data.frozen_at;
    dot.classList.toggle("is-frozen", frozen);
    stateEl.textContent = frozen ? t("Frozen") : t("Live");

    var frag = document.createDocumentFragment();
    var next = {};
    entries.forEach(function (e) {
      var score = Number(e.score).toLocaleString(document.documentElement.lang === "az" ? "az-AZ" : "en-US");
      var tr = document.createElement("tr");
      if (e.rank <= 3) tr.className = "top-" + e.rank;
      if (prev[e.name] !== undefined && prev[e.name] !== score) tr.classList.add("is-changed");
      tr.appendChild(cell(e.rank, "num"));
      tr.appendChild(cell(e.name, "name"));
      tr.appendChild(cell(e.solves, "num"));
      tr.appendChild(cell(score, "num score"));
      frag.appendChild(tr);
      next[e.name] = score;
    });
    tbody.textContent = "";
    tbody.appendChild(frag);
    prev = next;

    var now = new Date();
    updated.textContent = t("Updated {time} UTC · every {seconds} seconds", { time: now.toISOString().slice(11, 19), seconds: seconds });
  }

  function poll() {
    if (inflight || document.hidden) return;
    inflight = true;
    fetch(endpoint, { headers: { "Accept": "application/json" }, credentials: "omit", cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(render)
      .catch(function () { updated.textContent = t("Connection lost · retrying…"); })
      .then(function () { inflight = false; });
  }

  function start() { if (!timer) timer = setInterval(poll, seconds * 1000); }
  function stop() { clearInterval(timer); timer = null; }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) stop();
    else { poll(); start(); }
  });
  start();
})();

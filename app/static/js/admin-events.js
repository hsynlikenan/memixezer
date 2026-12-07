/* Admin-only live countdowns for events. Polls the admin status endpoint and ticks every second. */
(function () {
  "use strict";
  var script = document.getElementById("admin-events-js");
  var url = script && script.getAttribute("data-status-url");
  var nodes = document.querySelectorAll(".event-countdown[data-event-id]");
  if (!nodes.length) return;
  var state = {}; // id -> {remaining, status, at}
  Array.prototype.forEach.call(nodes, function (n) {
    var r = n.getAttribute("data-remaining");
    state[n.getAttribute("data-event-id")] = {
      remaining: r === "" ? null : parseInt(r, 10),
      status: n.getAttribute("data-status") || "",
      at: Date.now()
    };
  });
  function fmt(sec) {
    sec = Math.max(0, Math.floor(sec));
    var d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
    var pad = function (x) { return (x < 10 ? "0" : "") + x; };
    return (d ? d + "d " : "") + pad(h) + ":" + pad(m) + ":" + pad(s);
  }
  function render() {
    Array.prototype.forEach.call(nodes, function (n) {
      var st = state[n.getAttribute("data-event-id")];
      if (!st || st.remaining === null) { n.textContent = "—"; return; }
      var left = st.remaining;
      if (st.status === "running") left -= (Date.now() - st.at) / 1000;
      n.textContent = fmt(left);
      n.classList.toggle("is-paused", st.status === "paused");
      n.classList.toggle("is-low", st.status === "running" && left <= 300);
    });
  }
  var reloadPending = false;
  function poll() {
    if (!url || document.hidden) return;
    fetch(url, { credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !data.events) return;
        var seen = {};
        data.events.forEach(function (e) {
          var id = String(e.id); seen[id] = true;
          var old = state[id];
          if (old && old.status && old.status !== e.status && !reloadPending) { reloadPending = true; window.location.reload(); }
          state[id] = { remaining: e.remaining, status: e.status, at: Date.now() };
        });
        // An event that disappeared from the list has finished: refresh so the row shows it.
        Object.keys(state).forEach(function (id) {
          if (!seen[id] && state[id].status && state[id].status !== "finished" && !reloadPending) { reloadPending = true; window.location.reload(); }
        });
        render();
      })
      .catch(function () {});
  }
  render();
  setInterval(render, 1000);
  setInterval(poll, 15000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) poll(); });
})();

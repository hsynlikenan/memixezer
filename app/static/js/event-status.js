/* Event status banner: polls the server for the status only (never a time) and updates
   the banner without a reload. When the status changes, pages that depend on it reload. */
(function () {
  "use strict";
  var banner = document.querySelector("[data-event-status]");
  if (!banner) return;
  var url = banner.getAttribute("data-status-url");
  var label = banner.querySelector("[data-event-label]");
  var title = banner.querySelector("[data-event-title]");
  var msg = banner.querySelector("[data-event-message]");
  var status = banner.getAttribute("data-event-status");
  var INTERVAL = 10000;

  function apply(d) {
    if (!d || !d.status) { banner.hidden = true; return; }
    banner.hidden = false;
    if (title) title.textContent = d.title || "";
    if (label) label.textContent = d.label || "";
    if (msg) {
      msg.textContent = d.message || "";
      msg.classList.toggle("is-hidden", !d.message);
    }
    if (d.status !== status) {
      banner.classList.remove("event-banner--" + status);
      banner.classList.add("event-banner--" + d.status);
      banner.setAttribute("data-event-status", d.status);
      var prev = status;
      status = d.status;
      document.dispatchEvent(new CustomEvent("ctf:event-status", { detail: { status: d.status, previous: prev } }));
    }
  }

  function poll() {
    if (document.hidden) return;
    fetch(url, { credentials: "same-origin", cache: "no-store", headers: { "Accept": "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d) apply(d); })
      .catch(function () {});
  }
  setInterval(poll, INTERVAL);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) poll(); });
})();

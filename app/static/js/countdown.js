/* Event countdown banner: ticks once a second, reloads when the event ends. */
(function () {
  "use strict";
  var t = window.t || function (k, p) { return p ? k.replace(/\{(\w+)\}/g, function (m, n) { return n in p ? p[n] : m; }) : k; };
  var banner = document.querySelector("[data-countdown]");
  if (!banner) return;
  var end = Date.parse(banner.getAttribute("data-countdown"));
  var out = banner.querySelector("[data-countdown-out]");
  if (!out || isNaN(end)) return;

  var endedOnLoad = end <= Date.now();  // server hasn't caught up yet: don't reload-loop

  function pad(n) { return n < 10 ? "0" + n : String(n); }

  function render() {
    var left = Math.max(0, Math.floor((end - Date.now()) / 1000));
    var d = Math.floor(left / 86400), h = Math.floor(left % 86400 / 3600);
    var m = Math.floor(left % 3600 / 60), s = left % 60;
    out.textContent = (d ? t("{n}d", { n: d }) + " " : "") + pad(h) + ":" + pad(m) + ":" + pad(s);
    banner.classList.toggle("is-urgent", left <= 300);
    if (left === 0) {
      clearInterval(timer);
      if (!endedOnLoad) setTimeout(function () { window.location.reload(); }, 6000);
    }
  }
  var timer = setInterval(render, 1000);
  render();
})();

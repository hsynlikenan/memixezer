/* Submit cooldown: one submission per N seconds (the server enforces it; this only shows it).
 *
 * Any element with data-cooldown="<seconds>" starts locked for that long on page load.
 * Other scripts call window.ctfCooldown(el, seconds) after a submit, or with the Retry-After of a
 * 429 reply. Buttons show "Wait {n}s"; when the time is up the original label comes back and the
 * element is re-enabled, unless el.ctfCanEnable is a function that returns false (e.g. a solved
 * challenge or a closed event).
 */
(function () {
  "use strict";
  var t = window.t || function (k, p) { return p ? k.replace(/\{(\w+)\}/g, function (m, n) { return n in p ? p[n] : m; }) : k; };
  var meta = document.querySelector('meta[name="submit-cooldown"]');
  var WINDOW = meta ? parseInt(meta.getAttribute("content"), 10) || 0 : 0;

  function label(el, text) {
    if (el.tagName === "BUTTON") el.textContent = text;
    else if (el.tagName === "INPUT" && /^(submit|button)$/i.test(el.type)) el.value = text;
  }
  function original(el) {
    return el.tagName === "INPUT" ? el.value : el.textContent;
  }

  function cooldown(el, secs) {
    if (!el) return;
    secs = Math.ceil(Number(secs));
    if (!(secs > 0)) secs = WINDOW;
    if (!(secs > 0)) return;
    if (el._ctfTimer) clearInterval(el._ctfTimer);
    else el._ctfLabel = original(el);
    var until = Date.now() + secs * 1000;
    el.classList.add("is-cooling");
    function tick() {
      var left = Math.ceil((until - Date.now()) / 1000);
      if (left <= 0) {
        clearInterval(el._ctfTimer);
        el._ctfTimer = null;
        el.classList.remove("is-cooling");
        label(el, el._ctfLabel);
        el.removeAttribute("aria-live");
        el.disabled = typeof el.ctfCanEnable === "function" ? !el.ctfCanEnable() : false;
        return;
      }
      el.disabled = true; // re-asserted every tick so other code cannot unlock it early
      label(el, t("Wait {n}s", { n: left }));
    }
    el.setAttribute("aria-live", "polite");
    el._ctfTimer = setInterval(tick, 250);
    tick();
  }

  // Seconds to wait from a 429 reply: JSON retry_after, else the Retry-After header.
  cooldown.retryAfter = function (resp, data) {
    var n = data && Number(data.retry_after);
    if (!(n > 0) && resp && resp.headers) n = parseInt(resp.headers.get("Retry-After"), 10);
    return n > 0 ? n : WINDOW;
  };
  cooldown.window = WINDOW;
  window.ctfCooldown = cooldown;

  function boot() {
    document.querySelectorAll("[data-cooldown]").forEach(function (el) {
      var n = parseInt(el.getAttribute("data-cooldown"), 10);
      if (n > 0) cooldown(el, n);
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();

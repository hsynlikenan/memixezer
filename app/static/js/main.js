/* Global UI: mobile nav, flash messages, confirm prompts. */
(function () {
  "use strict";
  var t = window.t || function (k, p) { return p ? k.replace(/\{(\w+)\}/g, function (m, n) { return n in p ? p[n] : m; }) : k; };

  // Mobile burger menu
  var burger = document.getElementById("burger");
  var links = document.getElementById("nav-links");
  if (burger && links) {
    burger.addEventListener("click", function () {
      var open = links.classList.toggle("is-open");
      burger.classList.toggle("is-open", open);
      burger.setAttribute("aria-expanded", open ? "true" : "false");
    });
    links.addEventListener("click", function (e) {
      if (e.target.closest("a")) {
        links.classList.remove("is-open");
        burger.classList.remove("is-open");
        burger.setAttribute("aria-expanded", "false");
      }
    });
  }

  // Flash messages: dismiss button + auto-hide after 6s
  function dismiss(flash) {
    if (!flash || flash.dataset.leaving) return;
    flash.dataset.leaving = "1";
    flash.classList.add("is-leaving");
    setTimeout(function () { flash.remove(); }, 300);
  }
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-dismiss]");
    if (btn) dismiss(btn.closest(".flash"));
  });
  document.querySelectorAll(".flash").forEach(function (f) {
    setTimeout(function () { dismiss(f); }, 6000);
  });

  // Forms with data-confirm ask before submitting
  document.addEventListener("submit", function (e) {
    var msg = e.target.getAttribute && e.target.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) e.preventDefault();
  });

  // Copy buttons: <button data-copy="#input-id" data-copied="Copied">
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-copy]");
    if (!btn) return;
    var src = document.querySelector(btn.getAttribute("data-copy"));
    if (!src) return;
    var text = src.value !== undefined ? src.value : src.textContent;
    var label = btn.textContent;
    function done() {
      btn.textContent = btn.getAttribute("data-copied") || t("Copied");
      setTimeout(function () { btn.textContent = label; }, 1800);
    }
    function fallback() {
      if (src.select) { src.focus(); src.select(); }
      try { if (document.execCommand("copy")) done(); } catch (err) { /* user can copy manually */ }
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else {
      fallback();
    }
  });
})();

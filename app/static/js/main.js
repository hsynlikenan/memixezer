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
  // File inputs with data-max-mb: name the oversized file before upload. The server enforces the same limit.
  document.addEventListener("change", function (e) {
    var el = e.target;
    if (!el || el.type !== "file" || !el.hasAttribute("data-max-mb")) return;
    var mb = parseFloat(el.getAttribute("data-max-mb")) || 0, bad = null;
    Array.prototype.forEach.call(el.files || [], function (f) { if (!bad && mb && f.size > mb * 1048576) bad = f; });
    var note = el.parentNode && el.parentNode.querySelector(".file-size-error");
    if (bad) {
      var text = t("{name} is too large (max {mb} MB).", { name: bad.name, mb: mb });
      if (!note) { note = document.createElement("p"); note.className = "file-size-error"; note.setAttribute("role", "alert"); el.parentNode.appendChild(note); }
      note.textContent = text;
      el.value = "";
    } else {
      if (note) note.remove();
    }
  });

  document.addEventListener("submit", function (e) {
    // The clicked button's own data-confirm (e.g. a "Delete" with formaction) wins over the form's.
    var by = e.submitter && e.submitter.getAttribute && e.submitter.getAttribute("data-confirm");
    var msg = by || (e.target.getAttribute && e.target.getAttribute("data-confirm"));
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

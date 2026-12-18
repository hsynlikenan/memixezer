/* Quiz page: autosave answers, upload files, reveal hints, one-question-at-a-time navigation, submit confirm. */
(function () {
  "use strict";
  var t = window.t || function (k, p) { return p ? k.replace(/\{(\w+)\}/g, function (m, n) { return n in p ? p[n] : m; }) : k; };

  var me = document.getElementById("quiz-js");
  var form = document.getElementById("quiz-form");
  if (!me || !form) return;
  var saveUrl = me.getAttribute("data-save-url");
  var oneByOne = me.getAttribute("data-one-by-one") === "1";
  var csrfMeta = document.querySelector('meta[name="csrf-token"]');
  var csrf = csrfMeta ? csrfMeta.getAttribute("content") : "";
  var questions = Array.prototype.slice.call(form.querySelectorAll(".quiz-q"));
  var countEl = document.getElementById("quiz-count");

  function post(url, body) {
    return fetch(url, {
      method: "POST", body: body, credentials: "same-origin",
      headers: { "X-CSRFToken": csrf, "Accept": "application/json" }
    }).then(function (r) {
      return r.json().catch(function () { return { ok: false, message: t("Something went wrong. Try again.") }; })
        .then(function (d) {
          d = d || {};
          d.status = r.status;
          if (r.status === 429) {
            d.ok = false;
            d.wait = cooldown.retryAfter ? cooldown.retryAfter(r, d) : 10;
            if (!d.message) d.message = t("Please wait {n} seconds before submitting again.", { n: d.wait });
          }
          return d;
        });
    }).catch(function () { return { ok: false, message: t("Network error. Try again.") }; });
  }

  // One hint / one upload per cooldown window (enforced by the server): after a request, or when
  // the server says to wait, lock every control of that kind with a live countdown.
  var cooldown = window.ctfCooldown || function () {};
  function coolAll(selector, secs) {
    form.querySelectorAll(selector).forEach(function (el) { cooldown(el, secs); });
  }

  function status(qid, msg, bad) {
    var el = form.querySelector('[data-saved-for="' + qid + '"]');
    if (!el) return;
    el.textContent = msg || "";
    el.classList.toggle("is-error", !!bad);
  }

  // ------------------------------------------------------------ answered count
  function isAnswered(q) {
    var type = q.getAttribute("data-qtype");
    if (type === "file") return !!q.querySelector(".quiz-file__current a");
    if (type === "single" || type === "multi") return !!q.querySelector("input.quiz-input:checked");
    var f = q.querySelector(".quiz-input");
    return !!(f && f.value.trim());
  }
  function answeredCount() {
    return questions.filter(isAnswered).length;
  }
  function updateCount() {
    if (countEl) countEl.textContent = t("{n} of {total} answered.", { n: answeredCount(), total: questions.length });
  }

  // ----------------------------------------------------------------- autosave
  var timers = {};
  function save(q) {
    var qid = q.getAttribute("data-qid");
    var body = new FormData();
    body.append("question_id", qid);
    var type = q.getAttribute("data-qtype");
    if (type === "single" || type === "multi") {
      q.querySelectorAll("input.quiz-input:checked").forEach(function (i) { body.append("value", i.value); });
    } else {
      var f = q.querySelector(".quiz-input");
      body.append("value", f ? f.value : "");
    }
    status(qid, t("Saving…"));
    post(saveUrl, body).then(function (d) {
      status(qid, d.ok ? t("Saved") : (d.message || t("Not saved")), !d.ok);
    });
  }
  function schedule(q, delay) {
    var qid = q.getAttribute("data-qid");
    clearTimeout(timers[qid]);
    timers[qid] = setTimeout(function () { delete timers[qid]; save(q); }, delay);
  }

  questions.forEach(function (q) {
    var type = q.getAttribute("data-qtype");
    if (type === "file") return;
    q.addEventListener("input", function (e) {
      if (!e.target.classList.contains("quiz-input")) return;
      updateCount();
      schedule(q, type === "single" || type === "multi" ? 150 : 900);
    });
    q.addEventListener("change", function (e) {
      if (!e.target.classList.contains("quiz-input")) return;
      updateCount();
      schedule(q, 150);
    });
  });

  // ------------------------------------------------------------------ uploads
  form.querySelectorAll(".quiz-file__input").forEach(function (input) {
    input.addEventListener("change", function () {
      var q = input.closest(".quiz-q");
      var qid = q.getAttribute("data-qid");
      if (!input.files || !input.files.length) return;
      var body = new FormData();
      body.append("file", input.files[0]);
      status(qid, t("Uploading…"));
      input.disabled = true;
      post(input.getAttribute("data-upload-url"), body).then(function (d) {
        input.disabled = false;
        input.value = "";
        if (d.wait) coolAll(".quiz-file__input", d.wait);
        if (!d.ok) { status(qid, d.message || t("Upload failed."), true); return; }
        coolAll(".quiz-file__input");
        status(qid, t("Saved"));
        var cur = form.querySelector('[data-file-for="' + qid + '"]');
        if (cur) {
          cur.textContent = t("Uploaded:") + " ";
          var a = document.createElement("a");
          a.href = d.url;
          a.textContent = d.name;
          cur.appendChild(a);
        }
        updateCount();
      });
    });
  });

  // -------------------------------------------------------------------- hints
  form.querySelectorAll(".quiz-hint__btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var ask = btn.getAttribute("data-ask");
      if (ask && !window.confirm(ask)) return;
      btn.disabled = true;
      post(btn.getAttribute("data-hint-url"), new FormData()).then(function (d) {
        if (!d.ok) {
          btn.disabled = false;
          if (d.wait) coolAll(".quiz-hint__btn", d.wait);
          window.alert(d.message || t("Something went wrong. Try again."));
          return;
        }
        var p = document.createElement("p");
        p.className = "notice quiz-hint__text";
        var s = document.createElement("strong");
        s.textContent = t("Hint:");
        p.appendChild(s);
        p.appendChild(document.createTextNode(" " + d.hint));
        btn.parentNode.replaceChild(p, btn);
        coolAll(".quiz-hint__btn");
      });
    });
  });

  // ------------------------------------------------- multiple hints (paid, server-recorded)
  form.querySelectorAll(".hint__unlock").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var cost = parseInt(btn.getAttribute("data-cost"), 10) || 0;
      var ask = cost > 0 ? t("This hint costs {n} points.", { n: cost }) + "\n" + t("Open it?")
                         : t("This hint is free. Open it?");
      if (!window.confirm(ask)) return;
      var box = btn.closest(".hint");
      var msg = box ? box.querySelector(".hint__msg") : null;
      if (msg) msg.textContent = "";
      btn.disabled = true;
      post(btn.getAttribute("data-hint-url"), new FormData()).then(function (d) {
        if (!d.ok) {
          btn.disabled = false;
          if (d.wait) coolAll(".hint__unlock", d.wait);
          if (msg) msg.textContent = d.message || t("Could not open the hint. Try again.");
          return;
        }
        var p = document.createElement("p");
        p.className = "hint__text";
        p.textContent = d.hint || "";
        btn.parentNode.replaceChild(p, btn);
        if (box) box.classList.add("is-open");
        if (msg) msg.remove();
        coolAll(".hint__unlock");
      });
    });
  });

  // ------------------------------------------------------- one question at a time
  var nav = document.getElementById("quiz-nav");
  var prev = document.getElementById("quiz-prev");
  var next = document.getElementById("quiz-next");
  var pos = document.getElementById("quiz-pos");
  var current = 0;
  function show(i) {
    current = Math.max(0, Math.min(questions.length - 1, i));
    questions.forEach(function (q, k) { q.classList.toggle("hidden", k !== current); });
    if (prev) prev.disabled = current === 0;
    if (next) next.disabled = current === questions.length - 1;
    if (pos) pos.textContent = t("Question {n} of {total}", { n: current + 1, total: questions.length });
  }
  if (oneByOne && questions.length > 1 && nav) {
    nav.classList.remove("hidden");
    prev.addEventListener("click", function () { show(current - 1); questions[current].scrollIntoView({ block: "start" }); });
    next.addEventListener("click", function () { show(current + 1); questions[current].scrollIntoView({ block: "start" }); });
    show(0);
  }

  // ------------------------------------------------------------------- submit
  form.addEventListener("submit", function (e) {
    var n = answeredCount();
    var msg = (form.getAttribute("data-ask") || "") + "\n" + t("{n} of {total} answered.", { n: n, total: questions.length });
    if (!window.confirm(msg)) { e.preventDefault(); return; }
    Object.keys(timers).forEach(function (k) { clearTimeout(timers[k]); });
  });

  updateCount();
})();

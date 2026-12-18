/* Challenge board: client-side filtering, detail modal, AJAX flag submission. */
(function () {
  "use strict";
  var t = window.t || function (k, p) { return p ? k.replace(/\{(\w+)\}/g, function (m, n) { return n in p ? p[n] : m; }) : k; };

  var csrfMeta = document.querySelector('meta[name="csrf-token"]');
  var csrf = csrfMeta ? csrfMeta.getAttribute("content") : "";

  // ---------------------------------------------------------------- filtering
  var filters = document.getElementById("filters");
  var selCat = document.getElementById("f-category");
  var selDiff = document.getElementById("f-difficulty");
  var reset = document.getElementById("f-reset");
  var count = document.getElementById("f-count");
  var empty = document.getElementById("cards-empty");
  var cards = Array.prototype.slice.call(document.querySelectorAll(".ch-card"));

  function applyFilters(updateUrl) {
    var cat = selCat ? selCat.value : "";
    var diff = selDiff ? selDiff.value : "";
    var shown = 0;
    cards.forEach(function (card) {
      var ok = (!cat || card.dataset.category === cat) && (!diff || card.dataset.difficulty === diff);
      card.classList.toggle("hidden", !ok);
      if (ok) shown++;
    });
    if (count) count.textContent = t("{shown} of {total} challenges", { shown: shown, total: cards.length });
    if (empty) empty.classList.toggle("hidden", shown !== 0);
    if (reset) reset.classList.toggle("is-active", !!(cat || diff));
    if (updateUrl && window.history && history.replaceState) {
      var params = new URLSearchParams();
      if (cat) params.set("category", cat);
      if (diff) params.set("difficulty", diff);
      var qs = params.toString();
      history.replaceState(null, "", window.location.pathname + (qs ? "?" + qs : ""));
    }
  }

  if (filters) {
    filters.addEventListener("submit", function (e) { e.preventDefault(); applyFilters(true); });
    filters.querySelectorAll('button[type="submit"]').forEach(function (b) { b.hidden = true; });
  }
  if (selCat) selCat.addEventListener("change", function () { applyFilters(true); });
  if (selDiff) selDiff.addEventListener("change", function () { applyFilters(true); });
  if (reset) reset.addEventListener("click", function (e) {
    e.preventDefault();
    if (selCat) selCat.value = "";
    if (selDiff) selDiff.value = "";
    applyFilters(true);
  });
  applyFilters(false);

  // -------------------------------------------------------------------- modal
  var modal = document.getElementById("ch-modal");
  if (!modal) return;
  var dialog = modal.querySelector(".modal__dialog");
  var mMeta = document.getElementById("m-meta");
  var mTitle = document.getElementById("m-title");
  var mDesc = document.getElementById("m-desc");
  var mFile = document.getElementById("m-file");
  var mFiles = document.getElementById("m-files");
  var mProgress = document.getElementById("m-progress");

  function renderFiles(files) {
    if (!mFiles) return;
    mFiles.textContent = "";
    (files || []).forEach(function (f) {
      var li = document.createElement("li");
      li.className = "file-list__item";
      var name = document.createElement("span");
      name.className = "file-list__name";
      name.textContent = f.name;
      var size = document.createElement("span");
      size.className = "file-list__size";
      size.textContent = f.size_h;
      var a = document.createElement("a");
      a.className = "btn btn--outline btn--sm";
      a.href = f.url;
      a.setAttribute("download", "");
      a.textContent = t("Download");
      a.setAttribute("aria-label", t("Download {name}", { name: f.name }));
      li.appendChild(name); li.appendChild(size); li.appendChild(a);
      mFiles.appendChild(li);
    });
    mFiles.hidden = !(files && files.length);
  }

  function showProgress(found, total) {
    if (!mProgress) return;
    if (!total || total < 2) { mProgress.hidden = true; return; }
    mProgress.textContent = t("{n}/{m} flags found", { n: found, m: total });
    mProgress.hidden = false;
  }
  var mHints = document.getElementById("m-hints");
  var mForm = document.getElementById("m-form");
  var mFlag = document.getElementById("m-flag");
  var mResult = document.getElementById("m-result");
  var mSubmit = mForm ? mForm.querySelector('button[type="submit"]') : null;

  var current = null;      // card element currently open
  var lastFocus = null;
  var requestSeq = 0;

  function setResult(text, state) {
    mResult.textContent = text || "";
    mResult.classList.remove("is-ok", "is-bad");
    if (state) mResult.classList.add(state);
  }

  function setSolved(solved) {
    mFlag.disabled = solved;
    if (mSubmit) mSubmit.disabled = solved;
    mForm.classList.toggle("is-solved", solved);
    if (solved) {
      mFlag.value = "";
      mFlag.placeholder = t("Solved");
    } else {
      mFlag.placeholder = "flag{…}";
    }
  }

  function renderDescription(text) {
    // Plain text with paragraph breaks; never inject HTML.
    mDesc.textContent = "";
    String(text || "").split(/\n{2,}/).forEach(function (para) {
      var p = document.createElement("p");
      var lines = para.split("\n");
      lines.forEach(function (line, i) {
        if (i) p.appendChild(document.createElement("br"));
        p.appendChild(document.createTextNode(line));
      });
      mDesc.appendChild(p);
    });
  }

  // ---------------------------------------------------------- manual answers
  var mAnswer = document.getElementById("m-answer");
  var mAnswerForm = document.getElementById("m-answer-form");
  var mAnswerResult = document.getElementById("m-answer-result");
  var mAnswers = document.getElementById("m-answers");
  var mAnswersTitle = document.getElementById("m-answers-title");
  var mAnswerSubmit = mAnswerForm ? mAnswerForm.querySelector('button[type="submit"]') : null;
  var STATUS_LABEL = { pending: "Pending", approved: "Approved", rejected: "Rejected" };

  function setAnswerResult(text, state) {
    if (!mAnswerResult) return;
    mAnswerResult.textContent = text || "";
    mAnswerResult.classList.remove("is-ok", "is-bad");
    if (state) mAnswerResult.classList.add(state);
  }

  function resetAnswers() {
    if (!mAnswer) return;
    mAnswer.hidden = true;
    if (mAnswerForm) mAnswerForm.reset();
    if (mAnswerSubmit) mAnswerSubmit.disabled = false;
    setAnswerResult("");
    renderAnswers([]);
  }

  function renderAnswers(list) {
    if (!mAnswers) return;
    mAnswers.textContent = "";
    var pending = false;
    (list || []).forEach(function (a) {
      if (a.status === "pending") pending = true;
      var li = document.createElement("li");
      li.className = "my-answer my-answer--" + a.status;
      var head = document.createElement("div");
      head.className = "my-answer__head";
      var st = document.createElement("span");
      st.className = "my-answer__status my-answer__status--" + a.status;
      st.textContent = t(STATUS_LABEL[a.status] || a.status);
      if (a.status === "approved") st.textContent += " · " + t("{points} points", { points: a.points || 0 });
      var when = document.createElement("span");
      when.className = "my-answer__when";
      when.textContent = a.created_at || "";
      head.appendChild(st); head.appendChild(when);
      li.appendChild(head);
      if (a.comment) {
        var c = document.createElement("p");
        c.className = "my-answer__comment";
        c.textContent = t("Reviewer comment") + ": " + a.comment;
        li.appendChild(c);
      }
      if (a.files && a.files.length) {
        var ul = document.createElement("ul");
        ul.className = "file-list my-answer__files";
        a.files.forEach(function (f) {
          var fi = document.createElement("li");
          fi.className = "file-list__item";
          var n = document.createElement("span"); n.className = "file-list__name"; n.textContent = f.name;
          var z = document.createElement("span"); z.className = "file-list__size"; z.textContent = f.size_h;
          var d = document.createElement("a"); d.className = "btn btn--outline btn--sm"; d.href = f.url;
          d.setAttribute("download", ""); d.textContent = t("Download");
          fi.appendChild(n); fi.appendChild(z); fi.appendChild(d);
          ul.appendChild(fi);
        });
        li.appendChild(ul);
      }
      mAnswers.appendChild(li);
    });
    if (mAnswersTitle) mAnswersTitle.hidden = !(list && list.length);
    if (mAnswerForm) mAnswerForm.hidden = pending;
    if (pending) setAnswerResult(t("Your answer is waiting for review."), "is-ok");
  }

  function loadAnswers(card, seq) {
    fetch(card.dataset.answersUrl, { headers: { "Accept": "application/json" }, credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (d) { if (seq === requestSeq && card === current) renderAnswers(d.answers); })
      .catch(function () { /* the list is optional; the form still works */ });
  }

  function openModal(card) {
    current = card;
    lastFocus = document.activeElement;
    var seq = ++requestSeq;

    mMeta.textContent = t(card.dataset.category) + " · " + t(card.dataset.difficulty);
    mTitle.textContent = t("Loading…");
    mDesc.textContent = "";
    mFile.hidden = true;
    renderFiles([]);
    showProgress(0, 0);
    renderHints([], card, seq);
    setResult("");
    resetAnswers();
    mForm.hidden = false;
    setSolved(card.classList.contains("is-solved"));
    if (card.classList.contains("is-solved")) setResult(t("You already solved this one."), "is-ok");
    applyEventState();

    modal.classList.add("is-open");
    modal.setAttribute("aria-hidden", "false");
    document.body.classList.add("has-modal");
    setTimeout(function () { (mFlag.disabled ? dialog : mFlag).focus(); }, 60);

    fetch(card.dataset.detailUrl, { headers: { "Accept": "application/json" }, credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (d) {
        if (seq !== requestSeq) return;
        mMeta.textContent = t(d.category) + " · " + t(d.difficulty) + " · " + d.points + " " + t("pts");
        mTitle.textContent = d.title;
        renderDescription(d.description);
        renderHints(d.hints, card, seq);
        if (d.has_file) {
          mFile.href = card.dataset.fileUrl;
          mFile.textContent = t("Download {name}", { name: d.file_name || t("file") });
          mFile.hidden = false;
        }
        renderFiles(d.files);
        if (d.flag_mode === "all" && !d.solved) showProgress(d.flag_found, d.flag_total);
        mForm.hidden = d.accepts_flags === false;
        if (d.accepts_answers && card.dataset.answerUrl && mAnswer) {
          mAnswer.hidden = false;
          loadAnswers(card, seq);
        }
        if (d.solved) {
          card.classList.add("is-solved");
          setSolved(true);
          setResult(t("You already solved this one."), "is-ok");
        }
      })
      .catch(function () {
        if (seq !== requestSeq) return;
        mTitle.textContent = t("Could not load challenge");
        setResult(t("Please refresh the page and try again."), "is-bad");
      });
  }

  function closeModal() {
    if (!modal.classList.contains("is-open")) return;
    requestSeq++;
    modal.classList.remove("is-open");
    modal.setAttribute("aria-hidden", "true");
    document.body.classList.remove("has-modal");
    current = null;
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }

  cards.forEach(function (card) {
    card.addEventListener("click", function () { openModal(card); });
  });
  modal.addEventListener("click", function (e) {
    if (e.target === modal || e.target.closest("[data-close]")) closeModal();
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closeModal();
  });

  // ------------------------------------------------------------------ hints
  // Each hint shows its number and cost; the text is fetched only after the player confirms the
  // price. Opened hints come back with the detail JSON, so they stay visible after a reload.
  function hintCost(n) { return n > 0 ? t("{n} pts", { n: n }) : t("Free"); }

  function hintText(box, text) {
    var p = document.createElement("p");
    p.className = "hint__text";
    p.textContent = text;
    box.appendChild(p);
  }

  function hintButton(h, box, card, seq) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn--outline btn--sm hint__unlock";
    btn.textContent = t("Open hint");
    var msg = document.createElement("p");
    msg.className = "hint__msg";
    msg.setAttribute("role", "status");
    btn.ctfCanEnable = function () { return eventOpen; };
    btn.addEventListener("click", function () {
      var cost = Number(h.cost) || 0;
      var ask = cost > 0 ? t("This hint costs {n} points.", { n: cost }) + "\n" + t("Open it?")
                         : t("This hint is free. Open it?");
      if (!window.confirm(ask)) return;
      btn.disabled = true;
      msg.textContent = "";
      var url = (card.dataset.hintUrl || "").replace(/\/hints\/0\/unlock$/, "/hints/" + h.id + "/unlock");
      fetch(url, { method: "POST", credentials: "same-origin",
                   headers: { "Accept": "application/json", "X-CSRFToken": csrf } })
        .then(function (r) {
          return r.json().catch(function () { return {}; }).then(function (d) { return { r: r, d: d }; });
        })
        .then(function (x) {
          if (seq !== requestSeq) return;
          if (x.r.ok && x.d.ok) {
            btn.remove();
            msg.remove();
            box.classList.add("is-open");
            hintText(box, x.d.hint || "");
            if (hintsCooldown) hintsCooldown.dataset.until = String(Date.now() + 1000 * cooldownWindow());
            Array.prototype.forEach.call(mHints.querySelectorAll(".hint__unlock"), function (b) {
              cooldownBtn(b, cooldownWindow());
            });
            return;
          }
          msg.textContent = x.d.message || t("Could not open the hint. Try again.");
          if (x.r.status === 429) { cooldownBtn(btn, x.d.retry_after || x.r.headers.get("Retry-After")); return; }
          btn.disabled = false;
        })
        .catch(function () {
          if (seq !== requestSeq) return;
          msg.textContent = t("Could not open the hint. Try again.");
          btn.disabled = false;
        });
    });
    box.appendChild(btn);
    box.appendChild(msg);
    var left = remainingHintCooldown();
    if (left > 0) cooldownBtn(btn, left);
    else if (!eventOpen) btn.disabled = true;
  }

  // The hint cooldown is shared by every hint of the page (server scope "ctf-hint").
  var hintsCooldown = mHints;
  function cooldownWindow() {
    var meta = document.querySelector('meta[name="submit-cooldown"]');
    return meta ? parseInt(meta.getAttribute("content"), 10) || 0 : 0;
  }
  function remainingHintCooldown() {
    if (!hintsCooldown) return 0;
    var until = Number(hintsCooldown.dataset.until || 0);
    return until > Date.now() ? Math.ceil((until - Date.now()) / 1000) : 0;
  }
  if (mHints) {
    var initial = parseInt(mHints.dataset.hintWait || "0", 10) || 0;
    if (initial > 0) mHints.dataset.until = String(Date.now() + initial * 1000);
  }

  function renderHints(list, card, seq) {
    if (!mHints) return;
    mHints.textContent = "";
    list = list || [];
    mHints.hidden = !list.length;
    if (!list.length) return;
    var head = document.createElement("h3");
    head.className = "hint-list__title";
    head.textContent = t("Hints");
    mHints.appendChild(head);
    list.forEach(function (h) {
      var box = document.createElement("div");
      box.className = "hint" + (h.unlocked ? " is-open" : "");
      var top = document.createElement("div");
      top.className = "hint__head";
      var name = document.createElement("strong");
      name.textContent = t("Hint {n}", { n: h.number });
      var price = document.createElement("span");
      price.className = "hint__cost";
      price.textContent = hintCost(Number(h.cost) || 0);
      top.appendChild(name);
      top.appendChild(price);
      box.appendChild(top);
      if (h.unlocked || typeof h.text === "string") hintText(box, h.text || "");
      else if (card.dataset.hintUrl) hintButton(h, box, card, seq);
      mHints.appendChild(box);
    });
  }

  // -------------------------------------------------------------- submission
  function shake() {
    dialog.classList.remove("shake");
    void dialog.offsetWidth; // restart animation
    dialog.classList.add("shake");
  }
  dialog.addEventListener("animationend", function () { dialog.classList.remove("shake"); });

  // One submission per cooldown window (enforced by the server): show the countdown on the button.
  // When it ends, the button only comes back if the event is open (and, for flags, not solved).
  var cd = window.ctfCooldown || function () {};
  function cooldownBtn(btn, secs) { if (btn) cd(btn, secs); }
  if (mSubmit) mSubmit.ctfCanEnable = function () {
    return eventOpen && !(current && current.classList.contains("is-solved"));
  };
  if (mAnswerSubmit) mAnswerSubmit.ctfCanEnable = function () { return eventOpen; };

  mForm.addEventListener("submit", function (e) {
    e.preventDefault();
    if (!current) return;
    var flag = mFlag.value.trim();
    if (!flag) { setResult(t("Enter a flag first."), "is-bad"); shake(); mFlag.focus(); return; }

    var card = current;
    var body = new FormData();
    body.append("flag", flag);
    if (mSubmit) mSubmit.disabled = true;
    setResult(t("Checking…"));

    fetch(card.dataset.submitUrl, {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: { "X-CSRFToken": csrf, "Accept": "application/json" }
    })
      .then(function (r) {
        if (r.status === 429) return r.json().catch(function () { return {}; }).then(function (d) {
          var wait = cd.retryAfter ? cd.retryAfter(r, d) : 10;
          throw { message: d.message || t("Please wait {n} seconds before submitting again.", { n: wait }), wait: wait };
        });
        if (r.status === 403) return r.json().then(function (d) { throw { message: d.message }; });
        if (r.status === 400) throw { message: t("Your session expired. Refresh the page and try again.") };
        if (!r.ok) throw { message: t("Something went wrong (HTTP {status}).", { status: r.status }) };
        return r.json();
      })
      .then(function (d) {
        if (card !== current) return;
        if (d.correct && d.partial) {
          setResult(d.message, "is-ok");
          showProgress(d.progress, d.total);
          if (mSubmit) mSubmit.disabled = false;
          cooldownBtn(mSubmit);
          mFlag.value = "";
          mFlag.focus();
        } else if (d.correct) {
          showProgress(0, 0);
          setResult(d.message || t("Correct!"), "is-ok");
          card.classList.add("is-solved");
          setSolved(true);
        } else {
          setResult(d.message || t("Incorrect flag."), "is-bad");
          shake();
          if (mSubmit) mSubmit.disabled = false;
          cooldownBtn(mSubmit);
          mFlag.select();
        }
      })
      .catch(function (err) {
        if (card !== current) return;
        setResult((err && err.message) || t("Network error. Try again."), "is-bad");
        shake();
        if (mSubmit) mSubmit.disabled = false;
        if (err && err.wait) cooldownBtn(mSubmit, err.wait);
      });
  });
  if (mAnswerForm) mAnswerForm.addEventListener("submit", function (e) {
    e.preventDefault();
    if (!current || !current.dataset.answerUrl) return;
    var card = current;
    var body = new FormData(mAnswerForm);
    var files = mAnswerForm.querySelector('input[type="file"]');
    var hasText = String(body.get("writeup") || "").trim() !== "";
    if (!hasText && !(files && files.files.length)) {
      setAnswerResult(t("Add a write-up or at least one file."), "is-bad");
      return;
    }
    if (mAnswerSubmit) mAnswerSubmit.disabled = true;
    setAnswerResult(t("Uploading…"));
    fetch(card.dataset.answerUrl, {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: { "X-CSRFToken": csrf, "Accept": "application/json" }
    })
      .then(function (r) {
        if (r.status === 429) return r.json().catch(function () { return {}; }).then(function (d) {
          var wait = cd.retryAfter ? cd.retryAfter(r, d) : 10;
          throw { message: d.message || t("Please wait {n} seconds before submitting again.", { n: wait }), wait: wait };
        });
        if (r.status === 413) throw { message: t("The files are too large.") };
        return r.json().catch(function () { return {}; }).then(function (d) {
          if (r.status === 400 && !d.message) throw { message: t("Your session expired. Refresh the page and try again.") };
          if (!r.ok) throw { message: d.message || t("Something went wrong (HTTP {status}).", { status: r.status }) };
          return d;
        });
      })
      .then(function (d) {
        if (card !== current) return;
        mAnswerForm.reset();
        if (mAnswerSubmit) mAnswerSubmit.disabled = false;
        cooldownBtn(mAnswerSubmit);
        setAnswerResult(d.message || t("Answer sent. An admin will review it."), "is-ok");
        loadAnswers(card, requestSeq);
      })
      .catch(function (err) {
        if (card !== current) return;
        setAnswerResult((err && err.message) || t("Network error. Try again."), "is-bad");
        if (mAnswerSubmit) mAnswerSubmit.disabled = false;
        if (err && err.wait) cooldownBtn(mAnswerSubmit, err.wait);
      });
  });
  // Event status changes arrive from event-status.js (light polling). When the event is not
  // running, lock the submit buttons but keep whatever the competitor typed; the server rejects
  // submissions anyway, this only gives a clear message without a page reload.
  var banner = document.querySelector("[data-event-status]");
  var eventOpen = !banner || banner.getAttribute("data-event-status") === "running";
  function closedText() { return t("The event has ended."); }
  function applyEventState() {
    var solved = current && current.classList.contains("is-solved");
    if (mSubmit) mSubmit.disabled = !eventOpen || !!solved;
    if (mAnswerSubmit) mAnswerSubmit.disabled = !eventOpen;
    if (!eventOpen) {
      if (!solved) setResult(closedText(), "is-bad");
      setAnswerResult(closedText(), "is-bad");
    }
  }
  document.addEventListener("ctf:event-status", function (e) {
    var status = e.detail && e.detail.status;
    var wasOpen = eventOpen;
    eventOpen = status === "running";
    if (!current) return;
    applyEventState();
    if (eventOpen && !wasOpen) { setResult(""); setAnswerResult(""); }
  });
})();

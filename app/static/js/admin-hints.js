/* Admin event page: load "who opened which hint" from the JSON endpoint and render it as a table.
   Text goes in through textContent only, so user names and titles cannot inject markup. */
(function () {
  "use strict";
  var btn = document.getElementById("hint-unlocks-load");
  var out = document.getElementById("hint-unlocks-out");
  var msg = document.getElementById("hint-unlocks-msg");
  if (!btn || !out) return;
  var t = window.t || function (k, p) { return p ? k.replace(/\{(\w+)\}/g, function (m, n) { return n in p ? p[n] : m; }) : k; };

  function cell(row, text, tag) {
    var c = document.createElement(tag || "td");
    c.textContent = text == null ? "" : String(text);
    row.appendChild(c);
    return c;
  }

  function when(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    return isNaN(d.getTime()) ? iso : d.toLocaleString();
  }

  function render(list) {
    out.textContent = "";
    if (!list.length) {
      msg.textContent = t("No one has opened a hint in this event yet.");
      out.hidden = true;
      return;
    }
    msg.textContent = t("{n} hints opened.", { n: list.length });
    var table = document.createElement("table");
    table.className = "table";
    var head = document.createElement("tr");
    [t("User"), t("Item"), t("Hint"), t("Cost"), t("IP"), t("Time")].forEach(function (h) { cell(head, h, "th"); });
    var thead = document.createElement("thead");
    thead.appendChild(head);
    table.appendChild(thead);
    var body = document.createElement("tbody");
    list.forEach(function (u) {
      var row = document.createElement("tr");
      cell(row, u.username);
      cell(row, (u.item_kind === "question" ? t("Question") : t("Challenge")) + ": " + (u.item_title || ("#" + u.item_id)));
      cell(row, "#" + u.hint_id);
      cell(row, u.cost_charged);
      cell(row, u.ip || "");
      cell(row, when(u.created_at));
      body.appendChild(row);
    });
    table.appendChild(body);
    out.appendChild(table);
    out.hidden = false;
  }

  btn.addEventListener("click", function () {
    btn.disabled = true;
    msg.textContent = t("Loading…");
    fetch(btn.getAttribute("data-url"), { credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) { render((d && d.unlocks) || []); })
      .catch(function () { msg.textContent = t("Could not load the list. Try again."); })
      .then(function () { btn.disabled = false; });
  });
})();

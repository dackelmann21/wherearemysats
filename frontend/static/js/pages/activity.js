// Activity log page (FEAT-LOG-1): who changed what and when. Read-only, except
// "Clear log…" (FEAT-LOG-2): the user removes all entries or those before a UTC
// day after typing CLEAR; the server then writes one ACTIVITY_LOG_CLEARED entry.
window.ActivityPage = (function () {
  var PAGE = 50;
  var root = null;
  var filters = { category: "", action: "", from: "", to: "", q: "" };
  var offset = 0;
  var actions = [];

  function utc(iso) {
    // "2026-12-11T10:20:30.123+00:00" -> "2026-12-11 10:20:30"
    var s = String(iso || "");
    return s.length >= 19 ? s.slice(0, 10) + " " + s.slice(11, 19) : s;
  }

  function label(code) {
    return String(code || "").toLowerCase().replace(/_/g, " ").replace(/^./, function (c) { return c.toUpperCase(); });
  }

  function value(v) {
    if (v === null || v === undefined || v === "") return "–";
    if (Array.isArray(v)) return v.map(value).join(", ");
    if (typeof v === "object") return JSON.stringify(v);
    return String(v);
  }

  // Shortened TXID/outpoint/address with the full value in the title and a
  // copy button (FIX-UI-10); IDs stay as they are.
  function shortRef(ref) {
    var s = String(ref);
    if (/^[0-9a-f]{64}:\d+$/.test(s)) return Fmt.shortOutpoint(s);
    if (/^[0-9a-f]{64}$/.test(s)) return Fmt.shortTxid(s, 10);
    if (s.length > 24) return Fmt.shortAddress(s);
    return s;
  }

  function isAddress(type, ref) {
    return type === "ADDRESS" && !/\s/.test(ref) && ref.length >= 14;
  }

  // object_ref -> link to the object's page, where one exists.
  function objectHtml(e) {
    var ref = e.object_ref;
    if (ref === null || ref === undefined || ref === "") return '<span class="hint">–</span>';
    var type = e.object_type || "";
    var text = Fmt.esc(shortRef(ref));
    var full = Fmt.esc(ref);
    var link = text;
    if (type === "TRACE" && /^\d+$/.test(ref)) {
      link = '<a href="#trace?id=' + encodeURIComponent(ref) + '" title="Open trace #' + full + '">#' + text + "</a>";
    } else if (type === "ACQUISITION" && /^\d+$/.test(ref)) {
      link = '<a href="#records?acquisition_id=' + encodeURIComponent(ref) + '" title="Open Acquisition #' + full + '">#' + text + "</a>";
    } else if (type === "OUTPOINT" && /^[0-9a-f]{64}:\d+$/.test(ref)) {
      link = '<a href="#" class="activity-outpoint" data-outpoint="' + full + '" title="' + full + '">' + text + "</a>";
    } else if (isAddress(type, ref) && window.App && App.openAddress) {
      link = '<a href="#" class="activity-address" data-address="' + full + '" title="' + full + '">' + text + "</a>";
    } else if (text !== full) {
      link = '<span title="' + full + '">' + text + "</span>";
    }
    var copy = text !== full ? Fmt.copyBtn(ref, type === "ADDRESS" ? "address" : "value") : "";
    return '<span class="activity-type">' + Fmt.esc(label(type)) + "</span> " +
      '<span class="mono">' + link + "</span>" + copy;
  }

  function changeHtml(e) {
    var oldV = e.old_value || {}, newV = e.new_value || {};
    var keys = [];
    Object.keys(oldV).concat(Object.keys(newV)).forEach(function (k) {
      if (k !== "phase" && keys.indexOf(k) < 0) keys.push(k);
    });
    if (!keys.length) return '<span class="hint">–</span>';
    return keys.map(function (k) {
      var hasOld = Object.prototype.hasOwnProperty.call(oldV, k) && e.old_value;
      var hasNew = Object.prototype.hasOwnProperty.call(newV, k) && e.new_value;
      var text = hasOld && hasNew ? value(oldV[k]) + " → " + value(newV[k])
        : hasNew ? value(newV[k]) : value(oldV[k]) + " → –";
      return '<div class="activity-change"><span class="hint">' + Fmt.esc(label(k)) + ":</span> " +
        '<span class="mono">' + Fmt.esc(text) + "</span></div>";
    }).join("");
  }

  function resultHtml(e) {
    if (e.result === "OK") return '<span class="chip chip-ready">OK</span>';
    if (e.result === "FAILED") return '<span class="chip chip-failed">Failed</span>';
    if (e.new_value && e.new_value.phase === "START") return '<span class="chip chip-ignored">Started</span>';
    return '<span class="hint">–</span>';
  }

  function row(e) {
    return "<tr>" +
      '<td class="mono nowrap">' + Fmt.esc(utc(e.created_at)) + "</td>" +
      '<td><span class="badge activity-cat-' + Fmt.esc(e.category) + '">' + (e.category === "JOB" ? "Job" : "User") + "</span></td>" +
      '<td><div class="activity-action mono">' + Fmt.esc(e.action) + '</div><div class="hint">' + Fmt.esc(e.summary) + "</div></td>" +
      "<td>" + objectHtml(e) + "</td>" +
      "<td>" + changeHtml(e) + "</td>" +
      "<td>" + resultHtml(e) + "</td>" +
      "</tr>";
  }

  function filterBar() {
    var options = ['<option value="">All actions</option>'].concat(actions.map(function (a) {
      return '<option value="' + Fmt.esc(a) + '"' + (a === filters.action ? " selected" : "") + ">" + Fmt.esc(a) + "</option>";
    }));
    function cat(v, t) { return '<option value="' + v + '"' + (filters.category === v ? " selected" : "") + ">" + t + "</option>"; }
    return '<form class="activity-filters" id="activity-filters">' +
      '<label>Category <select name="category">' + cat("", "All") + cat("USER", "User actions") + cat("JOB", "Background runs") + "</select></label>" +
      '<label>Action <select name="action">' + options.join("") + "</select></label>" +
      '<label>From (UTC) <input type="date" name="from" value="' + Fmt.esc(filters.from) + '"></label>' +
      '<label>To (UTC) <input type="date" name="to" value="' + Fmt.esc(filters.to) + '"></label>' +
      '<label>Object <input type="search" name="q" placeholder="TXID, outpoint, address or ID" value="' + Fmt.esc(filters.q) + '"></label>' +
      '<button class="btn small primary" type="submit">Apply</button>' +
      '<button class="btn small" type="button" id="activity-reset">Reset</button>' +
      "</form>";
  }

  function query() {
    var p = new URLSearchParams({ offset: String(offset), limit: String(PAGE) });
    Object.keys(filters).forEach(function (k) { if (filters[k]) p.set(k, filters[k]); });
    return p.toString();
  }

  function load() {
    var el = root;
    var list = el.querySelector("#activity-list");
    list.innerHTML = '<div class="loading"><span class="spinner"></span>Loading activity…</div>';
    API.activity(query()).then(function (data) {
      if (root !== el) return;
      var known = actions.join(",");
      actions = data.actions || [];
      if (actions.join(",") !== known) {
        el.querySelector("#activity-filter-slot").innerHTML = filterBar();
        wire(el);
      }
      if (!data.items.length) {
        list.innerHTML = '<div class="panel hint">No activity matches these filters.</div>';
        return;
      }
      var last = data.offset + data.items.length;
      list.innerHTML =
        '<table class="data activity-table"><thead><tr><th>Time (UTC)</th><th>Category</th><th>Action</th>' +
        "<th>Object</th><th>Old → new</th><th>Result</th></tr></thead><tbody>" +
        data.items.map(row).join("") + "</tbody></table>" +
        '<div class="activity-pager"><button class="btn small" id="activity-prev"' + (data.offset > 0 ? "" : " disabled") + ">Newer</button>" +
        '<span class="hint">' + (data.offset + 1) + "–" + last + " of " + data.total + "</span>" +
        '<button class="btn small" id="activity-next"' + (last < data.total ? "" : " disabled") + ">Older</button></div>";
      Fmt.bindCopy(list);
      list.querySelector("#activity-prev").onclick = function () { offset = Math.max(0, offset - PAGE); load(); };
      list.querySelector("#activity-next").onclick = function () { offset += PAGE; load(); };
      list.querySelectorAll(".activity-outpoint").forEach(function (a) {
        a.addEventListener("click", function (ev) {
          ev.preventDefault();
          var s = a.dataset.outpoint, i = s.lastIndexOf(":");
          App.openOutpoint(s.slice(0, i), Number(s.slice(i + 1)));
        });
      });
      list.querySelectorAll(".activity-address").forEach(function (a) {
        a.addEventListener("click", function (ev) { ev.preventDefault(); App.openAddress(a.dataset.address); });
      });
    }).catch(function (err) {
      if (root !== el) return;
      list.innerHTML = '<div class="panel error">' + Fmt.esc(err.message || "Activity could not be loaded.") + "</div>";
    });
  }

  function wire(el) {
    var form = el.querySelector("#activity-filters");
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      ["category", "action", "from", "to", "q"].forEach(function (k) { filters[k] = (form.elements[k].value || "").trim(); });
      offset = 0;
      load();
    });
    el.querySelector("#activity-reset").onclick = function () {
      filters = { category: "", action: "", from: "", to: "", q: "" };
      offset = 0;
      el.querySelector("#activity-filter-slot").innerHTML = filterBar();
      wire(el);
      load();
    };
  }

  // ------------------------------------------------------------ clear (FEAT-LOG-2)

  var CONFIRM_WORD = "CLEAR";

  function todayUtc() {
    return new Date().toISOString().slice(0, 10);
  }

  // "2026-12-11" -> "2026-12-10" (UTC calendar, no time zone involved).
  function dayBefore(day) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(day || ""));
    if (!m) return null;
    var d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
    if (isNaN(d.getTime()) || d.toISOString().slice(0, 10) !== day) return null;
    d.setUTCDate(d.getUTCDate() - 1);
    return d.toISOString().slice(0, 10);
  }

  // Count preview through the existing read API: "before D" = up to the day before D.
  function previewQuery(scope, day) {
    if (scope === "all") return "offset=0&limit=1";
    var to = scope === "before" ? dayBefore(day) : null;
    return to ? "offset=0&limit=1&to=" + to : null;
  }

  // Request body, or null while the dialog is incomplete (button disabled).
  function clearRequest(scope, day, confirm) {
    if (confirm !== CONFIRM_WORD) return null;
    if (scope === "all") return { scope: "all", confirm: CONFIRM_WORD };
    if (scope === "before" && dayBefore(day)) return { scope: "before", before: day, confirm: CONFIRM_WORD };
    return null;
  }

  function entriesText(n) {
    return n === 1 ? "1 entry" : n + " entries";
  }

  // The boundary of "Entries before" (FEAT-LOG-2b): the start of the UTC day.
  function boundaryText(day) {
    return "before 00:00 UTC on " + day;
  }

  // Shown above the list after clearing; a warning when the file could not be
  // compacted (removed content may still be in free space of the file).
  function clearNoticeHtml(res) {
    var text = "Activity log cleared: " + entriesText((res && res.removed) || 0) + " removed.";
    if (res && res.file_compacted === false) {
      return '<div class="alert warn">' + Fmt.esc(text) + " The database file could not be compacted right now " +
        "(it is busy), so removed content may still be present in its free space. Clear again later to retry.</div>";
    }
    return '<div class="alert ok">' + Fmt.esc(text) + "</div>";
  }

  function clearDialogHtml() {
    return '<form id="activity-clear-form" class="activity-clear">' +
      '<label class="activity-clear-choice"><input type="radio" name="scope" value="all" checked> All entries</label>' +
      '<label class="activity-clear-choice"><input type="radio" name="scope" value="before"> Entries before 00:00 UTC on ' +
      '<input type="date" name="before" value="' + todayUtc() + '"></label>' +
      '<p id="activity-clear-preview" class="hint">Counting entries…</p>' +
      '<div class="alert warn">This cannot be undone. Backups and VM snapshots taken earlier still contain the removed entries.</div>' +
      '<p class="hint">One entry "Activity log cleared" with the number of removed entries stays in the log.</p>' +
      '<label class="activity-clear-confirm">Type <strong class="mono">' + CONFIRM_WORD + '</strong> to confirm ' +
      '<input type="text" name="confirm" autocomplete="off" spellcheck="false"></label>' +
      '<div id="activity-clear-error"></div>' +
      '<div class="activity-clear-actions">' +
      '<button class="btn small" type="button" id="activity-clear-cancel">Cancel</button>' +
      '<button class="btn small danger" type="submit" id="activity-clear-submit" disabled>Clear log</button>' +
      "</div></form>";
  }

  function openClearDialog() {
    App.modal("Clear activity log", clearDialogHtml());
    var form = document.getElementById("activity-clear-form");
    var preview = document.getElementById("activity-clear-preview");
    var submit = document.getElementById("activity-clear-submit");
    var errorBox = document.getElementById("activity-clear-error");
    var seq = 0;
    var busy = false;

    function scope() { return form.elements.scope.value; }
    function day() { return (form.elements.before.value || "").trim(); }
    function body() { return clearRequest(scope(), day(), form.elements.confirm.value.trim()); }
    function update() { submit.disabled = busy || !body(); }

    function count() {
      var q = previewQuery(scope(), day());
      var mine = ++seq;
      if (!q) { preview.textContent = "Choose a valid date."; update(); return; }
      preview.textContent = "Counting entries…";
      API.activity(q).then(function (data) {
        if (mine !== seq) return;
        preview.textContent = entriesText(data.total) + (scope() === "before" ? " " + boundaryText(day()) : "") + " will be removed.";
      }).catch(function (err) {
        if (mine !== seq) return;
        preview.textContent = "The number of entries could not be counted: " + (err.message || "error");
      });
      update();
    }

    form.addEventListener("change", function (ev) {
      if (ev.target.name === "before") form.elements.scope.value = "before";
      if (ev.target.name === "scope" || ev.target.name === "before") count();
      update();
    });
    form.elements.before.addEventListener("input", function () { form.elements.scope.value = "before"; count(); });
    form.elements.confirm.addEventListener("input", update);
    document.getElementById("activity-clear-cancel").onclick = function () { App.closeModal(); };
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var b = body();
      if (!b || busy) return;
      busy = true;
      update();
      errorBox.innerHTML = "";
      API.activityClear(b).then(function (res) {
        App.closeModal();
        if (!root) return;
        root.querySelector("#activity-notice").innerHTML = clearNoticeHtml(res);
        filters = { category: "", action: "", from: "", to: "", q: "" };
        offset = 0;
        root.querySelector("#activity-filter-slot").innerHTML = filterBar();
        wire(root);
        load();
      }).catch(function (err) {
        busy = false;
        update();
        errorBox.innerHTML = '<div class="alert error">' + Fmt.esc(err.message || "The log could not be cleared.") + "</div>";
      });
    });
    count();
  }

  function render(el, params) {
    root = el;
    offset = 0;
    var q = params && params.get ? params.get("q") : null;
    if (q !== null) filters = { category: "", action: "", from: "", to: "", q: q };
    el.innerHTML = "<h1>Activity</h1>" +
      '<p class="hint">Changes you made and background runs, newest first. Times in UTC. ' +
      "The log only documents changes: it is not part of any report or export, and free-text notes are never shown.</p>" +
      '<div id="activity-filter-slot">' + filterBar() + "</div>" +
      '<div id="activity-notice"></div>' +
      '<div id="activity-list"></div>' +
      '<div class="activity-maintenance"><button class="btn small subtle" type="button" id="activity-clear" ' +
      'title="Remove all entries or entries before a date">Clear log…</button></div>';
    el.querySelector("#activity-clear").onclick = openClearDialog;
    wire(el);
    load();
  }

  return { render: render, _row: row, _changeHtml: changeHtml, _objectHtml: objectHtml,
    _dayBefore: dayBefore, _previewQuery: previewQuery, _clearRequest: clearRequest,
    _clearNoticeHtml: clearNoticeHtml, _boundaryText: boundaryText };
})();

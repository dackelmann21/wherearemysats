// Address reuse (FEAT-REUSE-1): the list "Reused addresses" and the counter
// with "Check all own addresses" on the Wallet Inventory page. A hint only:
// reuse never changes ownership, report classes or exports.
window.ReusePage = (function () {
  var root = null, timer = null, epoch = 0;
  var filters = { scope: "all", wallet: "", status: "reused" };
  var offset = 0, PAGE = 100;

  function esc(v) { return Fmt.esc(String(v == null ? "—" : v)); }

  function statusText(item) {
    if (item.status === "REUSED_VERIFIED") return "Reused · verified";
    if (item.status === "REUSED_KNOWN") return "Reused · known in WAMS";
    if (item.status === "SINGLE_USE_VERIFIED") return "Single use · verified";
    return "No reuse known";
  }

  function checkText(item) {
    if (item.verified_count == null) return '<span class="hint">not checked</span>';
    return "block " + esc(item.checked_height) + '<br><small class="hint">' +
      esc(String(item.checked_at || "").slice(0, 16).replace("T", " ")) + " UTC</small>" +
      (item.outdated ? '<br><span class="hint">outdated: ' + esc(item.verified_count) + " verified</span>" : "");
  }

  function countText(item) {
    var verified = item.status === "REUSED_VERIFIED" || item.status === "SINGLE_USE_VERIFIED";
    return verified ? esc(item.count) + " ✓" : (item.count >= 2 ? "≥" : "") + esc(item.count);
  }

  function row(item) {
    return "<tr>" +
      '<td class="nowrap"><a href="#" class="mono" data-reuse-address="' + Fmt.esc(item.address) + '" title="' +
      Fmt.esc(item.address) + '">' + Fmt.esc(Fmt.shortAddress(item.address)) + "</a>" + Fmt.copyBtn(item.address, "address") + "</td>" +
      "<td>" + (item.own ? "Own" : "Foreign") + "</td>" +
      "<td>" + esc(item.wallet) + "</td>" +
      '<td class="mono" title="' + Fmt.esc(Fmt.reuseTitle(item)) + '">' + countText(item) + "</td>" +
      "<td>" + statusText(item) + "</td>" +
      "<td>" + checkText(item) + "</td>" +
      "</tr>";
  }

  function filterBar(wallets) {
    function opt(name, value, text) {
      return '<option value="' + Fmt.esc(value) + '"' + (filters[name] === value ? " selected" : "") + ">" + Fmt.esc(text) + "</option>";
    }
    return '<form class="reuse-filters" id="reuse-filters">' +
      '<label>Addresses <select name="scope">' + opt("scope", "all", "Own and foreign") + opt("scope", "own", "Own") +
      opt("scope", "foreign", "Foreign") + "</select></label>" +
      '<label>Wallet <select name="wallet">' + opt("wallet", "", "All wallets") +
      wallets.map(function (w) { return opt("wallet", w, w); }).join("") + "</select></label>" +
      '<label>Status <select name="status">' + opt("status", "reused", "Reused") +
      opt("status", "REUSED_VERIFIED", "Reused · verified") + opt("status", "REUSED_KNOWN", "Reused · known in WAMS") +
      opt("status", "SINGLE_USE_VERIFIED", "Single use · verified") + opt("status", "UNCHECKED", "No reuse known") +
      opt("status", "all", "All") + "</select></label>" +
      '<button class="btn small primary" type="submit">Apply</button></form>';
  }

  function query() {
    var p = new URLSearchParams({ scope: filters.scope, status: filters.status, offset: String(offset), limit: String(PAGE) });
    if (filters.wallet) p.set("wallet", filters.wallet);
    return p.toString();
  }

  function load() {
    var el = root, generation = epoch;
    var list = el.querySelector("#reuse-list");
    list.innerHTML = '<div class="loading"><span class="spinner"></span>Loading addresses…</div>';
    Promise.all([API.reuseList(query()), API.registryWalletGroups ? API.registryWalletGroups().catch(function () { return []; }) : Promise.resolve([])])
      .then(function (results) {
        if (generation !== epoch) return;
        var data = results[0];
        var wallets = (results[1] || []).map(function (g) { return g.wallet_name || g.name; }).filter(Boolean);
        el.querySelector("#reuse-filter-slot").innerHTML = filterBar(wallets);
        wire(el);
        var last = data.offset + data.items.length;
        list.innerHTML = '<p class="hint">' + data.summary.own_reused + " own and " + data.summary.foreign_reused +
          " foreign reused addresses known. " + data.summary.own_checked + " of " + data.summary.own_addresses +
          " own addresses checked on the node.</p>" +
          (data.items.length ? '<div style="overflow-x:auto"><table class="data reuse-table"><thead><tr><th>Address</th><th>Own / foreign</th>' +
            "<th>Wallet</th><th>Receiving transactions</th><th>Status</th><th>Check</th></tr></thead><tbody>" +
            data.items.map(row).join("") + "</tbody></table></div>" +
            '<div class="activity-pager"><button class="btn small" id="reuse-prev"' + (data.offset > 0 ? "" : " disabled") + ">Previous</button>" +
            '<span class="hint">' + (data.offset + 1) + "–" + last + " of " + data.total + "</span>" +
            '<button class="btn small" id="reuse-next"' + (last < data.total ? "" : " disabled") + ">Next</button></div>"
            : '<div class="panel hint">No addresses match these filters.</div>');
        Fmt.bindCopy(list);
        Fmt.bindReuse(list);
        var prev = list.querySelector("#reuse-prev"), next = list.querySelector("#reuse-next");
        if (prev) prev.onclick = function () { offset = Math.max(0, offset - PAGE); load(); };
        if (next) next.onclick = function () { offset += PAGE; load(); };
      }).catch(function (err) {
        if (generation === epoch) list.innerHTML = '<div class="alert error">' + Fmt.esc(err.message) + "</div>";
      });
  }

  function wire(el) {
    var form = el.querySelector("#reuse-filters");
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      ["scope", "wallet", "status"].forEach(function (k) { filters[k] = form.elements[k].value || ""; });
      offset = 0;
      load();
    });
  }

  function render(el, params) {
    stop();
    root = el;
    offset = 0;
    if (params && params.get) {
      filters = { scope: params.get("scope") || "all", wallet: params.get("wallet") || "", status: params.get("status") || "reused" };
    }
    el.innerHTML = "<h1>Reused addresses</h1>" +
      '<p class="hint">An address is reused when it received in more than one transaction; several outputs in one transaction count once. ' +
      "“≥N” is the lower bound from transactions known in WAMS; “N ✓” is verified on-chain on your node at the block shown. " +
      "Reuse weakens privacy. It is a hint only and changes no ownership, report class or export.</p>" +
      '<div id="reuse-counter"></div>' +
      '<div id="reuse-filter-slot">' + filterBar([]) + "</div><div id=\"reuse-list\"></div>";
    counter(el.querySelector("#reuse-counter"), { link: false, onDone: load });
    wire(el);
    load();
  }

  // ---------------------------------------------------- counter + bulk check
  function counter(el, options) {
    options = options || {};
    var generation = ++epoch;
    function show(summary, run) {
      if (generation !== epoch || !el) return;
      var running = run && run.state === "RUNNING";
      var progress = run && run.progress && run.progress.total
        ? " (" + Fmt.esc(run.progress.phase || "") + " " + run.progress.done + "/" + run.progress.total + ")" : "";
      el.innerHTML = '<div class="reuse-counter">' +
        (summary ? (options.link === false ? "<strong>" + summary.own_reused + " reused own addresses</strong>"
          : '<a href="#reused?scope=own"><strong>' + summary.own_reused + " reused addresses</strong></a>") : "") +
        ' <button class="btn small" id="reuse-check-own"' + (running ? " disabled" : "") +
        ' title="Counts the receiving transactions of every own address on your node (block filter index) or local Electrs. Foreign addresses are checked one by one in the address view.">' +
        (running ? "Checking own addresses…" : "Check all own addresses") + "</button>" +
        '<span class="hint" aria-live="polite">' + (run && run.state !== "IDLE" ? Fmt.esc(run.message) + progress : "") + "</span></div>";
      el.querySelector("#reuse-check-own").onclick = function () {
        API.reuseCheckOwn().then(function (state) { show(summary, state); poll(summary); }).catch(function (err) {
          show(summary, { state: "FAILED", message: err.message });
        });
      };
    }
    function poll(summary) {
      clearTimeout(timer);
      timer = setTimeout(function () {
        API.reuseCheckOwnStatus().then(function (run) {
          if (run.state === "RUNNING") { show(summary, run); poll(summary); return; }
          API.reuseList("scope=own&status=reused&limit=1").then(function (data) {
            show(data.summary, run);
            if (options.onDone) options.onDone();
          });
        }).catch(function () {});
      }, 1500);
    }
    Promise.all([API.reuseList("scope=own&status=reused&limit=1"), API.reuseCheckOwnStatus()]).then(function (r) {
      show(r[0].summary, r[1]);
      if (r[1].state === "RUNNING") poll(r[0].summary);
    }).catch(function () { if (generation === epoch && el) el.innerHTML = ""; });
  }

  function stop() { ++epoch; clearTimeout(timer); root = null; }

  return { render: render, counter: counter, stop: stop, _row: row };
})();

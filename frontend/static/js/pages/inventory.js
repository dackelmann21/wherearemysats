// Independent snapshot + the shared provenance report. GET never starts a scan.
window.InventoryPage = (function () {
  var root = null, report = null, epoch = 0, timer = null, controller = null;
  var wallet = "", provenance = "";
  // FEAT-EXIT-1: sort by "Origin from" ('' = server order, 'asc', 'desc').
  // The key is the newest anchor block time; an unknown origin always sorts last.
  var originSort = "";
  // FEAT-EXIT-1: exit mark filter ('' = all, 'marked', 'unmarked') and the
  // multiple selection of the table (outpoint -> true).
  var markFilter = "", selected = {};
  function marks() { return window.ExitMarks || null; }
  function markState(u) { return marks() ? marks().stateOf(u.outpoint) : ''; }
  // FEAT-ADDR-1: address reserve counter per wallet; null until loaded.
  var reserve = null;
  // FIX-INV-1: the action only rechecks addresses already saved (no xpub is stored).
  var REFRESH_LABEL = 'Recheck saved addresses';
  var REFRESH_TITLE = 'Checks the current UTXOs of the addresses already saved in WAMS and of the ' +
    'address reserve of discovered wallets. It does not derive new addresses: no xpub is stored.';
  var coverageLabels = { COVERED: 'Covered', MIXED: 'Mixed', UNCOVERED: 'No acquisition (verified)', UNRESOLVED: 'Needs Review' };
  function esc(value) { return Fmt.esc(String(value == null ? "—" : value)); }
  function evidenceHistory(u) {
    var history = u.historical_wallet_evidence || [];
    if (!history.length) return '';
    return '<details><summary>Historical evidence</summary>' + history.map(function (e) {
      return '<div>' + esc(e.wallet_name) + ' · ' + esc(e.source) +
        (e.derivation_path ? ' · ' + esc(e.derivation_path) : '') + '</div>';
    }).join('') + '</details>';
  }
  function stop() {
    if (marks()) marks().stop();
    if (window.ReusePage && root) window.ReusePage.stop();
    ++epoch; clearTimeout(timer);
    if (controller) controller.abort();
    controller = null; root = null;
  }
  function exhausted() {
    return ((reserve && reserve.wallets) || []).filter(function (w) { return w.level === 'EXHAUSTED'; });
  }
  function showReserve() {
    if (!root) return;
    var wallets = (reserve && reserve.wallets) || [];
    var el = root.querySelector('#inventory-reserve');
    el.innerHTML = wallets.length ? '<h3>Address reserve</h3>' + wallets.map(function (w) {
      return '<div class="reserve-wallet"><strong>' + esc(w.wallet_name) + '</strong>' +
        window.AddressReserve.counterLine(w) + window.AddressReserve.message(w) + '</div>';
    }).join('') + '<p class="hint">Unused future addresses per branch that "Recheck saved addresses" checks. ' +
      'Discovery with the xpub refills them; the xpub itself is not stored.</p>' : '';
    window.AddressReserve.bind(el);
    // The stage-2 warning also stands next to the holdings of the wallet.
    var holdings = root.querySelector('#inventory-reserve-holdings');
    holdings.innerHTML = exhausted().map(function (w) { return window.AddressReserve.message(w); }).join('');
    window.AddressReserve.bind(holdings);
    if (report) table();
  }
  function loadReserve() {
    if (typeof API.addressReserve !== 'function') return;
    var generation = epoch;
    API.addressReserve().then(function (r) {
      if (generation === epoch) { reserve = r; showReserve(); }
    }).catch(function () {});
  }
  // FEAT-EXIT-1: origin date per UTXO. Anchors and dates come from the
  // lineage evaluation; the block time of the anchor output is the on-chain
  // date, the Acquisition date is the user's entry. Data only.
  function day(ts) { return ts == null ? 'unknown' : Fmt.dateOnly(ts); }
  function originFrom(u) {
    if (u.origin_date_status !== 'KNOWN') return '<span class="origin-unknown">unknown</span>';
    return u.origin_oldest_block_time === u.origin_newest_block_time ? esc(day(u.origin_newest_block_time)) :
      esc(day(u.origin_oldest_block_time)) + ' – ' + esc(day(u.origin_newest_block_time));
  }
  function anchorLine(a) {
    var label = a.anchor_type === 'ACQUISITION'
      ? '<a href="/#records?acquisition_id=' + encodeURIComponent(a.acquisition_id) + '">Acquisition #' + esc(a.acquisition_id) + '</a>'
      : '<button type="button" class="link-button" data-anchor="' + esc(a.outpoint) + '">No Acquisition' +
        (a.anchor_source ? ' (' + esc(a.anchor_source) + ')' : '') + '</button>';
    return '<div class="origin-anchor">' + label + ' · block ' + esc(day(a.block_time)) +
      (a.acquisition_date ? ' · <span class="hint" title="Date entered with the Acquisition">entered: ' + esc(a.acquisition_date) + '</span>' : '') + '</div>';
  }
  function originCell(u) {
    var anchors = u.origin_anchors || [];
    return '<strong>' + originFrom(u) + '</strong>' +
      (anchors.length > 3 ? '<details><summary>' + anchors.length + ' anchors</summary>' + anchors.map(anchorLine).join('') + '</details>'
        : anchors.map(anchorLine).join('')) +
      '<small>Last moved: ' + esc(day(u.block_time)) + '</small>';
  }
  function originKey(u) { return u.origin_date_status === 'KNOWN' ? u.origin_newest_block_time : null; }
  function sortItems(items) {
    if (!originSort) return items;
    var dir = originSort === 'asc' ? 1 : -1;
    return items.map(function (u, i) { return [u, i]; }).sort(function (x, y) {
      var a = originKey(x[0]), b = originKey(y[0]);
      if (a == null || b == null) return a == null && b == null ? x[1] - y[1] : (a == null ? 1 : -1);
      return a === b ? x[1] - y[1] : (a - b) * dir;
    }).map(function (p) { return p[0]; });
  }
  // FIX-UI-10: shortened address/script with the full value in the title and
  // in the copy button; filters, sorting and CSV keep using the full values.
  function addressCell(value, what) {
    if (!value) return '—';
    return '<span class="mono" title="' + esc(value) + '">' + esc(Fmt.shortAddress(value)) + '</span>' + Fmt.copyBtn(value, what) +
      (what === 'address' ? Fmt.reuseBadge(value) : '');
  }
  function table() {
    var stale = exhausted().map(function (w) { return w.wallet_name; });
    var items = sortItems(report.utxos.filter(function (u) {
      return (!provenance || u.coverage_status === provenance) &&
        (!wallet || u.wallet_matches.some(function (m) { return m.wallet_id === wallet; })) &&
        (!markFilter || (markFilter === 'marked') === (markState(u) === 'MARKED'));
    }));
    var html = '<p>' + items.length + ' matching UTXOs · ' + Fmt.btc(items.reduce(function (n, u) { return n + u.amount_sats; }, 0)) + ' BTC</p>' +
      '<p class="inventory-mark-actions"><button class="btn small" id="inventory-mark-selected">Mark selected for exit</button> ' +
      '<button class="btn small" id="inventory-unmark-selected">Unmark selected</button></p>' +
      '<div style="overflow-x:auto"><table class="acq-table inventory-utxo-table"><thead><tr><th><input type="checkbox" id="inventory-select-all" ' +
      'title="Select all shown UTXOs" /></th><th class="inv-col-wallet">Wallet / derivation</th><th>TXID:VOUT</th>' +
      '<th>BTC</th><th>Address / script</th><th>Block / confirmations</th><th class="inv-col-origin" aria-sort="' +
      (originSort === 'asc' ? 'ascending' : originSort === 'desc' ? 'descending' : 'none') + '"><button type="button" class="th-sort" id="inventory-sort-origin" ' +
      'title="Sort by the block time of the newest anchor; unknown origins last">Origin from' +
      (originSort === 'asc' ? ' ▲' : originSort === 'desc' ? ' ▼' : ' <span class="th-sort-idle" aria-hidden="true">↕</span>') +
      '</button></th><th class="inv-col-provenance">Acquisition provenance</th><th class="inv-col-actions">Actions</th></tr></thead><tbody>';
    items.forEach(function (u) {
      var state = markState(u);
      html += '<tr data-utxo="' + esc(u.outpoint) + '"><td><input type="checkbox" class="inventory-select" data-select="' + esc(u.outpoint) + '"' +
        (selected[u.outpoint] ? ' checked' : '') + ' />' + (state === 'MARKED' ? '<br><span class="exit-mark-badge">Marked for exit</span>' : '') +
        '</td><td>' + (u.wallet_matches.map(function (m) {
        return esc(m.wallet_label) + (m.derivation_path ? '<br><small>' + esc(m.derivation_path) + '</small>' : '') +
          (stale.indexOf(m.wallet_id) >= 0 ? '<br><span class="reserve-badge" title="New addresses of this wallet are no longer ' +
            'detected; holdings may be incomplete.">xpub refresh required</span>' : '');
      }).join('<br>') || 'Assignment unresolved') + evidenceHistory(u) + '</td><td class="nowrap"><span class="mono" title="' + esc(u.outpoint) + '">' +
        esc(Fmt.shortOutpoint(u.outpoint)) + '</span>' + Fmt.copyBtn(u.outpoint, 'TXID:VOUT') + '</td><td class="nowrap">' + Fmt.btc(u.amount_sats) +
        '</td><td class="nowrap">' + addressCell(u.address || u.script_pubkey, u.address ? 'address' : 'script') + '</td><td>' + esc(u.block_height) + ' / ' + esc(u.confirmations) +
        '<br><small>' + esc(u.block_time == null ? null : new Date(u.block_time * 1000).toISOString()) + '</small></td><td class="inventory-origin">' +
        originCell(u) + '</td><td>' +
        '<strong>' + esc(coverageLabels[u.coverage_status]) + '</strong><br><small>' +
        esc(u.acquisition_origin_count) + ' Acquisition origins · ' + esc(u.no_acquisition_origin_count) +
        ' No-Acquisition origins · ' + esc(u.unresolved_origin_count) + ' unresolved origins</small><br>Review: ' + esc(u.review_status) +
        '<br><small>Acquisitions: ' + (u.acquisition_ids.length ? u.acquisition_ids.map(function (id) {
          return '<a href="/#records?acquisition_id=' + encodeURIComponent(id) + '">#' + esc(id) + '</a>';
        }).join(', ') : '—') +
        '</small><br><small>Ownership: ' + esc(u.ownership_status) + '</small></td><td>' +
        '<button class="btn small" data-output="' + esc(u.outpoint) + '">Review lineage</button> ' +
        '<button class="btn small" data-reverse="' + esc(u.outpoint) + '">Trace ancestry</button> ' +
        (state === 'MARKED' ? '<button class="btn small" data-unmark="' + esc(u.outpoint) + '">Unmark</button>'
          : state ? '' : '<button class="btn small" data-mark="' + esc(u.outpoint) + '">Mark for exit</button>') + '</td></tr>';
    });
    if (!items.length) html += '<tr><td colspan="9">No matching current UTXOs in the scanned inventory.</td></tr>';
    root.querySelector('#inventory-rows').innerHTML = html + '</tbody></table></div>';
    Fmt.bindCopy(root.querySelector('#inventory-rows'));
    Fmt.bindReuse(root.querySelector('#inventory-rows'));
    root.querySelectorAll('.inventory-select').forEach(function (c) {
      c.onchange = function () { if (c.checked) selected[c.dataset.select] = true; else delete selected[c.dataset.select]; };
    });
    root.querySelector('#inventory-select-all').onchange = function () {
      var on = this.checked;
      items.forEach(function (u) { if (on) selected[u.outpoint] = true; else delete selected[u.outpoint]; });
      table();
    };
    function chosen() { return Object.keys(selected); }
    root.querySelector('#inventory-mark-selected').onclick = function () {
      if (!chosen().length || !marks()) return;
      marks().mark(chosen()); selected = {};
    };
    root.querySelector('#inventory-unmark-selected').onclick = function () {
      var list = chosen().filter(function (op) { return marks() && marks().stateOf(op) === 'MARKED'; });
      if (!list.length || !marks()) return;
      marks().unmark(list); selected = {};
    };
    root.querySelectorAll('[data-mark]').forEach(function (b) { b.onclick = function () { if (marks()) marks().mark([b.dataset.mark]); }; });
    root.querySelectorAll('[data-unmark]').forEach(function (b) { b.onclick = function () { if (marks()) marks().unmark([b.dataset.unmark]); }; });
    root.querySelector('#inventory-sort-origin').onclick = function () {
      originSort = originSort === 'asc' ? 'desc' : 'asc'; table();
    };
    root.querySelectorAll('[data-anchor]').forEach(function (b) {
      b.onclick = function () { var k = b.dataset.anchor.split(':'); App.openOutpoint(k[0], Number(k[1])); };
    });
    root.querySelectorAll('[data-output]').forEach(function (b) {
      b.onclick = function () { var k = b.dataset.output.split(':'); App.openOutpoint(k[0], Number(k[1])); };
    });
    root.querySelectorAll('[data-reverse]').forEach(function (b) {
      b.onclick = function () {
        var k = b.dataset.reverse.split(':'), generation = epoch;
        b.disabled = true;
        API.createTrace({ name: '', start_txid: k[0], start_vout: Number(k[1]), trace_mode: 'REVERSE_PROVENANCE' }).then(function (t) {
          if (generation === epoch) App.openTrace(t.id);
        }).catch(function (err) { if (generation === epoch) { b.disabled = false; root.querySelector('#inventory-message').textContent = err.message; } });
      };
    });
  }
  function show() {
    var meta = report.inventory;
    // FIX-UI-11: "Scanned addresses" stays saved addresses only. It is the snapshot
    // coverage behind "refresh required"; reserve addresses have no scan scope until
    // they are used, and the reserve has its own counter in #inventory-reserve.
    root.querySelector('#inventory-summary').innerHTML =
      '<p>Current managed BTC: <strong>' + Fmt.btc(report.current_managed_sats) + '</strong> · ' + report.utxo_count + ' UTXOs · all current wallets</p>' +
      '<p>' + Object.keys(coverageLabels).map(function (c) {
        var b = report.coverage_totals[c];
        return coverageLabels[c] + ': ' + b.utxo_count + ' UTXOs · ' + Fmt.btc(b.amount_sats) + ' BTC';
      }).join(' | ') + '</p><p class="hint">Whole current UTXO values by lineage coverage; no per-origin sat allocation. No acquisition (verified): all origins are reviewed No-Acquisition anchors, not a deficiency. Needs Review: unresolved chain.</p>' +
      '<p>Documented — not in current wallets: <strong>' + Fmt.btc(report.documented_not_in_current_wallet_sats) + '</strong> BTC · ' +
      report.documented_not_in_current_wallet_utxo_count + ' UTXOs · excluded from Current managed BTC</p>' +
      '<p>Provenance-linked BTC: ' + Fmt.btc(report.provenance_linked_sats) + ' · Path coverage: ' +
      (report.provenance_coverage_percentage_bps == null ? '— (empty inventory)' : (report.provenance_coverage_percentage_bps / 100).toFixed(2) + '%') + '</p>' +
      '<p class="hint">' + esc(meta.scope) + '</p><p>Scanned addresses: ' + meta.scanned_address_count + ' / ' + meta.configured_address_count +
      ' · Oldest snapshot: ' + esc(meta.oldest_scan_at) + '</p>' +
      (meta.refresh_required ? '<div class="alert warn">Inventory refresh required. These totals cover only the available snapshot, not all configured addresses.</div>' : '') +
      '<details><summary>Discovery limits</summary>' + meta.discoveries.map(function (d) {
        var p = d.scan_policy;
        return '<p>' + esc(d.wallet_name) + ' · ' + esc(d.script_type) + ' · blocks ' + esc(d.start_height) + '–' + esc(d.end_height) +
          ' · gap ' + d.gap_limit + ' · receive/change scanned through ' + esc(p.branch0_scanned_through) + ' / ' + esc(p.branch1_scanned_through) +
          (p.limited ? ' · Derivation limit reached' : '') + (p.utxo_only ? ' · UTXO-only discovery' : '') + '</p>';
      }).join('') + '</details>';
    var select = root.querySelector('#inventory-wallet');
    var wallets = meta.wallets.concat(report.utxos.reduce(function (a, u) {
      return a.concat(u.wallet_matches.map(function (m) { return m.wallet_id; }));
    }, [])).filter(function (w, i, a) { return a.indexOf(w) === i; }).sort();
    select.innerHTML = '<option value="">All wallets</option>' + wallets.map(function (w) { return '<option value="' + esc(w) + '">' + esc(w) + '</option>'; }).join('');
    if (wallets.indexOf(wallet) === -1) wallet = '';
    select.value = wallet;
    showOutsidePositions();
    table();
  }
  function showOutsidePositions() {
    var positions = report.acquisition_wallet_positions || [];
    var html = '<h3>Documented — not in current wallets</h3>' +
      '<p class="hint">These Acquisition-linked on-chain positions are verified unspent, but are not found in the current configured wallet inventory. ' +
      'This does not establish private-key loss, a sale or a custody change. The relevant wallet may not have been imported yet. ' +
      'Documentation quality is unchanged. Values count each outpoint once, without assigning exact sats to individual Acquisitions after a merge. ' +
      'This separate section is not affected by the current-wallet table filters.</p>';
    if (!report.acquisition_wallet_positions_complete) {
      html += '<p class="alert warn">Some Acquisition positions remain unresolved. This is the verified subtotal, not a complete total for unresolved positions.</p>';
    }
    var outputs = report.documented_not_in_current_wallet_utxos || [];
    html += '<div style="overflow-x:auto"><table class="acq-table"><thead><tr><th>State</th><th>TXID:VOUT</th><th>BTC</th>' +
      '<th>Node status</th><th>Acquisition provenance</th><th>Review</th></tr></thead><tbody>';
    outputs.forEach(function (u) {
      var traceIds = positions.filter(function (p) { return u.acquisition_ids.indexOf(p.acquisition_id) !== -1; })
        .map(function (p) { return p.trace_id; }).filter(function (id, i, all) { return id != null && all.indexOf(id) === i; });
      html += '<tr><td><span class="position-badge">Not in current wallets</span></td><td class="mono">' + esc(u.outpoint) +
        '<br><small>' + esc(u.address || u.script_pubkey) + '</small></td><td>' + Fmt.btc(u.amount_sats) +
        '</td><td>' + esc(u.spend_status) + ' · ' + esc(u.confirmations) + ' confirmations</td><td>' +
        Fmt.acquisitionBadge(u.acquisition_provenance) + '<br>Acquisitions: ' + esc(u.acquisition_ids.join(', ')) +
        evidenceHistory(u) + '</td><td><button class="btn small" data-output="' + esc(u.outpoint) + '">Output details</button> ' +
        traceIds.map(function (id) { return '<button class="btn small" data-position-trace="' + id + '">View trace #' + id + '</button>'; }).join(' ') + '</td></tr>';
    });
    if (!outputs.length) html += '<tr><td colspan="6">No verified documented positions outside current wallets.</td></tr>';
    html += '</tbody></table></div>';
    var unresolved = positions.filter(function (p) { return p.state === 'NEEDS_REVIEW'; });
    if (unresolved.length) {
      html += '<details><summary>Unresolved Acquisition positions (' + unresolved.length + ')</summary>' + unresolved.map(function (p) {
        return '<p>Acquisition #' + p.acquisition_id + ': ' + esc(p.reasons.join(' ') || 'Current wallet representation could not be established.') +
          (p.trace_id == null ? '' : ' <button class="btn small" data-position-trace="' + p.trace_id + '">View trace</button>') + '</p>';
      }).join('') + '</details>';
    }
    html += '<button class="btn" id="inventory-review-acquisitions">Review Acquisitions</button>';
    root.querySelector('#inventory-outside').innerHTML = html;
    root.querySelector('#inventory-review-acquisitions').onclick = function () { App.showView('acquisitions'); };
    root.querySelectorAll('[data-position-trace]').forEach(function (b) {
      b.onclick = function () { App.openTrace(Number(b.dataset.positionTrace)); };
    });
  }
  function reload() {
    if (!root) return;
    if (controller) controller.abort();
    var generation = epoch, c = controller = new AbortController();
    var timeout = setTimeout(function () { c.abort(); }, 45000);
    API.inventory(c.signal).then(function (r) {
      if (generation === epoch && c === controller) { report = r; show(); }
    }).catch(function (err) {
      if (generation === epoch && c === controller) root.querySelector('#inventory-summary').textContent = 'Inventory unavailable. ' + (err.message || 'Request timed out; retry.');
    }).finally(function () { clearTimeout(timeout); });
  }
  function refreshButton(running) {
    var b = root.querySelector('#inventory-refresh');
    b.disabled = running;
    b.innerHTML = running ? '<span class="spinner"></span>Rechecking saved addresses…' : REFRESH_LABEL;
  }
  function count(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
  // FEAT-EXIT-1: what the recheck found for the exit marks.
  function exitMarkLine(x) {
    if (!x) return '';
    if (x.state === 'FAILED') return ' · exit marks not checked: ' + esc(x.message);
    return x.newly_spent ? ' · <strong>' + count(x.newly_spent, 'marked UTXO', 'marked UTXOs') + ' spent – confirm exit</strong>' : '';
  }
  function lastRun(s) {
    var r = s.result, when = s.finished_at ? Fmt.date(Date.parse(s.finished_at) / 1000) + ' UTC' : '';
    if (s.state === 'COMPLETE' && r) {
      // FIX-UI-11: the reserve is checked too; its count stands next to the saved addresses.
      return '<b>Last recheck ' + esc(when) + ':</b> ' + count(r.checked_addresses, 'saved address', 'saved addresses') +
        (r.reserve_checked ? ' + ' + count(r.reserve_checked, 'reserve address', 'reserve addresses') : '') + ' checked · ' +
        (r.changed ? count(r.new_utxos, 'new UTXO', 'new UTXOs') + ' · ' + count(r.spent_utxos, 'UTXO', 'UTXOs') +
          ' spent since the last check' : 'no changes') +
        exitMarkLine(r.exit_marks) +
        (r.discover_hints || []).map(function (h) {
          return '<span class="alert warn discover-hint" style="display:block;margin-top:6px">Wallet ' + esc(h.wallet_name) +
            ': new activity on its saved addresses. Run <a href="#" class="discover-hint-link">Discover</a> ' +
            'to find further addresses.</span>';
        }).join('');
    }
    if (s.state === 'FAILED' && s.finished_at) return '<b>Last recheck ' + esc(when) + ' failed:</b> ' + esc(s.message);
    return '';
  }
  function status(s) {
    root.querySelector('#inventory-message').textContent = s.message || s.state;
    root.querySelector('#inventory-recheck-result').innerHTML = lastRun(s);
    root.querySelectorAll('.discover-hint-link').forEach(function (a) {
      a.onclick = function (e) { if (e) e.preventDefault(); App.showView('registry'); };
    });
    refreshButton(s.state === 'RUNNING');
    if (s.state === 'RUNNING') {
      var generation = epoch;
      timer = setTimeout(function () {
        API.inventoryRefreshStatus().then(function (next) {
          if (generation !== epoch) return;
          status(next);
          if (next.state === 'COMPLETE') {
            reload(); loadReserve(); if (window.AddressReserve) window.AddressReserve.refreshBanner();
            if (marks()) marks().reload();
          }
        }).catch(function (err) {
          if (generation === epoch) { root.querySelector('#inventory-message').textContent = err.message; refreshButton(false); }
        });
      }, 1500);
    }
  }
  function render(el) {
    stop(); root = el; report = null; reserve = null;
    root.innerHTML = '<div class="panel"><h2>Wallet Inventory</h2>' +
      '<p>Recheck saved addresses and discover additional addresses here. <a href="/#current-wallet">Open Current Wallet</a> for the saved holdings report and combined filters.</p>' +
      '<p class="hint">Wallet match, ownership and Acquisition provenance are separate facts.</p>' +
      '<button class="btn primary" id="inventory-refresh" title="' + REFRESH_TITLE + '">' + REFRESH_LABEL + '</button> ' +
      '<button class="btn" id="inventory-reload">Reload provenance checks</button> ' +
      '<button class="btn" id="inventory-discovery">Discover wallet / new addresses</button> ' +
      '<button class="btn" id="inventory-export">Export filtered inventory CSV</button>' +
      '<p class="hint" id="inventory-recheck-hint">Checks only addresses that are already saved, including the address reserve ' +
      'of discovered wallets. To find addresses beyond the reserve, use ' +
      '<a href="#" id="inventory-discover-link">Discover</a> and enter the xpub again.</p>' +
      '<p id="inventory-recheck-result"></p><p id="inventory-message" aria-live="polite"></p>' +
      '<div id="inventory-reserve"></div><div id="inventory-reuse"></div><div id="inventory-summary">Loading inventory…</div>' +
      '<div class="panel" id="inventory-marks"></div>' +
      '<p class="hint">PARTIAL retains mixed documented/undocumented ancestry. Path coverage counts the whole value of each linked UTXO once; it is not a documented-sat fraction. ' +
      'Use Trace ancestry to inspect historical outputs and explicitly select the appropriate Acquisition anchor. Scans never create Acquisitions.</p>' +
      '<h3>Current wallet UTXOs</h3><div id="inventory-reserve-holdings"></div><label>Wallet <select id="inventory-wallet"></select></label> <label>Provenance <select id="inventory-provenance">' +
      [''].concat(Object.keys(coverageLabels)).map(function (p) { return '<option value="' + p + '">' + (coverageLabels[p] || 'ALL') + '</option>'; }).join('') +
      '</select></label> <label>Exit mark <select id="inventory-mark-filter"><option value="">All</option>' +
      '<option value="marked">Marked</option><option value="unmarked">Not marked</option></select></label>' +
      '<div id="inventory-rows"></div></div><div class="panel" id="inventory-outside"></div>';
    root.querySelector('#inventory-provenance').value = provenance;
    root.querySelector('#inventory-provenance').onchange = function () { provenance = this.value; if (report) table(); };
    root.querySelector('#inventory-wallet').onchange = function () { wallet = this.value; if (report) table(); };
    root.querySelector('#inventory-mark-filter').value = markFilter;
    root.querySelector('#inventory-mark-filter').onchange = function () { markFilter = this.value; if (report) table(); };
    selected = {};
    if (marks()) marks().render(root.querySelector('#inventory-marks'), { onChange: function () { if (report) table(); } });
    // FEAT-REUSE-1: "N reused addresses" (link to the list) and "Check all own addresses".
    if (window.ReusePage) window.ReusePage.counter(root.querySelector('#inventory-reuse'), { onDone: reload });
    root.querySelector('#inventory-reload').onclick = reload;
    root.querySelector('#inventory-discovery').onclick = function () { App.showView('registry'); };
    root.querySelector('#inventory-discover-link').onclick = function (e) { if (e) e.preventDefault(); App.showView('registry'); };
    root.querySelector('#inventory-refresh').onclick = function () {
      var generation = epoch; refreshButton(true);
      API.inventoryRefresh().then(function (s) { if (generation === epoch) status(s); }).catch(function (err) {
        if (generation === epoch) { root.querySelector('#inventory-message').textContent = err.message; refreshButton(false); }
      });
    };
    root.querySelector('#inventory-export').onclick = function () {
      var generation = epoch;
      var params = [];
      if (provenance) params.push('coverage_status=' + encodeURIComponent(provenance));
      if (wallet) params.push('wallet=' + encodeURIComponent(wallet));
      API.inventoryCsv(params.length ? '?' + params.join('&') : '').then(function (blob) {
        var url = URL.createObjectURL(blob), a = document.createElement('a');
        a.href = url; a.download = 'wallet-inventory.csv'; a.click(); setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      }).catch(function (err) { if (generation === epoch) root.querySelector('#inventory-message').textContent = err.message; });
    };
    var generation = epoch;
    API.inventoryRefreshStatus().then(function (s) { if (generation === epoch) status(s); }).catch(function () {});
    reload();
    loadReserve();
  }
  return { render: render, stop: stop, reload: reload };
})();

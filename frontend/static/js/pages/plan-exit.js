// Plan exit (FEAT-COIN-1): whole UTXOs for an amount, before anything is sent.
// Read-only proposal of POST /api/exit-planner/suggest: clean UTXOs (class
// Acquisition) first, MIXED ones only on request. The user can untick UTXOs of a
// proposal; every action uses exactly the ticked ones. Classes are described, never
// rated. "Create exit mark" uses the existing exit marks (POST /api/exit-marks).
// EUR and USD amounts (FEAT-COIN-2) are converted by the server at a price the
// user enters by hand; this page only shows the numbers it gets back.
window.PlanExitPage = (function () {
  var root = null, epoch = 0, plan = null, request = null, picks = {}, locked = false;
  // prices: answer of /api/btc-price, pricesAt: when it arrived; visit: one
  // rendering of the page; conversion: {key, result | error} of the amount in the form.
  var prices = null, pricesAt = 0, pricesError = null, visit = 0, ageTimer = null;
  var searching = false, saving = false, converting = false, waiting = false, conversion = null, plannedAmount = null;
  var CLASS_LABELS = { ACQUISITION: 'Acquisition', NO_ACQUISITION: 'No Acquisition', MIXED: 'Mixed', UNRESOLVED: 'Unresolved' };
  var MAX_SATS = 2100000000000000;
  var MARK_LIMIT = 1000;  // POST /api/exit-marks accepts at most 1000 outpoints
  var ANCHOR_LIMIT = 10;  // anchors named in the header of a proposal; the rows name all
  function esc(value) { return Fmt.esc(String(value == null ? '' : value)); }
  function $(selector) { return root.querySelector(selector); }
  function utxos(n) { return Fmt.plural(n, 'UTXO'); }
  function btc(sats) { return Fmt.btc(sats) + ' BTC'; }

  // Shows a number of the server ("-1234.50") with thousands separators.
  function money(value) {
    var m = /^(-?)(\d+)(\.\d+)?$/.exec(value);
    return (m[1] ? '−' : '') + m[2].replace(/\B(?=(\d{3})+$)/g, ',') + (m[3] || '');
  }
  function atPrice(p) { return money(p.price) + ' ' + p.currency + '/BTC'; }

  // Exact integer arithmetic on the digits; a comma is a decimal comma.
  function parseAmount(text, unit) {
    var s = String(text == null ? '' : text).trim(), sats;
    if (!s) return { error: 'Enter an amount.' };
    if (unit === 'sats') {
      if (!/^\d+$/.test(s)) return { error: 'Enter sats as a whole number without separators.' };
      sats = Number(s);
    } else {
      var m = /^(\d+)(?:[.,](\d{1,8}))?$/.exec(s);
      if (!m) return { error: 'Enter BTC with at most 8 decimals, for example 0.25.' };
      sats = Number(m[1]) * 100000000 + Number(((m[2] || '') + '00000000').slice(0, 8));
    }
    if (sats < 1 || sats > MAX_SATS) return { error: 'The amount must be between 1 sat and 21,000,000 BTC.' };
    return { sats: sats };
  }
  function deviation(p, amount) {
    if (!p.deviation_sats) return 'exact match';
    var size = Math.abs(p.deviation_sats), percent = size * 100 / amount, sign = p.deviation_sats > 0 ? '+' : '−';
    return sign + Fmt.sats(size) + ' sats (' + (percent < 0.01 ? '<0.01' : sign + percent.toFixed(2)) + ' %)';
  }
  function originFrom(u) {
    if (u.origin_newest_block_time == null) return 'unknown';
    var oldest = Fmt.dateOnly(u.origin_oldest_block_time), newest = Fmt.dateOnly(u.origin_newest_block_time);
    return oldest === newest ? newest : oldest + ' – ' + newest;
  }
  function anchors(u) {
    return u.anchor_acquisition_ids.map(function (id) {
      return '<a href="/#records?acquisition_id=' + encodeURIComponent(id) + '">Acquisition #' + esc(id) + '</a>';
    }).concat(u.no_acquisition_anchor_outpoints.map(function (op) {
      return 'No Acquisition <span class="mono" title="' + esc(op) + '">' + esc(Fmt.shortOutpoint(op)) + '</span>';
    })).join(', ');
  }
  function row(u) {
    var mixed = u.provenance_class === 'MIXED';
    return '<tr data-plan-utxo="' + esc(u.outpoint) + '"' + (mixed ? ' class="plan-mixed"' : '') + '><td class="plan-pick"><label><input type="checkbox" data-plan-pick="' +
      esc(u.outpoint) + '" aria-label="Select ' + esc(u.outpoint) + '" /></label></td><td class="nowrap"><span class="mono" title="' +
      esc(u.outpoint) + '">' + esc(Fmt.shortOutpoint(u.outpoint)) + '</span>' + Fmt.copyBtn(u.outpoint, 'TXID:VOUT') + Fmt.reuseBadge(u.address) +
      '</td><td class="nowrap">' + Fmt.btc(u.amount_sats) + '</td><td class="nowrap">' + esc(originFrom(u)) + '</td><td>' +
      (mixed ? '<span class="plan-mixed-badge">Mixed</span>' : esc(CLASS_LABELS[u.provenance_class])) + '</td><td>' + anchors(u) +
      '</td><td>' + esc(u.wallets.join(', ')) + '</td></tr>';
  }
  function variant(id, title, p) {
    return '<section class="plan-variant" data-plan-variant="' + id + '"><h4>' + esc(title) + '</h4><div data-plan-summary="' + id + '"></div>' +
      '<div class="btn-row"><button type="button" class="btn small primary" data-plan-copy="' + id + '">Copy selected outpoints</button> ' +
      '<button type="button" class="btn small" data-plan-csv="' + id + '">CSV</button> ' +
      '<button type="button" class="btn small" data-plan-mark="' + id + '">Create exit mark from this selection</button></div>' +
      '<div class="plan-message" data-plan-message="' + id + '" aria-live="polite"></div>' +
      '<div class="plan-table-wrap"><table class="acq-table plan-exit-table" data-plan-table="' + id + '"><thead><tr><th class="plan-pick"><label>' +
      '<input type="checkbox" data-plan-all="' + id + '" aria-label="Select all UTXOs: ' + esc(title) + '" /></label></th><th>TXID:VOUT</th><th>BTC</th>' +
      '<th>Origin from</th><th>Class</th><th>Anchors</th><th>Wallet</th></tr></thead><tbody>' + p.utxos.map(row).join('') + '</tbody></table></div></section>';
  }

  // --- selection per proposal (FEAT-COIN-1b) ---
  // picks[id]: proposal, off = unticked outpoints, result = server answer for
  // exactly the ticked ones (null while it is calculated), error, busy.
  // Class, anchors and CSV always come from the server, never from the rows.
  function chosen(pick) { return pick.proposal.utxos.filter(function (u) { return !pick.off[u.outpoint]; }); }
  function outpoints(utxoList) { return utxoList.map(function (u) { return u.outpoint; }); }
  function anchorList(p) {
    var ids = p.anchor_acquisition_ids, ops = p.no_acquisition_anchor_outpoints, more = ids.length + ops.length - ANCHOR_LIMIT;
    return anchors({ anchor_acquisition_ids: ids.slice(0, ANCHOR_LIMIT),
      no_acquisition_anchor_outpoints: ops.slice(0, Math.max(0, ANCHOR_LIMIT - ids.length)) }) + (more > 0 ? ' and ' + more + ' more' : '');
  }
  function summaryHtml(id, pick, utxoList) {
    var total = utxoList.reduce(function (n, u) { return n + u.amount_sats; }, 0), missing = plan.amount_sats - total, r = pick.result;
    var pending = !utxoList.length ? '–' : pick.error ? 'not available' : 'calculating…';
    return '<p>' + utxoList.length + ' of ' + utxos(pick.proposal.utxos.length) + ' selected · <strong>' + btc(total) +
      '</strong> · Deviation: <strong class="plan-deviation">' + esc(deviation({ deviation_sats: -missing }, plan.amount_sats)) + '</strong></p>' +
      (plan.btc_price ? '<p class="plan-fiat">' + (r ? '≈ <strong>' + esc(money(r.fiat.total) + ' ' + r.fiat.currency) + '</strong> · Deviation: ' +
        esc((r.deviation_sats > 0 ? '+' : '') + money(r.fiat.deviation) + ' ' + r.fiat.currency) : esc(plan.btc_price.currency) + ': ' + pending) +
        ' <small>(estimate at entered price)</small></p>' : '') +
      '<p>Class of an Exit of exactly these UTXOs: <strong class="plan-class">' + (r ? esc(CLASS_LABELS[r.provenance_class]) : pending) + '</strong></p>' +
      '<p>Origin from: ' + (r ? esc(originFrom(r)) : pending) + ' · Anchors: ' + (r ? anchorList(r) : pending) + '</p>' +
      (pick.error ? '<div class="alert error">' + esc(pick.error) + ' <button type="button" class="btn small" data-plan-retry="' + id + '">Retry</button></div>' : '') +
      (missing > 0 ? '<p class="hint plan-below">Selection is below the target by ' + btc(missing) + ' (' + Fmt.sats(missing) + ' sats).</p>' : '') +
      (utxoList.length > MARK_LIMIT ? '<p class="hint">At most ' + MARK_LIMIT + ' UTXOs can be marked at once.</p>' : '');
  }
  // Header, buttons and ticks of one proposal; the table itself stays, so the
  // keyboard focus is kept.
  function refresh(id) {
    var pick = picks[id], list = chosen(pick), all = $('[data-plan-all="' + id + '"]');
    $('[data-plan-summary="' + id + '"]').innerHTML = summaryHtml(id, pick, list);
    var retry = $('[data-plan-retry="' + id + '"]'), copy = $('[data-plan-copy="' + id + '"]');
    if (retry) retry.onclick = function () { evaluate(id); };
    copy.textContent = 'Copy selected outpoints (' + list.length + ')';
    copy.disabled = !list.length;
    $('[data-plan-csv="' + id + '"]').disabled = !pick.result;
    $('[data-plan-mark="' + id + '"]').disabled = locked || !pick.result || list.length > MARK_LIMIT;
    all.checked = list.length === pick.proposal.utxos.length;
    all.indeterminate = list.length > 0 && !all.checked;
    all.disabled = locked;
    $('[data-plan-table="' + id + '"]').querySelectorAll('[data-plan-pick]').forEach(function (c) {
      c.checked = !pick.off[c.dataset.planPick]; c.disabled = locked;
    });
  }
  function refreshAll() { Object.keys(picks).forEach(refresh); }
  // One request at a time per proposal; a change meanwhile is sent afterwards.
  function evaluate(id) {
    var pick = picks[id], list = outpoints(chosen(pick)), key = list.join(), generation = epoch;
    pick.error = null;
    pick.result = list.length === pick.proposal.utxos.length ? pick.proposal : null;
    refresh(id);
    if (pick.result || !list.length || pick.busy) return;
    pick.busy = true;
    function done(result, error) {
      if (generation !== epoch) return;
      pick.busy = false;
      if (pick.result) return;  // everything is ticked again
      if (outpoints(chosen(pick)).join() !== key) { evaluate(id); return; }
      pick.result = result; pick.error = error;
      refresh(id);
    }
    var payload = { amount_sats: plan.amount_sats, outpoints: list };
    if (plan.btc_price) payload.btc_price = plan.btc_price;
    API.exitPlannerSelection(payload)
      .then(function (r) { done(r, null); }).catch(function (err) { done(null, err.message); });
  }
  function bindPicks(id) {
    var pick = picks[id], all = $('[data-plan-all="' + id + '"]');
    function changed() { message(id, ''); evaluate(id); }
    all.onchange = function () {
      pick.off = {};
      if (!all.checked) pick.proposal.utxos.forEach(function (u) { pick.off[u.outpoint] = true; });
      changed();
    };
    $('[data-plan-table="' + id + '"]').querySelectorAll('[data-plan-pick]').forEach(function (c) {
      c.onchange = function () {
        if (c.checked) delete pick.off[c.dataset.planPick]; else pick.off[c.dataset.planPick] = true;
        changed();
      };
    });
  }
  // id -> proposal, for the buttons.
  function shown() {
    var result = {};
    [['stage1', plan.stage1], ['stage2', plan.stage2]].forEach(function (s) {
      if (!s[1]) return;
      if (s[1].over) result[s[0] + '-over'] = s[1].over;
      if (s[1].under && !(s[1].over && s[1].over.deviation_sats === 0)) result[s[0] + '-under'] = s[1].under;
    });
    return result;
  }
  function variants(stage, titles) {
    var all = shown();
    return ['over', 'under'].map(function (v) {
      var p = all[stage + '-' + v];
      return p ? variant(stage + '-' + v, p.deviation_sats === 0 ? 'Exact match' : titles[v], p) : '';
    }).join('');
  }
  function excludedHtml() {
    if (!plan.excluded.length) return '';
    var total = plan.excluded.reduce(function (n, e) { return n + e.utxo_count; }, 0);
    return '<p class="hint" id="plan-excluded">Not considered: ' + utxos(total) + ' (' + plan.excluded.map(function (e) {
      return esc(e.label) + ': ' + e.utxo_count;
    }).join(' · ') + '). <a href="/#inventory">Open Wallet Inventory</a></p>';
  }
  function stage2Html() {
    var s = plan.stage2, html = '<section id="plan-stage2"><h3>Filled up with MIXED outputs</h3><p class="alert warn">MIXED outputs have origins ' +
      'with and without an acquisition. An Exit that contains one has the class Mixed.</p>';
    if (s.shortfall_sats) html += '<p class="alert warn">Still missing: <strong>' + btc(s.shortfall_sats) + '</strong> (' + Fmt.sats(s.shortfall_sats) + ' sats).</p>';
    return html + (variants('stage2', { over: 'Just above', under: s.over ? 'Just below' : 'All clean and MIXED UTXOs' }) ||
      '<p>No MIXED output is available.</p>') + '</section>';
  }
  function resultHtml() {
    var short_ = plan.shortfall_sats;
    var html = '<h3>Proposal for ' + btc(plan.amount_sats) + ' <small>(' + Fmt.sats(plan.amount_sats) + ' sats' +
      (plan.wallets.length ? ' · ' + esc(plan.wallets.join(', ')) : '') + ')</small></h3>' +
      (plan.btc_price ? '<p id="plan-fiat-basis">Planned for ' + esc(money(plannedAmount) + ' ' + plan.btc_price.currency + ' at ' + atPrice(plan.btc_price)) +
        ', price entered ' + esc(Fmt.date(Date.parse(plan.btc_price.entered_at) / 1000)) + ' UTC.</p>' : '') +
      '<p>Clean UTXOs (class Acquisition, all origins known): ' + utxos(plan.clean.utxo_count) + ' · ' + btc(plan.clean.total_sats) + '</p>' + excludedHtml();
    if (short_) {
      html += '<div class="alert warn" id="plan-shortfall">The clean UTXOs do not reach the amount. Missing: <strong>' + btc(short_) + '</strong> (' +
        Fmt.sats(short_) + ' sats). ' + (plan.stage2 ? '' : plan.mixed.utxo_count
          ? utxos(plan.mixed.utxo_count) + ' of class Mixed (' + btc(plan.mixed.total_sats) + ') could be added; the Exit then has the class Mixed.' +
            '<br><button type="button" class="btn small" id="plan-fill-mixed">Fill up with MIXED outputs</button>'
          : 'There are no MIXED outputs to fill up with.') + '</div>';
    }
    html += '<section id="plan-stage1">' + variants('stage1', { over: 'Just above', under: short_ ? 'All clean UTXOs' : 'Just below' }) + '</section>';
    if (!short_ && !plan.stage1.under) html += '<p class="hint">No selection below the amount: every clean UTXO is larger.</p>';
    return html + (plan.stage2 ? stage2Html() : '') + '<p class="hint">' + esc(plan.note) + '</p>';
  }
  function message(id, text, kind) {
    if (!root) return;
    $('[data-plan-message="' + id + '"]').innerHTML = text ? '<div class="alert ' + (kind || 'ok') + '">' + text + '</div>' : '';
  }
  function saveCsv(p) {
    var url = URL.createObjectURL(new Blob([p.csv], { type: 'text/csv;charset=utf-8' })), a = document.createElement('a');
    a.href = url; a.download = 'plan-exit.csv'; a.click();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }
  // Marks exactly the ticked UTXOs through the existing exit marks; the Exit
  // itself is confirmed there after the recheck, as for any other mark.
  function createMark(id) {
    var p = picks[id].result, list = outpoints(chosen(picks[id])), others = plan.marked.utxo_count, generation = epoch;
    if (!confirm('Mark exactly ' + (p.utxo_count === 1 ? 'this ' : 'these ') + utxos(p.utxo_count) + ' (' + btc(p.total_sats) + ', class ' + CLASS_LABELS[p.provenance_class] +
      ') for exit? Nothing is sent and no Exit is recorded.' + (others ? ' ' + utxos(others) + ' (' + btc(plan.marked.total_sats) +
      ') already marked: "Exit marks" shows sum and class of all marked UTXOs together.' : ''))) return;
    locked = true; refreshAll();
    API.markForExit(list).then(function () {
      if (generation !== epoch) return;
      // Marked UTXOs are no longer available: the selections stay locked, a new request excludes them.
      message(id, 'Marked ' + utxos(list.length) + ' for exit. <a href="/#inventory">Open Exit marks</a><br>For further UTXOs, propose again.');
    }).catch(function (err) {
      if (generation !== epoch) return;
      locked = false; refreshAll(); message(id, esc(err.message), 'error');
    });
  }
  function showResult() {
    var el = $('#plan-result'), all = shown();
    el.innerHTML = resultHtml();
    // A new plan starts with everything ticked.
    picks = {}; locked = false;
    Object.keys(all).forEach(function (id) { picks[id] = { proposal: all[id], off: {}, result: all[id], error: null, busy: false }; bindPicks(id); });
    refreshAll();
    Fmt.bindCopy(el); Fmt.bindReuse(el);
    el.querySelectorAll('[data-plan-copy]').forEach(function (b) {
      b.onclick = function () {
        var id = b.dataset.planCopy, list = outpoints(chosen(picks[id]));
        Fmt.copyText(list.join('\n'), function (ok) {
          message(id, ok ? 'Copied ' + Fmt.plural(list.length, 'outpoint') + '.' : 'Copy failed; use the CSV.', ok ? 'ok' : 'warn');
        });
      };
    });
    el.querySelectorAll('[data-plan-csv]').forEach(function (b) { b.onclick = function () { saveCsv(picks[b.dataset.planCsv].result); }; });
    el.querySelectorAll('[data-plan-mark]').forEach(function (b) {
      b.onclick = function () { createMark(b.dataset.planMark); };
    });
    var fill = el.querySelector('#plan-fill-mixed');
    if (fill) fill.onclick = function () { send(Object.assign({}, request, { include_mixed: true })); };
    showSnapshot(plan.snapshot);
  }
  function showSnapshot(s) {
    var when = s.as_of ? Fmt.date(Date.parse(s.as_of) / 1000) + ' UTC' : 'never';
    $('#plan-snapshot').innerHTML = '<p>Based on the last recheck: <strong>' + esc(when) + '</strong></p>' + (s.recheck_recommended
      ? '<div class="alert warn" id="plan-recheck">' + (s.incomplete ? 'Not all saved addresses are covered by the last recheck. '
        : s.as_of ? 'The last recheck is older than 1 hour. ' : 'There is no recheck yet. ') +
        'Run "Recheck saved addresses" on <a href="/#inventory">Wallet Inventory</a> before you use a proposal.</div>' : '');
  }
  function showWallets(wallets) {
    $('#plan-wallets').innerHTML = wallets.length < 2 ? '' : '<fieldset><legend>Wallets (none ticked = all)</legend>' + wallets.map(function (w) {
      return '<label><input type="checkbox" class="plan-wallet" data-plan-wallet="' + esc(w) + '" /> ' + esc(w) + '</label>';
    }).join(' ') + '</fieldset>';
  }
  function fail(err) { $('#plan-result').innerHTML = '<div class="alert error" role="alert">' + esc(err.message) + '</div>'; }

  // --- amount in EUR or USD at a price entered by hand (FEAT-COIN-2) ---
  function currency() { var unit = $('#plan-unit').value; return unit === 'eur' || unit === 'usd' ? unit.toUpperCase() : null; }
  function stored() { return (prices && prices.prices[currency()]) || null; }
  function edited() { var p = stored(); return !!p && $('#plan-price-input').value.trim() !== p.price; }
  function ageText(seconds) {
    if (seconds < 60) return 'less than a minute ago';
    if (seconds < 3600) return Fmt.plural(Math.floor(seconds / 60), 'minute') + ' ago';
    if (seconds < 172800) return Fmt.plural(Math.floor(seconds / 3600), 'hour') + ' ago';
    return Fmt.plural(Math.floor(seconds / 86400), 'day') + ' ago';
  }
  function showAge() {
    if (!root || !currency()) return;
    var p = stored(), seconds = p ? p.age_seconds + Math.max(0, Math.floor((Date.now() - pricesAt) / 1000)) : 0;
    $('#plan-price-age').textContent = p ? money(p.price) + ' ' + p.currency + ', entered ' + ageText(seconds) : '';
    $('#plan-price-check').textContent = p && seconds > prices.check_after_seconds
      ? 'This price is older than 24 hours. Check it, then save it again or enter a new one.' : '';
  }
  // Button, hint and converted amount for what is in the form right now.
  function updateForm() {
    var c = currency(), ready = !c || (!!stored() && !edited() && !saving);
    $('#plan-submit').disabled = searching || waiting || !ready;
    if (c) {
      $('#plan-price-hint').textContent = saving ? 'Saving…' : pricesError ? 'The stored prices could not be loaded: ' + pricesError
        : !prices ? 'Loading…' : !stored() ? 'Enter and save the BTC price in ' + c + ' to plan in ' + c + '. WAMS does not fetch prices.'
          : edited() ? 'The price is changed but not saved. Save it to use it.' : '';
      $('#plan-price-save').disabled = saving;
      $('#plan-price-input').disabled = saving;
    }
    var now = conversion && conversion.key === amountKey() ? conversion : null, r = now && now.result;
    $('#plan-sats').textContent = r ? '≈ ' + Fmt.sats(r.amount_sats) + ' sats at ' + atPrice(r.btc_price) : now ? now.error : '';
  }
  function showPrice() {
    var c = currency(), p = stored();
    $('#plan-price').innerHTML = !c ? '' : '<label>BTC price (' + c + ') <input type="text" id="plan-price-input" inputmode="decimal" autocomplete="off" value="' +
      esc(p ? p.price : '') + '" /></label> <button type="button" class="btn" id="plan-price-save">Save price</button>' +
      '<span class="hint" id="plan-price-age"></span><div class="hint" id="plan-price-check"></div>' +
      '<div class="hint" id="plan-price-hint" aria-live="polite"></div><div id="plan-price-error" role="alert"></div>';
    if (c) {
      var input = $('#plan-price-input');
      input.oninput = changed;
      // Enter saves the price; the form would submit the amount instead.
      input.onkeydown = function (ev) { if (ev.key === 'Enter') { ev.preventDefault(); savePrice(); } };
      $('#plan-price-save').onclick = savePrice;
      showAge();
    }
    changed();
  }
  function showPriceError(text) { $('#plan-price-error').innerHTML = text ? '<div class="alert error">' + esc(text) + '</div>' : ''; }
  function setPrices(r) { prices = r; pricesAt = Date.now(); pricesError = null; }
  function savePrice() {
    var c = currency(), here = visit;
    if (!c || saving) return;
    saving = true; showPriceError(''); updateForm();
    API.setBtcPrice({ currency: c, price: $('#plan-price-input').value }).then(function (r) {
      if (here !== visit) return;
      saving = false; setPrices(r); showPrice();
    }).catch(function (err) {
      if (here !== visit) return;
      saving = false; updateForm();
      if (currency() === c) showPriceError(err.message);
    });
  }
  // What a conversion depends on; null while there is nothing to convert.
  function amountKey() {
    var c = currency(), p = stored(), amount = $('#plan-amount').value.trim();
    return c && p && !edited() && !saving && amount ? [c, p.price, p.entered_at, amount].join('|') : null;
  }
  function changed() { waiting = false; updateForm(); convert(); }
  // One request at a time; a change meanwhile is converted afterwards.
  function convert() {
    var key = amountKey(), here = visit;
    if (!key || converting || (conversion && conversion.key === key)) return;
    converting = true;
    function done(result, error) {
      if (here !== visit) return;
      converting = false;
      if (amountKey() !== key) { convert(); return; }
      var go = waiting;
      conversion = { key: key, result: result, error: error };
      waiting = false; updateForm();
      if (go) sendFiat();
    }
    API.convertFiat({ currency: currency(), amount: $('#plan-amount').value })
      .then(function (r) { done(r, null); }).catch(function (err) { done(null, err.message); });
  }
  function sendFiat() {
    var r = conversion.result, error = conversion.error;
    if (!r) { conversion = null; reject(error); return; }  // the next attempt asks the server again
    plannedAmount = r.amount;
    send({ amount_sats: r.amount_sats, wallets: chosenWallets(), include_mixed: false, btc_price: r.btc_price });
  }
  function chosenWallets() {
    var wallets = [];
    root.querySelectorAll('.plan-wallet').forEach(function (c) { if (c.checked) wallets.push(c.dataset.planWallet); });
    return wallets;
  }
  function reject(text) { ++epoch; searching = false; updateForm(); fail({ message: text }); }
  function send(payload) {
    var generation = ++epoch;
    request = payload;
    searching = true; updateForm();
    $('#plan-result').innerHTML = '<div class="loading"><span class="spinner"></span>Searching UTXOs…</div>';
    API.exitPlannerSuggest(payload).then(function (r) {
      if (generation !== epoch) return;
      searching = false; updateForm(); plan = r; showResult();
    }).catch(function (err) {
      if (generation !== epoch) return;
      searching = false; updateForm(); fail(err);
    });
  }
  function submit(ev) {
    if (ev && ev.preventDefault) ev.preventDefault();
    if (currency()) {
      if (!stored() || edited() || saving) return;  // the hint next to the price says why
      var key = amountKey();
      if (!key) { reject('Enter an amount.'); return; }
      if (conversion && conversion.key === key) { sendFiat(); return; }
      waiting = true; updateForm(); convert();
      return;
    }
    var amount = parseAmount($('#plan-amount').value, $('#plan-unit').value);
    if (amount.error) { reject(amount.error); return; }
    send({ amount_sats: amount.sats, wallets: chosenWallets(), include_mixed: false });
  }
  function render(el) {
    var generation = ++epoch, here = ++visit;
    root = el; plan = null; request = null; conversion = null; prices = null; pricesError = null;
    searching = saving = converting = waiting = false;
    root.innerHTML = '<div class="panel"><h2>Plan exit</h2><p>Enter the amount you want to sell. WAMS proposes whole UTXOs, oldest origin first, ' +
      'and shows the class an Exit of them would have. Select these coins in your own wallet; WAMS never signs or sends.</p>' +
      '<p class="hint" id="plan-fee">WAMS calculates no fees: if you send whole UTXOs without change, the network fee is deducted from the amount.</p>' +
      '<div id="plan-snapshot"></div><form id="plan-form"><label>Amount <input type="text" id="plan-amount" inputmode="decimal" autocomplete="off" /></label> ' +
      '<label>Unit <select id="plan-unit"><option value="btc">BTC</option><option value="sats">sats</option><option value="eur">EUR</option>' +
      '<option value="usd">USD</option></select></label> ' +
      '<button type="submit" class="btn primary" id="plan-submit">Propose UTXOs</button><div id="plan-sats" class="hint" aria-live="polite"></div><div id="plan-price"></div><div id="plan-wallets"></div></form>' +
      '<div id="plan-result" aria-live="polite"></div></div>';
    $('#plan-unit').value = 'btc';
    $('#plan-form').onsubmit = submit;
    $('#plan-unit').onchange = function () { showPrice(); };
    $('#plan-amount').oninput = changed;
    clearInterval(ageTimer);
    ageTimer = setInterval(showAge, 60000);
    API.btcPrices().then(function (r) {
      if (here !== visit || prices) return;  // a price saved meanwhile is newer
      setPrices(r);
      if (!currency()) return;
      var typed = $('#plan-price-input').value;
      showPrice();
      if (typed) { $('#plan-price-input').value = typed; changed(); }
    }).catch(function (err) { if (here === visit && !prices) { pricesError = err.message; updateForm(); } });
    API.exitPlannerOptions().then(function (o) {
      // A proposal already requested brings its own snapshot time.
      if (root !== el || !$('#plan-wallets')) return;
      showWallets(o.wallets);
      if (generation === epoch) showSnapshot(o.snapshot);
    }).catch(function (err) { if (generation === epoch) fail(err); });
  }
  function stop() { ++epoch; ++visit; clearInterval(ageTimer); ageTimer = null; root = null; plan = null; picks = {}; }
  return { render: render, stop: stop, parseAmount: parseAmount };
})();

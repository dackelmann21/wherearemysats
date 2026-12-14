// Exit marks (FEAT-EXIT-1): mark current UTXOs for an exit, sell them in the
// own wallet, confirm the Exit after the next recheck. WAMS does not detect
// exchange addresses: a spent mark is a proposal only, and an Exit is created
// solely by the user's confirmation through the existing Exit service
// (POST /api/exchange-exits). Data only: no fiat, no holding period, no
// recommendation which coins to sell.
window.ExitMarks = (function () {
  var root = null, data = null, confirmations = null, epoch = 0, onChange = null;
  var CLASS_LABELS = { ACQUISITION: 'Acquisition', NO_ACQUISITION: 'No Acquisition', MIXED: 'Mixed', UNRESOLVED: 'Unresolved' };
  function esc(value) { return Fmt.esc(String(value == null ? '' : value)); }
  function count(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
  function anchorsHtml(ids, outpoints) {
    var parts = (ids || []).map(function (id) {
      return '<a href="/#records?acquisition_id=' + encodeURIComponent(id) + '">Acquisition #' + esc(id) + '</a>';
    }).concat((outpoints || []).map(function (op) {
      return '<button type="button" class="link-button" data-mark-anchor="' + esc(op) + '">No Acquisition ' +
        esc(Fmt.shortTxid(String(op).split(':')[0], 10) + ':' + String(op).split(':')[1]) + '</button>';
    }));
    return parts.length ? parts.join(', ') : '—';
  }
  // FIX-ORIGIN-1 point 6: the origin span stays visible once a marked UTXO is spent.
  function originSpan(m) {
    if (m.origin_newest_block_time == null) return '';
    var oldest = Fmt.dateOnly(m.origin_oldest_block_time), newest = Fmt.dateOnly(m.origin_newest_block_time);
    return '<br><span class="origin-span">' + esc(oldest === newest ? newest : oldest + ' – ' + newest) + '</span>';
  }
  // State of one outpoint for the inventory table and filter ('' = not marked).
  function stateOf(outpoint) {
    var m = ((data && data.marks) || []).find(function (x) { return x.outpoint === outpoint; });
    return m ? m.state : '';
  }
  function marks() { return (data && data.marks) || []; }
  function setMessage(text, kind) {
    if (!root) return;
    root.querySelector('#exit-marks-message').innerHTML = text ? '<div class="alert ' + (kind || 'info') + '">' + esc(text) + '</div>' : '';
  }
  function changed() { load(); if (onChange) onChange(); }
  function mark(outpoints) {
    return API.markForExit(outpoints).then(changed).catch(function (err) { setMessage(err.message, 'error'); });
  }
  function unmark(outpoints) {
    return API.unmarkForExit(outpoints).then(changed).catch(function (err) { setMessage(err.message, 'error'); });
  }
  function marksTable() {
    var list = marks();
    if (!list.length) return '<p class="hint">No UTXO is marked for exit. Mark UTXOs in the table below.</p>';
    return '<div style="overflow-x:auto"><table class="acq-table exit-marks-table"><thead><tr><th>TXID:VOUT</th><th>BTC</th>' +
      '<th>State</th><th>Origin (lineage)</th><th>Marked</th><th>Actions</th></tr></thead><tbody>' + list.map(function (m) {
        var actions = '';
        if (m.state === 'MARKED' || m.state === 'NO_EXIT' || m.state === 'DONE') {
          actions = '<button class="btn small" data-mark-remove="' + esc(m.outpoint) + '">Unmark</button>';
        }
        if (m.state === 'SPENT_UNKNOWN_TX') {
          actions = '<label>Spending TXID <input type="text" class="mono" data-mark-spending-input="' + esc(m.outpoint) + '" size="20" /></label> ' +
            '<button class="btn small" data-mark-spending="' + esc(m.outpoint) + '">Save TXID</button> ' +
            '<button class="btn small" data-mark-noexit-outpoint="' + esc(m.outpoint) + '">No exit</button>';
        }
        var state = esc(m.state_text) + (m.spending_txid ? '<br><small class="mono">' + esc(Fmt.shortTxid(m.spending_txid, 12)) + '</small>' : '');
        return '<tr data-mark-row="' + esc(m.outpoint) + '"><td class="nowrap"><span class="mono" title="' + esc(m.outpoint) + '">' +
          esc(Fmt.shortOutpoint(m.outpoint)) + '</span>' + Fmt.copyBtn(m.outpoint, 'TXID:VOUT') + '</td><td>' +
          (m.amount_sats == null ? '—' : Fmt.btc(m.amount_sats)) + '</td><td>' + state + '</td><td>' +
          (m.provenance_class ? esc(CLASS_LABELS[m.provenance_class] || '—') + originSpan(m) + '<br><small>' +
            anchorsHtml(m.anchor_acquisition_ids, m.no_acquisition_anchor_outpoints) + '</small>' : '—') +
          '</td><td>' + esc(m.marked_at ? Fmt.date(Date.parse(m.marked_at) / 1000) + ' UTC' : '') + '</td><td>' + actions + '</td></tr>';
      }).join('') + '</tbody></table></div>';
  }
  function previewHtml() {
    var p = data && data.preview;
    if (!p) return '';
    return '<div class="exit-marks-preview"><h4>Preview: Exit of exactly these ' + count(p.utxo_count, 'UTXO', 'UTXOs') + '</h4>' +
      '<p>Class: <strong>' + esc(CLASS_LABELS[p.provenance_class] || p.provenance_class) + '</strong> · Anchors: ' +
      anchorsHtml(p.anchor_acquisition_ids, p.no_acquisition_anchor_outpoints) + '</p><p class="hint">' + esc(p.note) + '</p></div>';
  }
  function coinControlHtml() {
    if (!data || !data.marked_count) return '';
    return '<div class="exit-marks-coin-control"><h4>Coin control list</h4>' +
      '<p class="hint">Select exactly these coins in your wallet. WAMS is watch-only and never signs or sends.</p>' +
      '<textarea id="exit-marks-coin-control" class="mono" rows="' + Math.min(8, data.marked_count + 1) + '" readonly>' +
      esc(data.coin_control) + '</textarea><br><button class="btn small" id="exit-marks-copy">Copy list</button></div>';
  }
  function confirmationsHtml() {
    var c = confirmations;
    if (!c) return '';
    var html = '';
    if (c.transactions.length) {
      // FIX-UI-12: bulk confirmation only once at least two transactions can be ticked;
      // with one, "Review & confirm…" in its row is the only confirmation.
      var bulk = c.transactions.filter(function (t) { return t.bulk_eligible && t.candidate; }).length >= 2;
      html += '<h4>Spent marked UTXOs – confirm exit</h4><p class="hint">WAMS does not detect exchange addresses. ' +
        'A spend is not a sale: record an Exit only if these coins left your self-custody.</p>' +
        '<table class="acq-table exit-confirm-table"><thead><tr><th></th><th>Spending transaction</th><th>Marked inputs</th>' +
        '<th>Outputs not in own custody</th><th>Actions</th></tr></thead><tbody>' + c.transactions.map(function (t) {
          var cand = t.candidate, foreign = cand ? cand.outputs.filter(function (o) { return o.possible_deposit; }) : [];
          return '<tr data-confirm-tx="' + esc(t.spending_txid) + '"><td>' +
            (bulk && t.bulk_eligible ? '<input type="checkbox" class="exit-bulk-check" data-bulk-tx="' + esc(t.spending_txid) + '" />' : '') +
            '</td><td class="mono">' + esc(Fmt.shortTxid(t.spending_txid, 16)) + '<br><small>' +
            esc(cand && cand.suggested_exit_date ? cand.suggested_exit_date : 'unconfirmed') + '</small></td><td>' +
            count(t.marks.length, 'UTXO', 'UTXOs') + ' · ' + Fmt.btc(t.marked_sats) + ' BTC</td><td>' +
            (cand ? count(foreign.length, 'output', 'outputs') + (foreign.length ? ' · ' + foreign.map(function (o) {
              return Fmt.btc(o.amount_sats) + ' BTC';
            }).join(', ') : '') : '—') +
            (t.change_hint ? '<div class="alert warn exit-change-hint">' + esc(t.change_hint.text) + ' (' + esc(t.change_hint.wallets.join(', ')) + ')</div>' : '') +
            (t.bulk_eligible ? '' : '<br><small class="hint">' + esc(t.bulk_reasons.join(' ')) + '</small>') +
            '</td><td>' + (cand ? '<button class="btn small" data-confirm-single="' + esc(t.spending_txid) + '">Review &amp; confirm…</button> ' : '') +
            '<button class="btn small" data-confirm-noexit="' + esc(t.spending_txid) + '">No exit</button></td></tr>';
        }).join('') + '</tbody></table>' + (bulk ?
        '<div class="exit-bulk"><label>Exchange / Broker <input type="text" id="exit-bulk-broker" placeholder="optional" /></label> ' +
        '<label>Reference <input type="text" id="exit-bulk-reference" placeholder="optional" /></label> ' +
        '<button class="btn" id="exit-bulk-confirm">Confirm ticked exits</button>' +
        '<p class="hint">Bulk confirmation is possible only for a confirmed transaction with exactly one output not in own custody. ' +
        'Ambiguous transactions are confirmed one by one in the Exit editor.</p></div>' : '') +
        '<div id="exit-editor-slot"></div>';
    }
    if ((c.load_errors || []).length) {
      html += '<div class="alert error">' + c.load_errors.map(function (e) {
        return 'Transaction ' + esc(e.txid) + ' could not be loaded from the node: ' + esc(e.reason);
      }).join('<br>') + '</div>';
    }
    return html;
  }
  function draw() {
    if (!root) return;
    var body = root.querySelector('#exit-marks-body');
    if (!data) { body.innerHTML = '<p>Loading exit marks…</p>'; return; }
    var open = data.open_confirmations || 0;
    body.innerHTML = '<p>' + count(data.marked_count, 'UTXO', 'UTXOs') + ' marked · ' + Fmt.btc(data.marked_total_sats) + ' BTC' +
      (open ? ' · <strong>' + count(open, 'open exit confirmation', 'open exit confirmations') + '</strong>' : '') + '</p>' +
      marksTable() + previewHtml() + coinControlHtml() + confirmationsHtml() +
      (data.unknown_spenders ? '<p class="hint exit-index-hint">The node could not name the spending transaction ' +
        '(confirmed spends need txospenderindex). Enter the TXID from your wallet; WAMS accepts it only if that transaction spends the marked UTXO.</p>' : '');
    wire(body);
  }
  function wire(body) {
    body.querySelectorAll('[data-mark-remove]').forEach(function (b) { b.onclick = function () { unmark([b.dataset.markRemove]); }; });
    body.querySelectorAll('[data-mark-anchor]').forEach(function (b) {
      b.onclick = function () { var k = b.dataset.markAnchor.split(':'); App.openOutpoint(k[0], Number(k[1])); };
    });
    body.querySelectorAll('[data-mark-spending]').forEach(function (b) {
      b.onclick = function () {
        var op = b.dataset.markSpending, input = body.querySelector('[data-mark-spending-input="' + op + '"]');
        API.exitMarkSpending({ outpoint: op, spending_txid: ((input && input.value) || '').trim() }).then(changed)
          .catch(function (err) { setMessage(err.message, 'error'); });
      };
    });
    body.querySelectorAll('[data-mark-noexit-outpoint]').forEach(function (b) {
      b.onclick = function () { noExit({ outpoint: b.dataset.markNoexitOutpoint }); };
    });
    body.querySelectorAll('[data-confirm-noexit]').forEach(function (b) {
      b.onclick = function () { noExit({ spending_txid: b.dataset.confirmNoexit }); };
    });
    body.querySelectorAll('[data-confirm-single]').forEach(function (b) {
      b.onclick = function () { confirmSingle(b.dataset.confirmSingle); };
    });
    var copy = body.querySelector('#exit-marks-copy');
    if (copy) copy.onclick = function () {
      // FIX-UI-10: the shared copy logic also works on plain HTTP (LAN).
      Fmt.copyText(data.coin_control, function (ok) {
        if (ok) setMessage('Copied ' + count(data.marked_count, 'outpoint', 'outpoints') + '.');
        else setMessage('Copy failed; select the list and copy it manually.', 'warn');
      });
    };
    Fmt.bindCopy(body);
    var bulk = body.querySelector('#exit-bulk-confirm');
    if (bulk) bulk.onclick = confirmBulk;
  }
  function noExit(payload) {
    if (!confirm('Close this mark without an Exit? The coins are treated as spent, not as an Exit.')) return;
    API.exitMarkNoExit(payload).then(changed).catch(function (err) { setMessage(err.message, 'error'); });
  }
  function transaction(txid) {
    return ((confirmations && confirmations.transactions) || []).find(function (t) { return t.spending_txid === txid; });
  }
  function confirmSingle(txid) {
    var t = transaction(txid);
    if (!t || !t.candidate) return;
    var slot = root.querySelector('#exit-editor-slot');
    window.AcquisitionsPage.openExitEditorForCandidate(root, slot, t.candidate, {
      notice: t.change_hint ? t.change_hint.text + ' (' + t.change_hint.wallets.join(', ') + ')' : null,
      onSaved: function () { setMessage('Exit recorded.'); changed(); }
    });
  }
  function confirmBulk() {
    var ticked = [];
    root.querySelectorAll('.exit-bulk-check').forEach(function (c) { if (c.checked) ticked.push(transaction(c.dataset.bulkTx)); });
    ticked = ticked.filter(function (t) { return t && t.bulk_eligible && t.candidate; });
    if (!ticked.length) { setMessage('Tick at least one transaction.', 'warn'); return; }
    if (!confirm('Record ' + count(ticked.length, 'Exchange Exit', 'Exchange Exits') + '? The selected output of each transaction marks ' +
      'the end of tracked self-custody; no sale or Disposal is created.')) return;
    var broker = root.querySelector('#exit-bulk-broker').value.trim() || null;
    var reference = root.querySelector('#exit-bulk-reference').value.trim() || null;
    var done = 0, failed = [], generation = epoch;
    var chain = Promise.resolve();
    ticked.forEach(function (t) {
      chain = chain.then(function () {
        var payload = window.AcquisitionsPage.exitPayloadForCandidate(t.candidate, { broker: broker, reference: reference });
        return API.createExchangeExit(payload).then(function () { done += 1; }).catch(function (err) {
          failed.push(Fmt.shortTxid(t.spending_txid, 12) + ': ' + err.message);
        });
      });
    });
    chain.then(function () {
      if (generation !== epoch) return;
      setMessage(count(done, 'Exit', 'Exits') + ' recorded' + (failed.length ? '; not recorded: ' + failed.join(' | ') : '.'),
        failed.length ? 'warn' : 'info');
      changed();
    });
  }
  function load() {
    if (!root) return;
    var generation = ++epoch;
    API.exitMarks().then(function (r) {
      if (generation !== epoch) return;
      data = r; draw();
      if (onChange) onChange('loaded');
      if (r.open_transactions) {
        API.exitMarkConfirmations().then(function (c) {
          if (generation !== epoch) return;
          confirmations = c; draw();
        }).catch(function (err) { if (generation === epoch) setMessage(err.message, 'error'); });
      } else { confirmations = null; }
    }).catch(function (err) {
      if (generation !== epoch) return;
      root.querySelector('#exit-marks-body').innerHTML = '<p role="alert">Exit marks unavailable. ' + esc(err.message) + '</p>';
    });
  }
  function render(el, options) {
    root = el; data = null; confirmations = null; onChange = (options && options.onChange) || null;
    root.innerHTML = '<h3>Exit marks</h3><p class="hint">Mark UTXOs you plan to sell, select exactly these coins in your wallet, and ' +
      'after the next recheck confirm the Exit. WAMS does not detect exchange addresses; an Exit is recorded only when you confirm it.</p>' +
      '<p><a class="btn small" id="exit-marks-plan" href="/#plan-exit">Plan exit for an amount…</a></p>' +
      '<div id="exit-marks-message" aria-live="polite"></div><div id="exit-marks-body"></div>';
    draw();
    load();
  }
  function stop() { ++epoch; root = null; }
  return { render: render, stop: stop, reload: load, mark: mark, unmark: unmark, stateOf: stateOf };
})();

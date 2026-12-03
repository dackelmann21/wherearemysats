// Address reserve counter and "xpub refresh required" messages (FEAT-ADDR-1).
// Data: GET /api/inventory/address-reserve (never addresses or keys).
// Stage 1 (LOW, half or more of a branch used): yellow hint on the wallet page
// and the dashboard. Stage 2 (EXHAUSTED, no free address in a branch): red
// permanent banner at the top of the app and next to the wallet's holdings.
// No message can be dismissed; it disappears once a discovery refilled the
// reserve (the levels are derived from the saved data only).
window.AddressReserve = (function () {
  var NAMES = { receive: 'Receive', change: 'Change' };
  var bannerToken = 0;
  function esc(value) { return Fmt.esc(String(value == null ? '' : value)); }
  function when(iso) { return iso ? Fmt.date(Date.parse(iso) / 1000) + ' UTC' : 'not yet rechecked'; }
  function discoveries(wallet) { return wallet.discoveries || []; }
  function multi(wallet) { return discoveries(wallet).length > 1; }
  function keyName(d) { return d.label || d.account_path || ('discovery #' + d.discovery_id); }
  function branchText(d, levels) {
    return d.branches.filter(function (b) { return !levels || levels.indexOf(b.level) >= 0; }).map(function (b) {
      return NAMES[b.branch] + ' ' + Math.max(0, b.free) + '/' + b.size;
    }).join(', ');
  }
  // Worst branches of a wallet for its message, e.g. "Change 8/20".
  function affected(wallet, levels) {
    return discoveries(wallet).filter(function (d) { return levels.indexOf(d.level) >= 0; }).map(function (d) {
      return (multi(wallet) ? keyName(d) + ': ' : '') + branchText(d, levels);
    }).join('; ');
  }
  function button(wallet) {
    return ' <button class="btn small reserve-discover" data-reserve-wallet="' + esc(wallet.wallet_name) + '">Start discovery</button>';
  }
  // "Address reserve: Receive x/N, Change y/N (as of last recheck)".
  function counterLine(wallet) {
    return discoveries(wallet).map(function (d) {
      return '<p class="reserve-counter" data-reserve-counter="' + esc(wallet.wallet_name) + '">Address reserve' +
        (multi(wallet) ? ' (' + esc(keyName(d)) + ')' : '') + ': ' + esc(branchText(d)) +
        ' <small>(as of last recheck: ' + esc(when(d.checked_at)) + ')</small></p>';
    }).join('');
  }
  function lowHint(wallet) {
    return '<div class="alert warn reserve-low" data-reserve-level="LOW">Wallet ' + esc(wallet.wallet_name) +
      ': address reserve low (' + esc(affected(wallet, ['LOW'])) + '). xpub refresh recommended.' + button(wallet) + '</div>';
  }
  function exhaustedWarning(wallet, title) {
    return '<div class="alert error reserve-exhausted" role="alert" data-reserve-level="EXHAUSTED"><strong>' +
      (title ? 'xpub refresh required – Wallet ' + esc(wallet.wallet_name) : 'Wallet ' + esc(wallet.wallet_name) + ': xpub refresh required') +
      '</strong> (' + esc(affected(wallet, ['EXHAUSTED'])) + '). New addresses of this wallet are no longer detected; ' +
      'holdings may be incomplete.' + button(wallet) + '</div>';
  }
  // Message of one wallet by level; '' when its reserve is fine.
  function message(wallet) {
    if (wallet.level === 'EXHAUSTED') return exhaustedWarning(wallet, false);
    if (wallet.level === 'LOW') return lowHint(wallet);
    return '';
  }
  function lowHints(data) {
    return ((data && data.wallets) || []).filter(function (w) { return w.level === 'LOW'; }).map(lowHint).join('');
  }
  function banner(data) {
    return ((data && data.wallets) || []).filter(function (w) { return w.level === 'EXHAUSTED'; }).map(function (w) {
      return exhaustedWarning(w, true);
    }).join('');
  }
  function bind(container) {
    container.querySelectorAll('.reserve-discover').forEach(function (b) {
      b.addEventListener('click', function () { window.WalletDiscoveryPage.openFor(b.dataset.reserveWallet); });
    });
  }
  function load() { return API.addressReserve(); }
  // The permanent red banner at the top of the app. Kept on a failed request:
  // a lost request must not hide a stage-2 warning.
  function refreshBanner() {
    var el = document.getElementById ? document.getElementById('reserve-banner') : document.querySelector('#reserve-banner');
    if (!el || typeof API.addressReserve !== 'function') return;
    var token = ++bannerToken;
    load().then(function (data) {
      if (token !== bannerToken) return;
      el.innerHTML = banner(data);
      el.hidden = !el.innerHTML;
      bind(el);
    }).catch(function () {});
  }
  return { counterLine: counterLine, lowHint: lowHint, lowHints: lowHints, message: message, banner: banner,
           bind: bind, load: load, refreshBanner: refreshBanner };
})();

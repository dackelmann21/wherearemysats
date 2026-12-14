# How WAMS works

This page explains, for interested users, how WhereAreMySats (WAMS) is built and what
its terms mean. For installation and operation see [INSTALL.md](INSTALL.md); for an
introduction see [README.md](README.md); for the security model see
[SECURITY.md](SECURITY.md).

## Architecture

WAMS runs as **one Docker container** on a Linux host. Inside it, a Python backend
(FastAPI) serves the REST API and the static web interface. There is no separate
database server and no external service. The backend is one process (one uvicorn
worker, also when `WEB_CONCURRENCY` is set); the state of running background jobs is
kept in memory.

- **Bitcoin Core node.** WAMS reads blockchain data only from your own node over JSON-RPC
  (`txindex` and `txospenderindex` are required, `blockfilterindex=basic` is recommended
  for wallet discovery). It never writes to the node, never signs and never broadcasts.
  Optionally, your own Electrs server can serve as a fallback for address lookups.
  See [NODE_SETUP.md](NODE_SETUP.md).
- **SQLite database.** Everything WAMS knows, from traces and classifications to
  acquisitions, exits and wallet observations, lives in one SQLite file in the
  `lineage-data` volume together with the saved node settings. The schema is upgraded
  by forward-only migrations when a new version starts; the database is never
  downgraded, so back it up before every update ([UPGRADE.md](UPGRADE.md)).
- **Start sequence.** WAMS opens the database and compares its schema version with the one
  the program expects. Same version: it starts. Older: it first copies the database to
  `backups/` in the data volume, checks the copy (`integrity_check`), and only then runs the
  migrations; if the copy fails, WAMS stops and the database stays unchanged. Newer: WAMS
  stops with `schema version mismatch`. A new installation needs no copy. The last 3 copies
  are kept.
- **Browser UI.** A plain JavaScript single-page application without build step and
  without third-party scripts, served from the container. It talks only to the WAMS
  API on the same origin. Interactive API documentation is available at `/docs`.
- **No login.** Access is controlled by where the port is published and by the host
  firewall or a reverse proxy. By default the port is reachable only on the host itself.

RPC credentials are stored server-side (environment or a settings file with mode 0600)
and are never sent to the browser. Extended public keys for wallet discovery are parsed
in memory only and never stored or logged; the node is only asked about derived
addresses. Discovery stores, besides the used addresses, a finite reserve of the next
unused receive and change addresses (default 20 per branch); whoever has the database
can see these future addresses.

## Basic terms

- **Acquisition.** The exact on-chain output (`TXID:VOUT`) with which coins entered your
  self-custody, for example the withdrawal from a purchase, with optional date, source,
  reference and notes. Acquisitions are your records; WAMS does not reconstruct
  exchange-internal purchases or balances.
- **Exit (Exchange Exit).** A transaction in which coins left your self-custody towards an
  exchange. An exit is a custody boundary, not a sale: WAMS records no prices, gains or
  holding periods.
- **Provenance.** The on-chain path between acquisitions and current wallet outputs or
  exits. Every current output is shown as `ACQUISITION` (descends from documented
  acquisitions), `NO_ACQUISITION` (entered self-custody without an acquisition record),
  `MIXED` (both kinds of origin merged in one transaction) or `UNRESOLVED` (the required
  lineage is incomplete). `MIXED` is a structural fact, not a quality judgement: when
  several inputs meet several outputs, the blockchain does not say which input ended up
  where, and WAMS does not invent such a share.
- **No acquisition (verified).** A `NO_ACQUISITION` origin that you reviewed and marked as
  verified, optionally with a source and a note (for example a payout or a gift). It stays
  a neutral statement about your records; it does not claim or deny ownership.
- **Needs Review.** Open questions that only you can answer: a current output whose
  required lineage is incomplete (`UNRESOLVED`), an acquisition with a spend from your
  own custody that is neither explained as a transfer nor recorded as an exit, or a
  conflict between ownership evidence and a custody boundary. Open items are not errors;
  they mark where the picture is incomplete. "Needs Review" is distinct from "No
  acquisition (verified)".
- **Owned, external, custodial.** For every output on a path WAMS keeps the blockchain
  fact (the output exists and is spent or unspent) separate from the ownership evidence
  (imported address, wallet discovery, your explicit confirmation) and from the custody
  interpretation (for example a deposit to an exchange). Direct evidence always wins over
  heuristics; unknown is neither owned nor external.

## Data flow

1. **Wallet setup.** You import known addresses or run a one-time wallet discovery from an
   extended public key. The result is a registry of addresses with the evidence for each
   one, plus an address reserve of the next unused addresses per branch. A manual recheck
   asks the node for the current unspent outputs of these addresses and of the reserve and
   stores them as the wallet inventory; a reserve address with an output becomes a saved
   address. When the reserve of a wallet runs low, WAMS asks for another discovery
   ("xpub refresh required").
2. **Records.** You record acquisitions (single or CSV import) and, when coins went to an
   exchange, exits. Both refer to exact outputs and transactions.
3. **Tracing.** From an acquisition or any start output, WAMS asks the node for each
   transaction and its spending transaction and walks forward through splits, merges and
   transfers. Outputs that are yours are followed; external outputs end a branch. The
   same engine walks backwards from current outputs to find their origins.
4. **Classification.** The stored traces, inventory and records are combined into the
   provenance classes, the coverage figures on the dashboard and the review queues.
   Nothing here is computed from prices or external data.
5. **Reports and exports.** The Blockchain History Report shows recorded exits of selected
   years with their path back to the documented origins; CSV exports deliver the same
   facts as tables. Sensitive free text is excluded from exports by default.

## Selling coins: mark, sell, confirm

1. **Sort by origin.** Wallet Inventory shows for every current UTXO its documented
   origins and their dates ("Origin from"): the block time of each anchor output, plus the
   acquisition date you entered. With several origins the span from the oldest to the
   newest is shown; sorting uses the newest. Unresolved origins are "unknown" and sort
   last. These are data only: no prices, no holding period, no suggestion what to sell.
2. **Mark.** Mark the UTXOs you want to sell ("Mark for exit"). The "Exit marks" view
   shows their sum, their origins, the class an exit of exactly these UTXOs would have and
   a `TXID:VOUT` list for the coin control of your wallet.
3. **Sell in your wallet.** WAMS is watch-only; you select the coins and send them in your
   own wallet.
4. **Recheck.** After "Recheck saved addresses" WAMS shows which marked UTXOs were spent
   and by which transaction ("Spent – confirm exit"); the dashboard counts open
   confirmations. Without the node's `txospenderindex` you enter the spending TXID
   yourself.
5. **Confirm.** **WAMS does not detect exchange addresses.** A spend becomes an exit only
   when you confirm it: one by one in the exit editor (you select the output that went to
   the exchange) or in bulk for transactions with exactly one output outside your
   wallet. "No exit" closes a mark without an exit, for example for a payment or a move
   to another wallet of yours. The acquisition then shows "Partly exited", "Fully
   exited" or "Not held, no exit".

### Plan exit: UTXOs for an amount

**Wallet Setup → Plan exit** (also linked from "Exit marks") answers the question before step 2:
which UTXOs fit the amount you want to sell? It only reads; nothing is stored until you turn a
proposal into exit marks.

- **Whole UTXOs, no change.** Two proposals are shown, "Just above" and "Just below" the
  amount, each with sum and deviation. WAMS calculates no fees: if you send whole UTXOs
  without change, the network fee is deducted from the amount.
- **Clean UTXOs first.** Only UTXOs of class `ACQUISITION` are proposed. If they do not reach the
  amount, WAMS shows what is missing and offers to fill up with `MIXED` UTXOs; these rows are
  marked, and the resulting class is shown. The class is the one the exit marks show for the
  same UTXOs. It describes the documented origins and says nothing about how an exchange reacts.
- **Oldest origin first.** The order is "Origin from" (the newest origin of a UTXO), then
  `TXID:VOUT`. The oldest UTXOs are taken up to the one that would exceed the amount; after
  that, younger ones that still fit are added, and the last one is exchanged when another one
  comes closer. The same input always gives the same proposal.
- **Tick and untick.** Every UTXO of a proposal has a checkbox; at first all are ticked. Sum,
  deviation, class and origins follow the ticked UTXOs, and copying, CSV and the exit mark use
  exactly these. The class is calculated by the server for this selection, not derived from the
  rows. A selection below the amount is allowed; WAMS only says by how much. A new proposal
  starts with everything ticked.
- **Amount in EUR or USD.** WAMS has no price feed and never asks an external service: you enter
  the BTC price by hand and save it, one per currency, with the time of entering it. After
  24 hours WAMS suggests to check it. The amount is converted into whole sats (rounded half
  up) and planned like an amount in sats. Sum and deviation are also shown in the currency, as
  an "estimate at entered price". A proposal keeps the price it was planned with; its CSV has
  three more columns (currency, price, time of the price). Exit marks and exits store no
  fiat value.
- **Number format.** For EUR, USD and the price, point and comma both work as decimal separator
  (at most two decimals), and space, point or comma as thousands separator: `1500`, `1500,50`,
  `1.500,50`, `1,500.50`, `1 500,50`. One point or comma followed by exactly three digits
  (`1.234`) could mean two numbers; WAMS rejects it instead of guessing.
- **Never proposed:** UTXOs with unresolved origins, with origins only outside an acquisition,
  unconfirmed ones, ones in an open exit mark, and ones the last recheck did not confirm as
  unspent. WAMS shows how many were left out and why.
- **Basis is the last recheck**, not a new query to the node. Its time is shown; after one hour
  WAMS suggests "Recheck saved addresses".

Long operations (node scans, large imports, reports over many records) run in the
background inside the container; the UI polls for progress. WAMS is built for one
operator at a time.

## Address reuse

WAMS marks every address it knows that **received in more than one transaction**: your own
addresses (imported, confirmed or found by wallet discovery) and foreign addresses from
traces and analyses. Several outputs to the same address in one transaction count as one
use. Reuse weakens privacy because it links transactions on-chain; WAMS shows it so you can
avoid it. The marking is a **hint only**: it changes no ownership, no report class, no
Blockchain History Report and no CSV export.

Two values are shown and never mixed up:

- **"Reused ≥N" (dashed badge): known in WAMS.** N transactions with an output to the
  address are stored in WAMS. This is a lower bound: WAMS only knows the transactions you
  loaded through traces, analyses, acquisitions, exits and wallet scans.
- **"Reused N ✓" (solid badge): verified on-chain.** The address view ("Check on node") or
  "Check all own addresses" on Wallet Inventory counted all confirmed receiving
  transactions on your node up to the block shown. If WAMS later learns more transactions
  than were verified, the known count applies and the check is shown as outdated.

The check uses your node's **block filter index** (`blockfilterindex=basic`, the same index
wallet discovery uses) or, only when that is missing, your own Electrs (`ELECTRS_URL`).
Without both, WAMS says which index is missing and keeps the lower bound. No external
service is asked. "Check all own addresses" covers your Known Addresses; foreign
addresses are checked one by one from the address view. The list **Wallet Setup → Reused
Addresses** shows all reused addresses with filters for own/foreign, wallet and status.

## Activity log

The page **Activity** lists what changed in WAMS and when: every change you made (adding,
editing or deleting acquisitions, exits, marks, ownership and custody decisions, addresses,
origin decisions, node settings) and every background run (wallet discovery, recheck,
re-run of all traces, analysis jobs, address scans, reuse checks) with its start, its end
and the result or the reason it failed. Each entry names the action, the object (TXID:VOUT,
address, ID) and the old and new values. Free-text notes and comments are recorded only as
"note changed", never with their text.

The log is append-only and only documents changes: WAMS never computes anything from it,
and it is not part of the Blockchain History Report or any export. Single entries cannot be
edited or deleted, and nothing is deleted automatically; you can clear the whole log, or
the entries before a date, on the Activity page ("Clear log…", confirmed by typing `CLEAR`).
One entry then records the clearing. It starts with the update to 0.23.0; earlier history
is not filled in.

## Limits

- **Only what the node and your records contain.** WAMS uses no block explorer and no
  other external data. A missing acquisition shows up as an open review item.
- **No sat identity through merges.** Paths through transactions with several inputs and
  outputs are shown as mixed; WAMS assigns no shares and proves no individual sat.
- **Not a proof of ownership.** Which addresses are yours is your statement. WAMS
  documents on-chain connections and what you recorded; it cannot verify ownership.
- **On-chain self-custody only.** What happens inside an exchange, a custodial service or
  a Lightning wallet is outside its view. Do not mark such outputs as owned; record them
  where they enter your wallet as an acquisition or a no-acquisition origin.
- **Mainnet wallet features.** Address import, wallet discovery and inventory work with
  mainnet keys and addresses; signet is useful for trying the flow
  ([SIGNET.md](SIGNET.md)).
- **Not a tax report.** No purchase or sale prices, no gains, no holding periods; an exit is not a sale.

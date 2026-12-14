"""Exit planner (FEAT-COIN-1): whole UTXOs for an amount, before the exit.

Read-only. The user enters an amount, the planner proposes current UTXOs of the
Wallet Inventory whose Exit keeps the class ACQUISITION; MIXED ones are used
only on request, after all clean ones. Nothing is stored or logged: marking a
proposal "for exit" goes through ``exit_marks`` like any other mark.

Class and anchors come from the evaluation behind the exit marks
(``exit_marks.input_evidence``), and the class of a selection is merged with
the same ``add_input_evidence``, so a proposal shows the class that the exit
mark preview shows for the same UTXOs.

``selection`` evaluates a part of a proposal the user ticked (FEAT-COIN-1b) with
the same facts, exclusions and class evaluation.

With a BTC price entered by hand (FEAT-COIN-2) every selection also carries the
estimated fiat value of its sum and deviation. The price never influences which
UTXOs are chosen: the planner gets sats, as before.

The basis is the last recheck, not the node: ``snapshot`` carries its time.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from backend import btc_price
from backend.acquisitions import exit_marks
from backend.persistence.inventory import metadata, population_keys
from backend.registry.wallet_attribution import effective_wallet_matches
from backend.reporting.coverage import Evidence
from backend.reporting.csv_exports import btc, iso_time, render_csv, safe_text
from backend.reporting.exit_provenance import add_input_evidence
from backend.reporting.read_data import ReadBudgetExceeded, revision, rows, selected_rows
from backend.reuse.model import annotations as reuse_annotations

MAX_AMOUNT_SATS = btc_price.MAX_SATS
RECHECK_AFTER = timedelta(hours=1)
MAX_SELECTION = 10_000  # outpoints per selection request

# Why a UTXO is never proposed; the first matching reason counts.
REASONS = {
    "NOT_UNSPENT": "Not confirmed as unspent by the last recheck",
    "UNCONFIRMED": "Not confirmed in a block yet",
    "OPEN_EXIT_MARK": "Already in an open exit mark",
    "UNRESOLVED": "Origin unresolved (no established anchor)",
    "NO_ACQUISITION": "Origin without an acquisition",
}

CSV_COLUMNS = ("txid", "vout", "amount_sats", "btc_amount", "origin_from", "origin_oldest", "provenance_class",
               "acquisition_ids", "no_acquisition_anchors", "wallets", "address_reuse")
# Appended only when the amount was planned in fiat (FEAT-COIN-2).
CSV_PRICE_COLUMNS = ("price_currency", "btc_price", "price_entered_at")


class ExitPlanError(Exception):
    """Rejected request (HTTP 400)."""
    status = 400


# --- selection: pure functions over {"amount_sats", ...} in age order --------

def age_key(utxo):
    """Oldest origin first ("Origin from" = newest anchor, the sort key of the
    Wallet Inventory), unknown dates last, then the smaller TXID:VOUT."""
    newest = utxo["origin_newest_block_time"]
    return newest is None, newest or 0, utxo["txid"], utxo["vout"]


def _total(utxos):
    return sum(u["amount_sats"] for u in utxos)


def _without(pool, chosen):
    taken = {(u["txid"], u["vout"]) for u in chosen}
    return [u for u in pool if (u["txid"], u["vout"]) not in taken]


def _close(pool, base, target):
    """``base`` plus the one UTXO that reaches ``target`` with the smallest excess."""
    gap = target - _total(base)
    fitting = [u for u in _without(pool, base) if u["amount_sats"] >= gap]
    return base + [min(fitting, key=lambda u: u["amount_sats"])] if fitting else None


def choose(pool, target):
    """``(over, under)`` for ``target`` > 0 from ``pool`` in age order; None if impossible.

    Both start with the oldest UTXOs up to the one that would exceed the
    target. *under* then goes on in age order with every UTXO that still fits;
    its last one is replaced when another one comes closer. *over* closes the
    gap with a single UTXO: from the oldest ones directly, or, when that comes
    closer, from *under*. Ties keep the older UTXO (``min``/``max`` return the
    first). No subset search; linear in the pool."""
    if _total(pool) < target:
        return None, list(pool) or None
    oldest, total = [], 0
    for u in pool:
        if total + u["amount_sats"] > target:
            break
        oldest.append(u)
        total += u["amount_sats"]
    under = list(oldest)
    for u in pool[len(oldest):]:
        if total + u["amount_sats"] <= target:
            under.append(u)
            total += u["amount_sats"]
    if under and total < target:
        base = under[:-1]
        room = target - _total(base)
        best = max((u for u in _without(pool, base) if u["amount_sats"] <= room), key=lambda u: u["amount_sats"])
        if best["amount_sats"] > under[-1]["amount_sats"]:
            under = base + [best]
    if _total(under) == target:
        return under, under
    candidates = [c for c in (_close(pool, oldest, target), _close(pool, under, target)) if c]
    over = min(candidates, key=_total)
    return over, (over if _total(over) == target else under or None)


# --- reading ------------------------------------------------------------------

async def snapshot(db, now=None):
    """Time of the last recheck: the oldest scan of a saved address. A recheck
    is recommended when it is older than an hour, missing or incomplete."""
    now = now or datetime.now(timezone.utc)
    (row,) = await rows(db, "SELECT MIN(s.scanned_at) AS at FROM wallet_inventory_scopes s "
                            "JOIN known_addresses k ON k.address = s.address "
                            "WHERE k.key_access = 1 AND s.scan_mode != 'STALE_NODE'")
    incomplete = (await metadata(db))["refresh_required"]
    old = row["at"] is None or now - datetime.fromisoformat(row["at"]) > RECHECK_AFTER
    return {"as_of": row["at"], "incomplete": incomplete, "recheck_recommended": old or incomplete}


async def options(db):
    """What the view needs before the first request: wallets and snapshot time."""
    return {"wallets": (await metadata(db))["wallets"], "snapshot": await snapshot(db)}


async def _wallets_by_address(db, addresses):
    """Current wallet assignment per address, the rule of the Wallet Inventory."""
    known = {r["address"]: r for r in await selected_rows(db, "known_addresses", "address", addresses)}
    evidence, conflicts = defaultdict(list), defaultdict(list)
    for target, table in ((evidence, "address_evidence"), (conflicts, "address_conflicts")):
        for r in await selected_rows(db, table, "address", addresses):
            target[r["address"]].append(r)
    return {a: sorted({m["wallet_id"] for m in effective_wallet_matches(known.get(a), evidence[a], conflicts[a])})
            for a in addresses}


async def _population(db, wallets):
    """Wallet Inventory outputs with their stored facts. Addresses without key
    access are no holdings and left out, as on the Wallet Inventory."""
    stored = await rows(db, "SELECT i.txid, i.vout, i.address, o.amount_sats, o.spend_status, o.block_height "
                            "FROM wallet_inventory_outputs i LEFT JOIN outpoints o ON o.txid = i.txid AND o.vout = i.vout "
                            "WHERE NOT EXISTS (SELECT 1 FROM known_addresses k WHERE k.address = i.address "
                            "AND k.key_access = 0) ORDER BY i.txid, i.vout")
    names = await _wallets_by_address(db, {r["address"] for r in stored})
    for r in stored:
        r["wallets"] = names[r["address"]]
    return [r for r in stored if not wallets or set(wallets) & set(r["wallets"])]


def _reason(utxo, current, marks):
    """First reason that needs no lineage, or None."""
    key = (utxo["txid"], utxo["vout"])
    mark = marks.get(key)
    if (key not in current or utxo["spend_status"] != "UNSPENT" or not utxo["amount_sats"]
            or mark == exit_marks.DONE):
        return "NOT_UNSPENT"
    if utxo["block_height"] is None:
        return "UNCONFIRMED"
    if mark in (exit_marks.MARKED, exit_marks.SPENT, exit_marks.SPENT_UNKNOWN_TX):
        return "OPEN_EXIT_MARK"
    return None


# --- answer -------------------------------------------------------------------

def _csv(utxos, price):
    extra = (price.currency, btc_price.plain(price.price), iso_time(price.entered_at.timestamp())) if price else ()
    return render_csv(CSV_COLUMNS + (CSV_PRICE_COLUMNS if price else ()), ((
        u["txid"], u["vout"], u["amount_sats"], btc(u["amount_sats"]), iso_time(u["origin_newest_block_time"]),
        iso_time(u["origin_oldest_block_time"]), u["provenance_class"],
        ",".join(str(a) for a in u["anchor_acquisition_ids"]), " | ".join(u["no_acquisition_anchor_outpoints"]),
        safe_text(" | ".join(u["wallets"])), u["reuse_status"], *extra) for u in utxos))


def _selection(utxos, amount, evidence, price=None):
    """One selection with the class an Exit of exactly these UTXOs would have.
    Its origin span covers the spans of the UTXOs; unknown as soon as one is."""
    if not utxos:
        return None
    merged = Evidence()
    for u in utxos:
        add_input_evidence(merged, evidence[u["txid"], u["vout"]])
    total = _total(utxos)
    dated = all(u["origin_newest_block_time"] is not None for u in utxos)
    fiat = {"fiat": {"currency": price.currency, "total": str(btc_price.to_fiat(total, price.price)),
                     "deviation": str(btc_price.to_fiat(total - amount, price.price))}} if price else {}
    return dict(exit_marks.lineage_fields(merged), **fiat, utxos=utxos, utxo_count=len(utxos), total_sats=total,
                deviation_sats=total - amount,
                origin_oldest_block_time=min(u["origin_oldest_block_time"] for u in utxos) if dated else None,
                origin_newest_block_time=max(u["origin_newest_block_time"] for u in utxos) if dated else None,
                csv=_csv(utxos, price))


def _check_amount(amount_sats):
    if not 0 < amount_sats <= MAX_AMOUNT_SATS:
        raise ExitPlanError("The amount must be between 1 sat and 21,000,000 BTC.")


async def _with_lineage(db, engine, utxos):
    """``(evidence, entries, reuse)``: evidence per key; in the given order every
    UTXO as it is shown, with class, anchors, origin span and reuse status; the
    reuse annotations by address."""
    if not utxos:
        return {}, [], {}
    evidence, _ = await exit_marks.input_evidence(db, engine, {"pool": [(u["txid"], u["vout"]) for u in utxos]})
    spans = await exit_marks.origin_spans(db, evidence)
    reuse = await reuse_annotations(db, {u["address"] for u in utxos})
    entries = []
    for u in utxos:
        key = (u["txid"], u["vout"])
        entries.append(dict(outpoint=f"{key[0]}:{key[1]}", txid=key[0], vout=key[1], amount_sats=u["amount_sats"],
                            address=u["address"], wallets=u["wallets"], **spans[key],
                            **exit_marks.lineage_fields(evidence[key]),
                            reuse_status=(reuse.get(u["address"]) or {}).get("status", "UNCHECKED")))
    return evidence, entries, reuse


async def selection(db, engine, outpoints, amount_sats, price=None):
    """Sum, deviation, class, anchors, origin span and CSV of exactly these
    UTXOs, in the given order. Only UTXOs a proposal may contain are accepted."""
    _check_amount(amount_sats)
    if not outpoints:
        raise ExitPlanError("Select at least one UTXO.")
    try:
        keys = [exit_marks.parse_outpoint(o) for o in outpoints]
    except exit_marks.ExitMarkError as exc:
        raise ExitPlanError(str(exc)) from None
    if len(set(keys)) != len(keys):
        raise ExitPlanError("A UTXO is selected more than once.")
    before = await revision(db)
    current = await population_keys(db)
    marks = {(m["txid"], m["vout"]): m["state"] for m in await exit_marks.list_marks(db)}
    population = {(u["txid"], u["vout"]): u for u in await _population(db, ())}
    for key in keys:
        if key not in population:
            raise ExitPlanError(f"{key[0]}:{key[1]} is not a current UTXO of the wallet inventory.")
        _reject(key, _reason(population[key], current, marks))
    evidence, utxos, _ = await _with_lineage(db, engine, [population[k] for k in keys])
    for key, u in zip(keys, utxos):
        _reject(key, u["provenance_class"])
    if await revision(db) != before:
        raise ReadBudgetExceeded("Evidence changed; retry.")
    result = _selection(utxos, amount_sats, evidence, price)
    del result["utxos"]  # the view has the rows already
    return dict(result, outpoints=[u["outpoint"] for u in utxos], amount_sats=amount_sats)


def _reject(key, reason):
    if reason in REASONS:
        raise ExitPlanError(f"{key[0]}:{key[1]} cannot be selected: {REASONS[reason]}.")


async def suggest(db, engine, amount_sats, wallets=(), include_mixed=False, price=None):
    _check_amount(amount_sats)
    unknown = sorted(set(wallets) - set((await metadata(db))["wallets"]))
    if unknown:
        raise ExitPlanError("Unknown wallet in the filter.")
    before = await revision(db)
    current = await population_keys(db)
    marks = await exit_marks.list_marks(db)
    mark_states = {(m["txid"], m["vout"]): m["state"] for m in marks}
    excluded, usable = dict.fromkeys(REASONS, 0), []
    for u in await _population(db, wallets):
        reason = _reason(u, current, mark_states)
        if reason:
            excluded[reason] += 1
        else:
            usable.append(u)

    pools = {"ACQUISITION": [], "MIXED": []}
    evidence, entries, reuse = await _with_lineage(db, engine, usable)
    for u in entries:
        pool = pools.get(u["provenance_class"])
        if pool is None:
            excluded[u["provenance_class"]] += 1
        else:
            pool.append(u)
    for pool in pools.values():
        pool.sort(key=age_key)
    snapshot_info = await snapshot(db)
    if await revision(db) != before:
        raise ReadBudgetExceeded("Evidence changed; retry.")

    clean, mixed = pools["ACQUISITION"], pools["MIXED"]
    over, under = choose(clean, amount_sats)
    shortfall = max(0, amount_sats - _total(clean))
    stage2 = None
    if include_mixed and shortfall:
        # Every clean UTXO first, then MIXED ones by the same rule for the rest.
        more_over, more_under = choose(mixed, shortfall)
        stage2 = {"over": _selection(clean + more_over if more_over else None, amount_sats, evidence, price),
                  "under": _selection(clean + more_under if more_under else None, amount_sats, evidence, price),
                  "shortfall_sats": max(0, shortfall - _total(mixed))}
    marked = [m for m in marks if m["state"] == exit_marks.MARKED]
    proposals = [s for s in (over, under) if s]
    shown = {u["address"] for s in proposals for u in s} | ({u["address"] for u in clean + mixed} if stage2 else set())
    return {
        "amount_sats": amount_sats, "wallets": sorted(set(wallets)), "snapshot": snapshot_info,
        "clean": {"utxo_count": len(clean), "total_sats": _total(clean)},
        "mixed": {"utxo_count": len(mixed), "total_sats": _total(mixed)},
        "stage1": {"over": _selection(over, amount_sats, evidence, price),
                   "under": _selection(under, amount_sats, evidence, price)},
        "shortfall_sats": shortfall, "stage2": stage2,
        "excluded": [{"reason": r, "label": label, "utxo_count": excluded[r]}
                     for r, label in REASONS.items() if excluded[r]],
        # A new mark joins these; the exit mark preview covers all marked UTXOs.
        "marked": {"utxo_count": len(marked), "total_sats": sum(int(m["amount_sats"] or 0) for m in marked)},
        "address_reuse": {a: reuse[a] for a in sorted(shown) if a in reuse},
        "note": exit_marks.PREVIEW_NOTE,
        **({"btc_price": price.view()} if price else {}),
    }

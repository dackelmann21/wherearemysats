"""Exit marks of current UTXOs (FEAT-EXIT-1).

The user marks current Wallet Inventory UTXOs "for exit", sells them in the own
wallet, and WAMS - after the next recheck - notices that a marked UTXO was
spent and names the spending transaction. That is a proposal only
(``SPENT != SOLD``): an Exit is created solely by the user's confirmation
through the existing Exchange Exit service, with all its checks.

A mark never stores an Exit, a class or an anchor. "Done by Exit X" is derived
from the Exchange Exit of the spending transaction. Class and anchors are read
from the evaluator behind ``exit_provenance_rows`` whenever they are shown.
"""

from __future__ import annotations

from datetime import datetime, timezone

from backend.reporting.read_data import rows
from backend.rpc.bitcoin import BlockNotSyncedError, NodeUnreachableError, RpcError, RpcTimeoutError
from backend.validation import canonical_txid


class ExitMarkError(Exception):
    """Rejected mark operation (HTTP 400 unless ``status`` says otherwise)."""
    status = 400


class ExitMarkConflict(ExitMarkError):
    """The mark is in a state that does not allow the operation (HTTP 409)."""
    status = 409


class ExitMarkNotFound(ExitMarkError):
    status = 404


# Display states. DONE is derived from the Exit of the spending transaction.
MARKED, SPENT, SPENT_UNKNOWN_TX, NO_EXIT, DONE = "MARKED", "SPENT", "SPENT_UNKNOWN_TX", "NO_EXIT", "DONE"

_MARKS = ("SELECT m.txid, m.vout, m.status, m.marked_at, m.spending_txid, m.spending_source, "
          "m.spent_detected_at, m.closed_at, o.amount_sats, o.address, o.block_time, o.block_height, "
          "e.id AS exit_id FROM exit_marks m "
          "LEFT JOIN outpoints o ON o.txid = m.txid AND o.vout = m.vout "
          "LEFT JOIN exchange_exits e ON e.txid = m.spending_txid "
          "ORDER BY m.marked_at, m.txid, m.vout")


def _now():
    return datetime.now(timezone.utc).isoformat()


def state(mark):
    if mark["status"] == "MARKED":
        return MARKED
    if mark["status"] == "NO_EXIT":
        return NO_EXIT
    if mark.get("exit_id") is not None:
        return DONE
    return SPENT if mark["spending_txid"] else SPENT_UNKNOWN_TX


def state_text(mark):
    s = state(mark)
    return {MARKED: "Marked for exit", SPENT: "Spent – confirm exit",
            SPENT_UNKNOWN_TX: "Spent – spending transaction unknown",
            NO_EXIT: "Spent, no exit", DONE: f"Done by Exit #{mark.get('exit_id')}"}[s]


def parse_outpoint(value):
    """``TXID:VOUT`` -> canonical key; raises ExitMarkError."""
    try:
        txid, vout = str(value).rsplit(":", 1)
        key = (canonical_txid(txid), int(vout))
    except (ValueError, TypeError):
        raise ExitMarkError(f"Invalid outpoint {str(value)[:80]!r}; expected TXID:VOUT.") from None
    if key[1] < 0:
        raise ExitMarkError("Invalid outpoint: VOUT must not be negative.")
    return key


async def list_marks(db):
    result = []
    for m in await rows(db, _MARKS):
        m["outpoint"] = f"{m['txid']}:{m['vout']}"
        m["state"], m["state_text"] = state(m), state_text(m)
        result.append(m)
    return result


def open_counts(marks):
    """Open confirmations: spending transactions with a marked input and no
    Exit yet, plus marks whose spending transaction is not known."""
    open_txids = {m["spending_txid"] for m in marks if m["state"] == SPENT}
    unknown = sum(1 for m in marks if m["state"] == SPENT_UNKNOWN_TX)
    return {"open_transactions": len(open_txids), "unknown_spenders": unknown,
            "open_confirmations": len(open_txids) + unknown}


async def mark(db, outpoints):
    keys = sorted({parse_outpoint(o) for o in outpoints})
    if not keys:
        raise ExitMarkError("Select at least one UTXO.")
    current = {(r["txid"], r["vout"]) for r in await rows(db, "SELECT txid, vout FROM wallet_inventory_outputs")}
    missing = [k for k in keys if k not in current]
    if missing:
        raise ExitMarkError(f"{missing[0][0]}:{missing[0][1]} is not a current UTXO of the wallet inventory.")
    now = _now()
    for txid, vout in keys:
        # An existing mark stays as it is; a closed "no exit" mark of an
        # outpoint that is current again (replaced spend) is marked anew.
        await db.db.execute(
            "INSERT INTO exit_marks (txid, vout, status, marked_at) VALUES (?, ?, 'MARKED', ?) "
            "ON CONFLICT(txid, vout) DO UPDATE SET status = 'MARKED', marked_at = excluded.marked_at, "
            "spending_txid = NULL, spending_source = NULL, spent_detected_at = NULL, closed_at = NULL "
            "WHERE exit_marks.status = 'NO_EXIT'", (txid, vout, now))
    await db.db.commit()
    return len(keys)


async def unmark(db, outpoints):
    keys = sorted({parse_outpoint(o) for o in outpoints})
    marks = {(m["txid"], m["vout"]): m for m in await list_marks(db)}
    for key in keys:
        m = marks.get(key)
        if m is None:
            raise ExitMarkNotFound(f"{key[0]}:{key[1]} is not marked.")
        if m["state"] in (SPENT, SPENT_UNKNOWN_TX):
            raise ExitMarkConflict(f"{key[0]}:{key[1]} was spent: confirm the exit or choose 'No exit' first.")
    for txid, vout in keys:
        await db.db.execute("DELETE FROM exit_marks WHERE txid = ? AND vout = ?", (txid, vout))
    await db.db.commit()
    return len(keys)




async def input_evidence(db, engine, inputs_by_key):
    """Per-input and merged evidence from the evaluator behind
    ``exit_provenance_rows`` (same call as the Exit editor, FX-1)."""
    import asyncio
    import time

    from backend.config import get_settings
    from backend.reporting.exit_provenance import exit_input_evidence
    from backend.reporting.read_data import ReadBudgetExceeded

    settings = get_settings()
    try:
        async with asyncio.timeout(settings.coverage_timeout):
            return await exit_input_evidence(db, engine, inputs_by_key, settings,
                                             time.monotonic() + settings.coverage_timeout)
    except TimeoutError as exc:
        raise ReadBudgetExceeded("Exit mark provenance budget exceeded; retry.") from exc


def lineage_fields(evidence):
    return dict(provenance_class=evidence.provenance_class,
                anchor_acquisition_ids=sorted(evidence.acquisitions),
                no_acquisition_anchor_outpoints=[f"{k[0]}:{k[1]}" for k in sorted(evidence.no_acquisition_anchors)])


PREVIEW_NOTE = ("Class an Exit of exactly these UTXOs would have, read from their lineage. It describes the "
                "documented origins only; it is no assessment and no recommendation.")


async def origin_spans(db, evidences):
    """Origin date span per evidence (FIX-ORIGIN-1 point 6), the same rule as the
    inventory column "Origin from": block times of the anchor outputs; unknown for
    an UNRESOLVED lineage or an anchor without a cached block time."""
    from backend.reporting.no_acquisition import _block_times

    anchors = {e_id: e.acquisition_origins | e.no_acquisition_anchors for e_id, e in evidences.items()}
    txids = {k[0] for keys in anchors.values() for k in keys}
    times = await _block_times(db, txids) if txids else {}
    spans = {}
    for e_id, e in evidences.items():
        known = [times.get(k[0]) for k in anchors[e_id]]
        dated = e.provenance_class != "UNRESOLVED" and bool(known) and None not in known
        spans[e_id] = dict(origin_oldest_block_time=min(known) if dated else None,
                           origin_newest_block_time=max(known) if dated else None)
    return spans


async def overview(db, engine):
    """The "Exit marks" view: marks, the sum and anchors of the open ones, the
    class preview of an Exit of exactly these UTXOs and the coin-control list.

    Spent marks still waiting for a confirmation keep their lineage (class,
    anchors, origin span): spending does not change where a UTXO came from
    (FIX-ORIGIN-1 point 6). Sum, preview and coin control stay MARKED only."""
    marks = await list_marks(db)
    active = [m for m in marks if m["state"] == MARKED]
    spent = [m for m in marks if m["state"] in (SPENT, SPENT_UNKNOWN_TX)]
    keys = [(m["txid"], m["vout"]) for m in active]
    groups = {name: [(m["txid"], m["vout"]) for m in group]
              for name, group in (("preview", active), ("spent", spent)) if group}
    preview = None
    if groups:
        per_input, per_exit = await input_evidence(db, engine, groups)
        spans = await origin_spans(db, per_input)
        for m in active + spent:
            key = (m["txid"], m["vout"])
            m.update(lineage_fields(per_input[key]), **spans[key])
    if keys:
        preview = dict(lineage_fields(per_exit["preview"]), utxo_count=len(keys), note=PREVIEW_NOTE)
    return {"marks": marks, **open_counts(marks),
            "marked_count": len(active),
            "marked_total_sats": sum(int(m["amount_sats"] or 0) for m in active),
            "preview": preview,
            "coin_control": "\n".join(m["outpoint"] for m in active)}


_OUTAGES = (NodeUnreachableError, RpcTimeoutError, BlockNotSyncedError)


async def _spender(db, rpc, key):
    """Spending txid of a spent outpoint, or None; ``index_missing`` when the
    node has no ``txospenderindex`` (a confirmed spend cannot be resolved).

    The node is asked first so a replaced mempool spend is corrected; the
    cached spend relation is the fallback. Outages propagate."""
    try:
        found = await rpc.get_tx_spending_prevout([key], mempool_only=False)
    except _OUTAGES:
        raise
    except RpcError:
        cached = await db.get_spend(*key)
        return (cached or {}).get("spending_txid"), True
    txid = next((e.get("spendingtxid") for e in found or [] if e.get("spendingtxid")), None)
    if txid is None:
        cached = await db.get_spend(*key)
        txid = (cached or {}).get("spending_txid")
    return txid, False


async def detect_spent(db, rpc):
    """After a recheck: find marked UTXOs that were spent (FEAT-EXIT-1).

    Checks MARKED and still open SPENT marks against the node's UTXO set
    including the mempool. A spent mark gets its spending transaction when the
    node can name it; a mark that is unspent again (replaced or dropped
    mempool spend) returns to MARKED. Marks done by an Exit or closed with
    "no exit" are not touched. Node outages propagate; nothing is written then
    for the remaining marks.
    """
    marks = [m for m in await list_marks(db) if m["state"] in (MARKED, SPENT, SPENT_UNKNOWN_TX)]
    result = {"checked": len(marks), "newly_spent": 0, "spender_unknown": 0, "index_missing": False}
    now = _now()
    for m in marks:
        key = (m["txid"], m["vout"])
        current = await rpc.get_txout(*key, include_mempool=True)
        if current is not None:
            if m["status"] == "SPENT":
                await db.db.execute(
                    "UPDATE exit_marks SET status = 'MARKED', spending_txid = NULL, spending_source = NULL, "
                    "spent_detected_at = NULL WHERE txid = ? AND vout = ?", key)
            continue
        spending_txid, index_missing = await _spender(db, rpc, key)
        result["index_missing"] |= index_missing
        if spending_txid is None and m["spending_source"] == "MANUAL":
            spending_txid = m["spending_txid"]  # a verified manual entry stays
        source = (m["spending_source"] if spending_txid and spending_txid == m["spending_txid"]
                  else "NODE" if spending_txid else None)
        if m["status"] == "MARKED":
            result["newly_spent"] += 1
        if spending_txid is None:
            result["spender_unknown"] += 1
        await db.db.execute(
            "UPDATE exit_marks SET status = 'SPENT', spending_txid = ?, spending_source = ?, "
            "spent_detected_at = COALESCE(spent_detected_at, ?) WHERE txid = ? AND vout = ?",
            (spending_txid, source, now, *key))
    await db.db.commit()
    return result


async def set_spending_txid(db, engine, outpoint, spending_txid):
    """Manual TXID entry when the node cannot name the spender (no index).

    Accepted only when that transaction really spends the marked outpoint and
    the node no longer holds the outpoint as unspent."""
    key = parse_outpoint(outpoint)
    try:
        spending_txid = canonical_txid(spending_txid or "")
    except ValueError:
        raise ExitMarkError("The spending TXID must be a 64-character hex string.") from None
    m = next((m for m in await list_marks(db) if (m["txid"], m["vout"]) == key), None)
    if m is None:
        raise ExitMarkNotFound(f"{key[0]}:{key[1]} is not marked.")
    if m["state"] in (DONE, NO_EXIT):
        raise ExitMarkConflict("This mark is already closed.")
    if await engine.rpc.get_txout(*key, include_mempool=True) is not None:
        raise ExitMarkConflict(f"{key[0]}:{key[1]} is still unspent according to the node.")
    try:
        tx = await engine.load_transaction(spending_txid, persist_ownership=False)
    except _OUTAGES:
        raise
    except Exception:
        raise ExitMarkError(f"Transaction {spending_txid} could not be loaded from the node.") from None
    inputs = {(getattr(i, "txid", None), getattr(i, "vout", None)) for i in tx.inputs}
    if key not in inputs:
        raise ExitMarkError(f"Transaction {spending_txid} does not spend {key[0]}:{key[1]}.")
    await db.db.execute(
        "UPDATE exit_marks SET status = 'SPENT', spending_txid = ?, spending_source = 'MANUAL', "
        "spent_detected_at = COALESCE(spent_detected_at, ?) WHERE txid = ? AND vout = ?",
        (spending_txid, _now(), *key))
    await db.db.commit()


async def close_without_exit(db, spending_txid=None, outpoint=None):
    """"No exit": close the open marks of one spending transaction (or one
    mark whose spending transaction is unknown) without an Exit."""
    marks = await list_marks(db)
    if spending_txid is not None:
        try:
            spending_txid = canonical_txid(spending_txid)
        except ValueError:
            raise ExitMarkError("The spending TXID must be a 64-character hex string.") from None
        targets = [m for m in marks if m["state"] == SPENT and m["spending_txid"] == spending_txid]
    else:
        key = parse_outpoint(outpoint)
        targets = [m for m in marks if (m["txid"], m["vout"]) == key and m["state"] in (SPENT, SPENT_UNKNOWN_TX)]
    if not targets:
        raise ExitMarkNotFound("No open spent mark for this selection.")
    now = _now()
    for m in targets:
        await db.db.execute("UPDATE exit_marks SET status = 'NO_EXIT', closed_at = ? WHERE txid = ? AND vout = ?",
                            (now, m["txid"], m["vout"]))
    await db.db.commit()
    return len(targets)


CHANGE_HINT = "Possibly change on an address not yet known – xpub refresh required"


async def _change_reserve_short(db, marks):
    """Wallets of the marked inputs whose change reserve is low or exhausted
    (FEAT-ADDR-1 counter)."""
    from backend.persistence.address_reserve import reserve_status
    addresses = {m["address"] for m in marks if m.get("address")}
    if not addresses:
        return []
    marks_sql = ",".join("?" for _ in addresses)
    wallets = {r["wallet_name"] for r in await rows(
        db, f"SELECT DISTINCT wallet_name FROM known_addresses WHERE address IN ({marks_sql})", tuple(addresses))}
    short = []
    for w in (await reserve_status(db)).get("wallets", []):
        if w["wallet_name"] not in wallets:
            continue
        if any(b["branch"] == "change" and b["level"] in ("LOW", "EXHAUSTED")
               for d in w.get("discoveries", []) for b in d.get("branches", [])):
            short.append(w["wallet_name"])
    return sorted(short)


def bulk_check(candidate):
    """Bulk confirmation only for an unambiguous transaction: exactly one
    output not in own custody, a confirmed block date, at least one input that
    the Exit service can store, and no input that needs the per-source
    self-custody confirmation of the editor."""
    reasons = []
    foreign = [o for o in candidate.outputs if o.possible_deposit]
    if len(foreign) != 1:
        reasons.append(f"{len(foreign)} outputs not in own custody; select the exit output in the editor.")
    if not candidate.suggested_exit_date:
        reasons.append("Not confirmed yet; no exit date can be proposed.")
    if not any(i.acquisition_id is not None or i.unattributed for i in candidate.inputs):
        reasons.append("No input with an Acquisition anchor; the Exit service cannot record it.")
    if any(i.ownership_confirmed for i in candidate.inputs):
        reasons.append("An input needs the self-custody confirmation of the editor.")
    return reasons


async def confirmations(db, engine):
    """Open spending transactions of marked UTXOs, each with the Exit editor
    candidate of exactly that transaction (FX-1 inputs, outputs not in own
    custody), the marked inputs, bulk eligibility and the change hint."""
    from backend.acquisitions.exchange_exit_service import candidates_for_transactions
    from backend.models.schemas import ExchangeExitCandidateLoadError

    marks = await list_marks(db)
    by_tx = {}
    for m in marks:
        if m["state"] == SPENT:
            by_tx.setdefault(m["spending_txid"], []).append(m)
    load_errors: list[ExchangeExitCandidateLoadError] = []
    candidates = {c.txid: c for c in await candidates_for_transactions(db, engine, list(by_tx), load_errors)}
    items = []
    for txid, tx_marks in by_tx.items():
        candidate = candidates.get(txid)
        item = {"spending_txid": txid, "marks": [m["outpoint"] for m in tx_marks],
                "marked_sats": sum(int(m["amount_sats"] or 0) for m in tx_marks),
                "candidate": candidate.model_dump() if candidate else None, "change_hint": None}
        if candidate is None:
            error = next((e.reason for e in load_errors if e.txid == txid), None)
            item["bulk_reasons"] = [f"Transaction could not be loaded from the node: {error}" if error else
                                    "No output outside own custody; this spend is no exit candidate."]
        else:
            item["bulk_reasons"] = bulk_check(candidate)
            foreign = [o for o in candidate.outputs if o.possible_deposit]
            short = await _change_reserve_short(db, tx_marks) if len(foreign) > 1 else []
            if short:
                item["change_hint"] = dict(text=CHANGE_HINT, wallets=short)
        item["bulk_eligible"] = not item["bulk_reasons"]
        items.append(item)
    items.sort(key=lambda i: ((i["candidate"] or {}).get("block_height") is None,
                              (i["candidate"] or {}).get("block_height") or 0, i["spending_txid"]))
    unknown = [m for m in marks if m["state"] == SPENT_UNKNOWN_TX]
    return {"transactions": items, "unknown_spenders": [m["outpoint"] for m in unknown],
            "load_errors": [e.model_dump() for e in load_errors]}

"""Provenance v1 overlay on the existing Coverage DAG and Wallet Inventory.

The trusted local installation is the owner scope (no multi-user accounts).
Annotations additionally isolate Bitcoin networks; wallet labels are attribution,
not principals. Classification is request-local and is never backfilled as truth.
"""
import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

from backend.config import get_settings
from backend.reporting.coverage import (DocumentationGraph, Evidence, _ancestry, documentation_context,
                                        CoverageUTXO, DocumentationCoverage, CoverageBucket,
                                        outside_current_wallets, wallet_observation_context)
from backend.models.schemas import OutputInfo
from backend.persistence.inventory import metadata as inventory_metadata
from backend.reporting.context import ReportContext
from backend.reporting.filters import matches
from backend.reporting.wallet_positions import classify_locations
from backend.reporting.read_data import ReadData, ReadBudgetExceeded, input_keys, revision, rows
from backend.reporting.origin_resolution import (OriginResolutions, LineageSummary, lineage_summary,
                                                 COVERAGE_OF_CLASS, PROVENANCE_CLASSES as CLASSES)
CLASSIFICATION_VERSION = 2


class InventoryUTXO(CoverageUTXO, LineageSummary):
    provenance_class: str
    position_status: str
    lineage_complete: bool
    unresolved_reasons: list[str]
    no_acquisition_anchor_outpoints: list[str]
    anchors: list[dict]
    documented_path_acquisition_ids: list[int]
    # FEAT-EXIT-1: origin date per UTXO (see ``origin_dates``).
    origin_anchors: list[dict] = []
    origin_date_status: str = 'UNKNOWN'
    origin_oldest_block_time: int | None = None
    origin_newest_block_time: int | None = None


class InventoryReport(DocumentationCoverage):
    utxos: list[InventoryUTXO]
    coverage_totals: dict[str, CoverageBucket]
    classification_version: int
    # FEAT-REUSE-1: reuse status of the UTXO addresses (hint only).
    address_reuse: dict[str, dict] = {}


def network_scope(engine):
    return getattr(getattr(engine.rpc, "settings", None), "btc_network", get_settings().btc_network)


def outpoint(key):
    return f"{key[0]}:{key[1]}"


async def provenance_graph(db, engine, keys, settings, deadline, *, capture_paths=False, report=None):
    report = report or ReportContext()
    resolutions = report.origin_resolutions or await OriginResolutions.load(db)
    data = await ReadData.load(db, engine, {k[0] for k in keys}, limit=settings.coverage_max_outpoints)
    anchors, boundaries, required, conflicts = await documentation_context(db, data.outputs, origin_resolutions=resolutions)
    frontier_txids = set()

    async def entry_stops(frontier):
        frontier_txids.update(k[0] for k in frontier)
        batch = await ReadData.load(db, engine, {k[0] for k in frontier},
                                    limit=settings.coverage_max_outpoints)
        return {k for k, o in batch.outputs.items()
                if o.ownership_status != "OWNED"}

    transactions = await _ancestry(db, keys, set(anchors) | boundaries | set(resolutions.decisions),
                                  settings.coverage_max_transactions, frontier_stops=entry_stops,
                                  transaction_budget=report.transaction_sets.get('provenance'))
    txids = {k[0] for k in keys} | set(transactions) | frontier_txids
    for raw in transactions.values():
        txids.update(txid for txid, _ in input_keys(raw))
    data = await ReadData.load(db, engine, txids, limit=settings.coverage_max_outpoints)
    anchors, boundaries, required, conflicts = await documentation_context(db, data.outputs, origin_resolutions=resolutions)
    return DocumentationGraph(transactions, anchors, boundaries, required, conflicts,
                             deadline=deadline, self_custody_outputs=data.outputs, capture_paths=capture_paths,
                             origin_resolutions=resolutions), data


async def saved_wallet_observations(db, engine, settings, deadline, *, population=None,
                                    observed_keys=None, acquisitions=None, report=None):
    """Saved report membership with the strict origin frontier, without legacy ancestry."""
    observed = await wallet_observation_context(db, engine, settings, deadline,
        population=population, observed_keys=observed_keys, acquisitions=acquisitions, report=report)
    try:
        async with asyncio.timeout(settings.coverage_timeout):
            graph, _ = await provenance_graph(db, engine, set(observed.current_keys), settings, deadline, report=report)
    except TimeoutError as exc:
        raise ReadBudgetExceeded('Provenance execution budget exceeded; retry.') from exc
    managed, outside = [], []
    for key in sorted(observed.current_keys):
        item = observed.observations[key]
        if key in observed.keys:
            managed.append(item)
            continue
        def evidence_link():
            evidence = graph.evaluate(key)
            # A current value conflict withholds the linkage (as in the legacy diagnostic).
            return evidence, 'NEEDS_REVIEW' if item.reasons else evidence.link_state
        connected = outside_current_wallets(observed, key, evidence_link)
        if connected is not None:
            outside.append(SimpleNamespace(outpoint=item.outpoint, acquisition_ids=sorted(connected)))
    return SimpleNamespace(population='CURRENT_WALLET_INVENTORY',
        inventory=await inventory_metadata(db), utxos=managed, utxo_count=len(managed),
        total_sats=sum(u.amount_sats for u in managed), lineage_graph=graph,
        acquisition_wallet_positions=classify_locations(observed.locations, managed, outside))


async def annotations(db, engine):
    return {(r["txid"], r["vout"]): r for r in await rows(db,
        "SELECT * FROM no_acquisition_annotations WHERE network=? ORDER BY txid,vout",
        (network_scope(engine),))}


def anchor_record(key, saved):
    row = saved.get(key, {})
    return dict(outpoint=outpoint(key), txid=key[0], vout=key[1],
                source=row.get("source"), note=row.get("note"), revision=row.get("revision", 0),
                created_at=row.get("created_at"), updated_at=row.get("updated_at"))


def evidence_fields(evidence, saved, resolutions=None, *, include_details=True, foreign_anchors=frozenset()):
    return dict(provenance_class=evidence.provenance_class,
        acquisition_ids=sorted(evidence.acquisitions),
        no_acquisition_anchor_outpoints=[outpoint(k) for k in sorted(evidence.no_acquisition_anchors)],
        anchors=[anchor_record(k, saved) for k in sorted(evidence.no_acquisition_anchors)] if include_details else [],
        lineage_complete=evidence.provenance_class != "UNRESOLVED",
        unresolved_reasons=sorted(evidence.review) or (
            ["No established self-custody origin."] if evidence.provenance_class == "UNRESOLVED" else []),
        **({k: v for k, v in lineage_summary(evidence, resolutions, include_origins=include_details,
                                             foreign_anchors=foreign_anchors).items() if k != 'acquisition_ids'}
           if resolutions is not None else {}))


async def _block_times(db, txids):
    result = {}
    txids = sorted(txids)
    for start in range(0, len(txids), 400):
        chunk = txids[start:start + 400]
        result.update({r["txid"]: r["block_time"] for r in await rows(db,
            "SELECT txid, block_time FROM transactions WHERE txid IN (%s)" % ",".join("?" for _ in chunk),
            tuple(chunk))})
    return result


async def origin_dates(db, positions):
    """Origin date per current UTXO (FEAT-EXIT-1), added to each position.

    The anchors are the established origins of the existing lineage
    evaluation (``origins`` with review status REVIEWED); nothing is assigned
    or weighted. Each carries the block time of its anchor output (on-chain),
    and for an Acquisition the date the user entered. The span runs from the
    oldest to the newest anchor block time; the sort key is the newest. A
    UTXO of class UNRESOLVED, or with an anchor whose block time is not
    cached, has the origin date UNKNOWN (always sorted last).
    """
    txids = {o["txid"] for p in positions for o in p.get("origins") or [] if o["review_status"] == "REVIEWED"}
    times = await _block_times(db, txids) if txids else {}
    for p in positions:
        saved = {a["outpoint"]: a for a in p.get("anchors") or []}
        anchors = []
        for o in p.get("origins") or []:
            if o["review_status"] != "REVIEWED":
                continue
            resolution = o.get("origin_resolution") or {}
            acquisition = resolution.get("type") == "ACQUISITION"
            anchors.append(dict(outpoint=o["outpoint"], txid=o["txid"], vout=o["vout"],
                                anchor_type="ACQUISITION" if acquisition else "NO_ACQUISITION",
                                block_time=times.get(o["txid"]),
                                acquisition_id=resolution.get("acquisition_id") if acquisition else None,
                                acquisition_date=resolution.get("date") if acquisition else None,
                                anchor_source=None if acquisition else (saved.get(o["outpoint"]) or {}).get("source")))
        anchors.sort(key=lambda a: (a["block_time"] is None, a["block_time"] or 0, a["outpoint"]))
        known = [a["block_time"] for a in anchors]
        dated = p.get("provenance_class") != "UNRESOLVED" and bool(anchors) and None not in known
        p.update(origin_anchors=anchors, origin_date_status="KNOWN" if dated else "UNKNOWN",
                 origin_oldest_block_time=min(known) if dated else None,
                 origin_newest_block_time=max(known) if dated else None)
    return positions


async def positions(db, engine, coverage, *, provenance_class=None, position_state=None,
                    wallet=None, offset=0, limit=100, origin_type=None, coverage_status=None, compact=False,
                    report=None):
    settings = get_settings()
    before = await revision(db)
    try:
        async with asyncio.timeout(settings.coverage_timeout):
            keys = {(u.txid, u.vout) for u in coverage.utxos}
            graph = getattr(coverage, 'lineage_graph', None)
            if graph is None:
                graph, _ = await provenance_graph(db, engine, keys, settings,
                                                 time.monotonic() + settings.coverage_timeout, report=report)
            saved = {} if compact else await annotations(db, engine)
            foreign = set() if compact else foreign_decisions(graph)
            result = []
            buckets = {c: dict(utxo_count=0, amount_sats=0) for c in CLASSES}
            for u in coverage.utxos:
                e = graph.evaluate((u.txid, u.vout))
                if e.entry_frontier:
                    e = replace(e, unresolved_origins=e.unresolved_origins | {(u.txid, u.vout)},
                                review=e.review | {'Current output is an unresolved ownership/custody frontier.'},
                                review_issues={**e.review_issues, (u.txid, u.vout): e.review_issues.get((u.txid, u.vout), set()) |
                                    {('EVIDENCE', 'Current output is an unresolved ownership/custody frontier.')}})
                # The current output must agree with the live node observation.
                if "Cached output value differs from current node evidence." in u.reasons:
                    e = replace(e, review=e.review | {"Cached output value differs from current node evidence."},
                                unresolved_origins=e.unresolved_origins | {(u.txid, u.vout)},
                                review_issues={**e.review_issues, (u.txid, u.vout): e.review_issues.get((u.txid, u.vout), set()) |
                                    {('EVIDENCE', 'Cached output value differs from current node evidence.')}})
                fields = evidence_fields(e, saved, graph.origin_resolutions, include_details=not compact,
                                         foreign_anchors=foreign)
                bucket = buckets[fields["provenance_class"]]
                bucket["utxo_count"] += 1
                bucket["amount_sats"] += u.amount_sats
                # CURRENT here describes the verified UTXO, not an Acquisition's
                # independent custody/accounting position_state.
                if compact:
                    result.append(dict(outpoint=u.outpoint, amount_sats=u.amount_sats,
                        wallet_matches=[{'wallet_id': m['wallet_id']} for m in u.wallet_matches],
                        **{k: fields[k] for k in ('provenance_class', 'coverage_status', 'review_status',
                            'unresolved_reasons', 'acquisition_ids', 'no_acquisition_anchor_outpoints')}))
                else:
                    result.append(dict(u.model_dump(), **{
                        **fields, "position_status": "CURRENT",
                        **({'documented_path_acquisition_ids': u.acquisition_ids}
                           if hasattr(u, 'acquisition_ids') else {
                               'legacy_documentation_status': 'NOT_REQUESTED',
                               'documentation_state': None, 'acquisition_provenance': None,
                               'provenance_link_state': None, 'documented_path_acquisition_ids': None})}))
                await asyncio.sleep(0)
            selected = [r for r in result if
                (provenance_class is None or r["provenance_class"] == provenance_class)
                and (position_state is None or r["position_status"] == position_state)
                and (wallet is None or any(m["wallet_id"] == wallet for m in r["wallet_matches"]))]
            if origin_type is not None or coverage_status is not None:
                filters = {k: v for k, v in {'origin_type': origin_type, 'coverage': coverage_status}.items() if v is not None}
                selected = [r for r in selected if matches(r, filters)]
            if not compact:
                await origin_dates(db, selected)
            if await revision(db) != before:
                raise ReadBudgetExceeded("Evidence changed; retry.")
            return dict(api_version=1, classification_version=CLASSIFICATION_VERSION,
                population=coverage.population, inventory=coverage.inventory,
                total_sats=coverage.total_sats, utxo_count=coverage.utxo_count,
                class_totals=buckets, filtered_count=len(selected), offset=offset, limit=limit,
                coverage_totals={COVERAGE_OF_CLASS[c]: b for c, b in buckets.items()},
                positions=selected[offset:offset + limit],
                acquisition_path_coverage=(dict(
                    percentage_bps=coverage.provenance_coverage_percentage_bps,
                    linked_sats=coverage.provenance_linked_sats,
                    total_sats=coverage.total_sats,
                    linked_utxo_count=coverage.provenance_linked_utxo_count)
                    if hasattr(coverage, 'provenance_coverage_percentage_bps') else dict(
                        status='NOT_REQUESTED', percentage_bps=None, linked_sats=None,
                        total_sats=coverage.total_sats, linked_utxo_count=None)))
    except TimeoutError as exc:
        raise ReadBudgetExceeded("Provenance execution budget exceeded; retry.") from exc


async def anchor_detail(db, engine, key):
    """Resolve derived OR previously annotated historical anchors without writes."""
    settings = get_settings()
    before = await revision(db)
    saved = await annotations(db, engine)
    try:
        async with asyncio.timeout(settings.coverage_timeout):
            graph, _ = await provenance_graph(db, engine, {key}, settings,
                                             time.monotonic() + settings.coverage_timeout)
            e = graph.evaluate(key)
    except (ReadBudgetExceeded, TimeoutError):
        if key not in saved:
            raise
        # A historical identity remains authorized even when current lineage
        # cannot be evaluated. In particular users must still be able to clear
        # sensitive annotation text; this grants no new classification evidence.
        e = Evidence(review={"Historical anchor lineage is unavailable or execution-limited."})
    if key not in e.no_acquisition_anchors and key not in saved:
        return None
    if await revision(db) != before:
        raise ReadBudgetExceeded("Evidence changed; retry.")
    return dict(anchor_record(key, saved), **evidence_fields(e, saved),
                currently_derived_anchor=key in e.no_acquisition_anchors)


async def spending_txids(db, key):
    """Cached transactions that spend ``key``: the saved spend, else a bounded cache lookup."""
    candidates = {r['spending_txid'] for r in await rows(db,
        'SELECT spending_txid FROM spends WHERE source_txid=? AND source_vout=?', key)}
    found = set()
    for txid in sorted(candidates):
        raw = (await rows(db, 'SELECT raw_json FROM transactions WHERE txid=?', (txid,)))
        if raw and key in input_keys(_parsed(raw[0]['raw_json'])):
            found.add(txid)
    if not found:
        # Lineage reached ``key`` through a cached descendant; find it by its input reference.
        for r in await rows(db, 'SELECT txid, raw_json FROM transactions WHERE instr(raw_json, ?) > 0',
                            (key[0],), limit=1000):
            if key in input_keys(_parsed(r['raw_json'])):
                found.add(r['txid'])
    return found


def _parsed(raw):
    try:
        return json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None


async def entry_placement(db, engine, key):
    """Where the origin of a foreign output lies: its own receiving output (FIX-ORIGIN-1).

    Read-only. The spending transaction's inputs are split into foreign inputs
    (UNKNOWN or EXTERNAL, no Acquisition; ``foreign_inputs``) and inputs with
    own origin (OWNED, or an Acquisition). Only the latter make a mixed entry
    (``mixed_entry``): then the decision stays on the EXTERNAL input. Otherwise
    the receiving output is unique when the transaction pays exactly one own
    output and that output would be a pure entry once every foreign input is
    EXTERNAL without a decision (evaluated in memory, nothing written).
    Otherwise ``entry_outpoint`` is None and ``reason`` says why.

    ``all_outputs_own`` (FIX-UI-12) is True when every output of the spending
    transaction is known as OWNED: then it looks like a consolidation of own
    coins, and the UI shows a hint before "Not mine". An output with any other
    or unknown ownership makes it False. A hint only; no action depends on it.
    """
    settings = get_settings()
    result = dict(outpoint=outpoint(key), txid=key[0], vout=key[1], ownership_status='UNKNOWN',
                  spending_txid=None, mixed_entry=False, receiving_outputs=[], foreign_inputs=[],
                  entry_outpoint=None, entry_txid=None, entry_vout=None, reason=None, all_outputs_own=False)
    spenders = await spending_txids(db, key)
    if len(spenders) != 1:
        result['reason'] = ('The transaction spending this output is not in the local cache.' if not spenders else
                            'Several cached transactions spend this output.')
        return result
    spender = spenders.pop()
    raw = _parsed((await rows(db, 'SELECT raw_json FROM transactions WHERE txid=?', (spender,)))[0]['raw_json'])
    inputs = sorted(set(input_keys(raw)))
    result['spending_txid'] = spender
    out_keys = {(spender, o['n']) for o in raw.get('vout') or [] if isinstance(o.get('n'), int)}
    async with asyncio.timeout(settings.coverage_timeout):
        graph, data = await provenance_graph(db, engine, {key} | set(inputs) | out_keys, settings,
                                             time.monotonic() + settings.coverage_timeout)
        own = data.outputs.get(key)
        status = own.ownership_status if own else 'UNKNOWN'
        result['ownership_status'] = status
        receiving = sorted(k for k in out_keys if k in data.outputs and data.outputs[k].ownership_status == 'OWNED')
        result['all_outputs_own'] = bool(out_keys) and len(receiving) == len(out_keys)
        result['receiving_outputs'] = [dict(outpoint=outpoint(k), txid=k[0], vout=k[1],
                                            amount_sats=data.outputs[k].value_sats) for k in receiving]
        resolution = graph.origin_resolutions.resolve(key)
        # Classify the further inputs: own origin (mixed entry), foreign, or needing its own review.
        own_origin, foreign, unclear = [], [key], []
        for k in inputs:
            if k == key:
                continue
            info = data.outputs.get(k)
            k_status = info.ownership_status if info else 'UNKNOWN'
            if k_status == 'OWNED' or graph.origin_resolutions.resolve(k)['type'] == 'ACQUISITION':
                own_origin.append(k)
            elif k_status == 'CUSTODIAL_DEPOSIT' or k in graph.boundaries or k in graph.conflicts:
                unclear.append(k)
            else:
                foreign.append(k)
        result['mixed_entry'] = bool(own_origin)
        result['foreign_inputs'] = [dict(outpoint=outpoint(k), txid=k[0], vout=k[1],
                                         ownership_status=(data.outputs[k].ownership_status
                                                           if k in data.outputs else 'UNKNOWN'),
                                         has_decision=k in graph.origin_resolutions.decisions)
                                    for k in sorted(foreign)]
        if status == 'OWNED':
            result['reason'] = 'This output is owned; its origin lies further back.'
        elif status == 'CUSTODIAL_DEPOSIT' or key in graph.boundaries:
            result['reason'] = 'This output is a custody boundary; use the custody workflow.'
        elif key in graph.conflicts:
            result['reason'] = 'This output has an unresolved ownership conflict.'
        elif resolution['type'] == 'ACQUISITION':
            result['reason'] = f"This output is linked to Acquisition #{resolution['acquisition_id']}."
        elif key not in data.outpoints:
            result['reason'] = 'This output is not in the local cache.'
        elif not receiving:
            result['reason'] = 'The spending transaction pays no own output.'
        elif len(receiving) > 1:
            result['reason'] = (f'The spending transaction pays {len(receiving)} own outputs. Mark this output '
                                'as not mine, then review each receiving output.')
        elif own_origin:
            result['reason'] = ('The spending transaction also spends an own output or an output with an '
                                'Acquisition. Mark this output as not mine; the decision then stays on this '
                                'input so the other inputs keep their origins.')
        elif unclear:
            result['reason'] = ('A further input of the spending transaction is a custody boundary or has an '
                                'ownership conflict. Mark this output as not mine, then review the receiving output.')
        else:
            entry = receiving[0]
            # What-if: every foreign input EXTERNAL and without a decision, nothing written.
            outputs = dict(data.outputs)
            resolutions = graph.origin_resolutions
            for k in foreign:
                outputs[k] = (outputs.get(k) or OutputInfo(txid=k[0], vout=k[1], outpoint=outpoint(k))
                              ).model_copy(update={'ownership_status': 'EXTERNAL'})
                resolutions = resolutions.without_decision(k)
            graph.self_custody_outputs = outputs
            graph.origin_resolutions = resolutions
            graph.memo.clear()
            graph._truncated_memo.clear()
            e = graph.evaluate(entry)
            taken = graph.origin_resolutions.resolve(entry)
            if taken['type'] == 'ACQUISITION':
                result['reason'] = f"The receiving output already has Acquisition #{taken['acquisition_id']}."
            elif taken['type'] == 'NO_ACQUISITION':
                result['reason'] = 'The receiving output already has a No-Acquisition decision.'
            elif (entry in graph.boundaries or entry in graph.conflicts or e.unresolved_origins != {entry}
                  or e.acquisitions or e.no_acquisition_anchors):
                result['reason'] = 'The receiving output has further evidence to review.'
            else:
                result.update(entry_outpoint=outpoint(entry), entry_txid=entry[0], entry_vout=entry[1])
    return result


def foreign_decisions(graph):
    """Decisions on outputs that are not owned, except the mixed-entry exception (FIX-ORIGIN-1).

    Read-only projection of an evaluated graph. The exception is an EXTERNAL
    input of a cached transaction whose further inputs include an OWNED output
    or an output with an Acquisition; all-foreign inputs (a batch payout) are
    no exception.
    """
    outputs = graph.self_custody_outputs or {}
    keys = {k for k in graph.origin_resolutions.decisions
            if k not in outputs or outputs[k].ownership_status != 'OWNED'}
    if not keys:
        return set()
    mixed = set()
    for raw in graph.transactions.values():
        inputs = set(input_keys(raw))
        if any(k in outputs and outputs[k].ownership_status == 'OWNED' or k in graph.origin_resolutions.acquisitions
               for k in inputs):
            mixed.update(k for k in inputs if k in keys)
    return {k for k in keys if not (k in mixed and k in outputs and outputs[k].ownership_status == 'EXTERNAL')}


async def anchor_placement_check(db, engine):
    """Read-only check in the style of ``allocation_check`` (FIX-ORIGIN-1).

    Lists every stored No-Acquisition decision on an output that is not owned,
    with its unique own receiving output when there is one. Nothing is moved.
    """
    decisions = sorted((r['txid'], r['vout']) for r in await rows(db,
        'SELECT txid, vout FROM provenance_origin_resolutions ORDER BY txid, vout'))
    data = await ReadData.load(db, engine, {k[0] for k in decisions}) if decisions else None
    affected = []
    for key in decisions:
        out = data.outputs.get(key)
        if out is not None and out.ownership_status == 'OWNED':
            continue
        placement = await entry_placement(db, engine, key)
        if placement['ownership_status'] == 'EXTERNAL' and placement['mixed_entry']:
            continue  # the permitted mixed-entry exception
        affected.append({k: placement[k] for k in ('outpoint', 'txid', 'vout', 'ownership_status',
                                                    'entry_outpoint', 'reason')})
    return dict(affected=affected, count=len(affected),
                movable_count=sum(a['entry_outpoint'] is not None for a in affected))


async def origin_detail(db, engine, key):
    """Origin actions target a frontier, not a multi-origin descendant.

    FIX-ORIGIN-1: a No-Acquisition decision is offered only on an own output.
    A foreign output gets its ownership question and its receiving output
    (``origin_placement``) instead; the only exception is an EXTERNAL input
    of a transaction with further inputs (mixed entry).
    """
    settings = get_settings()
    before = await revision(db)
    async with asyncio.timeout(settings.coverage_timeout):
        graph, data = await provenance_graph(db, engine, {key}, settings,
                                             time.monotonic() + settings.coverage_timeout)
        resolution = graph.origin_resolutions.resolve(key)
        e = graph.evaluate(key)
        if await revision(db) != before:
            raise ReadBudgetExceeded('Evidence changed; retry.')
        own = data.outputs.get(key)
        status = own.ownership_status if own else 'UNKNOWN'
        frontier = (key in data.outputs and key not in graph.boundaries
                    and key not in graph.conflicts and resolution['type'] != 'ACQUISITION'
                    and (resolution['type'] == 'NO_ACQUISITION' or e.entry_frontier or
                         (e.unresolved_origins == {key} and not e.acquisitions and not e.no_acquisition_anchors)))
        placement = None
        if status != 'OWNED' and frontier:
            placement = await entry_placement(db, engine, key)
            if await revision(db) != before:
                raise ReadBudgetExceeded('Evidence changed; retry.')
        mixed_exception = status == 'EXTERNAL' and placement is not None and placement['mixed_entry']
        return dict(txid=key[0], vout=key[1], outpoint=outpoint(key), origin_resolution=resolution,
                    ownership_status=status,
                    can_resolve_no_acquisition=frontier and (status == 'OWNED' or mixed_exception),
                    ownership_question=placement is not None and status not in ('EXTERNAL', 'OWNED')
                        and resolution['type'] != 'NO_ACQUISITION',
                    anchor_on_foreign_output=placement is not None and resolution['type'] == 'NO_ACQUISITION'
                        and not mixed_exception,
                    origin_placement=placement,
                    **evidence_fields(e, await annotations(db, engine), graph.origin_resolutions,
                                      foreign_anchors=foreign_decisions(graph)))

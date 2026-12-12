"""Local-operator, same-origin, non-echoing annotation API."""

import aiosqlite
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from typing import Literal

from backend import activity_log as activity
from backend import activity_watches as watches
from backend.api.http_common import ApiError, body, reply, same_origin_ok, unavailable
from backend.api.security_input import canonical_txid
from backend.persistence.database import Database
from backend.reporting import no_acquisition as model
from backend.reporting.read_data import ReadBudgetExceeded, revision
from backend.reporting.csv_exports import provenance_csv


class AnnotationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)
    source: StrictStr | None = Field(default=None, max_length=200)
    note: StrictStr | None = Field(default=None, max_length=4000)


class ResolutionPut(BaseModel):
    model_config = ConfigDict(extra='forbid')
    type: Literal['NO_ACQUISITION']
    comment: StrictStr | None = Field(default=None, max_length=4000)


class EntryResolutionPost(BaseModel):
    model_config = ConfigDict(extra='forbid')
    comment: StrictStr | None = Field(default=None, max_length=4000)
    source: StrictStr | None = Field(default=None, max_length=200)


def key_for(txid, vout):
    try:
        txid = canonical_txid(txid)
    except ValueError:
        raise HTTPException(400, "Invalid outpoint.") from None
    if vout < 0:
        raise HTTPException(400, "Invalid outpoint.")
    return txid, vout


def create_provenance_router(context, coverage_endpoint, check_sensitive):
    router = APIRouter(prefix="/api/provenance")

    @router.get('/origins/{txid}/{vout}')
    async def origin(txid: str, vout: int):
        try:
            return reply(await model.origin_detail(*context(), key_for(txid, vout)))
        except (ReadBudgetExceeded, TimeoutError) as exc:
            return unavailable('Origin evidence unavailable', exc)

    @router.put('/origins/{txid}/{vout}/resolution')
    @router.delete('/origins/{txid}/{vout}/resolution')
    async def resolution(txid: str, vout: int, request: Request):
        key = key_for(txid, vout)
        removing = request.method == 'DELETE'
        try:
            if removing:
                if not same_origin_ok(request):
                    raise ApiError('Use same-origin requests.', 400)
            else:
                payload = await body(request, ResolutionPut, max_bytes=65536)
                check_sensitive(payload.comment, 'comment')
        except ApiError:
            return reply({'detail': 'Invalid same-origin origin resolution request (comment ≤4000 characters).'}, 400)
        except HTTPException as exc:
            return reply({'detail': exc.detail}, exc.status_code)
        db, engine = context()
        isolated = Database(db.path)
        async with activity.tracked(db) as act, aiosqlite.connect(db.path) as conn:
            conn.row_factory = aiosqlite.Row
            isolated.db = conn
            await conn.execute('PRAGMA busy_timeout=5000')
            try:
                await conn.execute('BEGIN IMMEDIATE')
                await watches.origin_resolutions(
                    act, conn, {'deleted': 'ORIGIN_RESOLUTION_REMOVED'} if removing else
                    {'created': 'ORIGIN_RESOLUTION_SET', 'changed': 'ORIGIN_RESOLUTION_SET'}, [key])
                if removing:
                    # Removing review never removes Acquisition or annotation data,
                    # and remains possible even when lineage is unavailable.
                    await conn.execute('DELETE FROM provenance_origin_resolutions WHERE txid=? AND vout=?', key)
                else:
                    current = await model.origin_detail(isolated, engine, key)
                    if current['origin_resolution']['type'] == 'ACQUISITION':
                        return reply({'detail': 'This outpoint is already linked to Acquisition #' +
                                      str(current['origin_resolution']['acquisition_id']) + '.'}, 409)
                    if not current['can_resolve_no_acquisition']:
                        return reply({'detail': 'Review the individual lineage origins; this output is not a resolvable origin.'}, 409)
                    await conn.execute('''INSERT INTO provenance_origin_resolutions(txid,vout,resolution_type,comment)
                        VALUES(?,?,'NO_ACQUISITION',?) ON CONFLICT(txid,vout) DO UPDATE SET
                        comment=excluded.comment,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')''',
                        (*key, payload.comment))
                await activity.commit(conn)
            except aiosqlite.IntegrityError:
                return reply({'detail': 'Origin resolution conflicts with an Acquisition.'}, 409)
            except (ReadBudgetExceeded, TimeoutError, aiosqlite.OperationalError):
                return reply({'detail': 'Origin resolution unavailable; retry.'}, 503)
            finally:
                await conn.rollback()
        from backend.reporting.origin_resolution import OriginResolutions
        return reply((await OriginResolutions.load(db)).resolve(key))

    @router.get('/anchor-placement')
    async def anchor_placement():
        """FIX-ORIGIN-1: read-only list of No-Acquisition decisions on foreign outputs."""
        try:
            return reply(await model.anchor_placement_check(*context()))
        except (ReadBudgetExceeded, TimeoutError) as exc:
            return unavailable('Anchor placement check unavailable', exc)

    @router.post('/origins/{txid}/{vout}/entry-resolution')
    async def entry_resolution(txid: str, vout: int, request: Request):
        """FIX-ORIGIN-1: "Not mine → No acquisition at the receiving output", and
        "Move to entry output" for a decision already stored on the foreign output.

        One transaction: the foreign output and every further foreign input of the
        spending transaction (a batch payout) become EXTERNAL (USER, the existing
        manual classification) and the decision, with comment and source, lies on
        the unique own receiving output. Decisions already stored on those inputs
        move with it (oldest date, comments joined). Without a unique receiving output: 409,
        nothing written. A comment or source sent replaces the moved one.
        """
        key = key_for(txid, vout)
        try:
            payload = await body(request, EntryResolutionPost, max_bytes=65536)
            check_sensitive(payload.comment, 'comment')
            check_sensitive(payload.source, 'source')
        except ApiError:
            return reply({'detail': 'Invalid same-origin entry resolution request (comment ≤4000, source ≤200 characters).'}, 400)
        except HTTPException as exc:
            return reply({'detail': exc.detail}, exc.status_code)
        db, engine = context()
        network = model.network_scope(engine)
        isolated = Database(db.path)
        async with activity.tracked(db) as act, aiosqlite.connect(db.path) as conn:
            conn.row_factory = aiosqlite.Row
            isolated.db = conn
            await conn.execute('PRAGMA busy_timeout=5000')
            try:
                await conn.execute('BEGIN IMMEDIATE')
                placement = await model.entry_placement(isolated, engine, key)
                if placement['entry_outpoint'] is None:
                    return reply({'detail': placement['reason'] + ' Nothing was changed.', 'placement': placement}, 409)
                entry = (placement['entry_txid'], placement['entry_vout'])
                # Every foreign input of the spending transaction (a batch payout has several).
                foreign = [(f['txid'], f['vout']) for f in placement['foreign_inputs']]
                # FEAT-LOG-1: one summary plus the ownership and decision changes,
                # written in this transaction.
                await watches.ownership(act, conn, foreign)
                await watches.origin_resolutions(
                    act, conn, {'created': 'ORIGIN_RESOLUTION_SET', 'changed': 'ORIGIN_RESOLUTION_SET',
                                'deleted': 'ORIGIN_RESOLUTION_REMOVED'}, [key, *foreign, entry])
                act.stage(activity.Entry(
                    activity.USER, 'ORIGIN_ENTRY_RESOLVED',
                    f'Not mine: {model.outpoint(key)} → No Acquisition at the receiving output '
                    f'{model.outpoint(entry)} ({len(foreign)} foreign input(s) EXTERNAL)',
                    'OUTPOINT', model.outpoint(entry), {'origin': model.outpoint(key)},
                    {'entry': model.outpoint(entry), 'external': [model.outpoint(k) for k in foreign]}))
                old, old_note = [], []
                for k in [key] + [f for f in foreign if f != key]:
                    old += await model.rows(isolated, 'SELECT * FROM provenance_origin_resolutions '
                                            'WHERE txid=? AND vout=?', k)
                    old_note += await model.rows(isolated, 'SELECT * FROM no_acquisition_annotations '
                                                 'WHERE network=? AND txid=? AND vout=?', (network, *k))
                old.sort(key=lambda r: r['created_at'] or '')  # merged comments, oldest first
                given = payload.model_fields_set
                comments = list(dict.fromkeys(r['comment'].strip() for r in old if r['comment'] and r['comment'].strip()))
                comment = payload.comment if 'comment' in given else ('\n\n'.join(comments) or None)
                source = payload.source if 'source' in given else next(
                    (r['source'] for r in old_note if r['source']), None)
                notes = list(dict.fromkeys(r['note'].strip() for r in old_note if r['note'] and r['note'].strip()))
                note = '\n\n'.join(notes) or None
                source = source if source and source.strip() else None
                created = min((r['created_at'] for r in old if r['created_at']), default=None)
                for k in foreign:
                    await isolated.set_ownership(*k, 'EXTERNAL', 'USER', commit=False)
                    await conn.execute('DELETE FROM provenance_origin_resolutions WHERE txid=? AND vout=?', k)
                    await conn.execute('DELETE FROM no_acquisition_annotations WHERE network=? AND txid=? AND vout=?',
                                       (network, *k))
                await conn.execute('''INSERT INTO provenance_origin_resolutions(txid,vout,resolution_type,comment,created_at)
                    VALUES(?,?,'NO_ACQUISITION',?,COALESCE(?,strftime('%Y-%m-%dT%H:%M:%fZ','now')))''',
                    (*entry, comment, created))
                if source is not None or note is not None:
                    await conn.execute('''INSERT INTO no_acquisition_annotations(network,txid,vout,source,note)
                        VALUES(?,?,?,?,?)''', (network, *entry, source, note))
                # The address confirmation still outranks a manual EXTERNAL (FIX-OWN-1).
                facts = await model.ReadData.load(isolated, engine, {k[0] for k in foreign})
                kept = [k for k in foreign if getattr(facts.outputs.get(k), 'ownership_status', None) != 'EXTERNAL']
                if kept:
                    return reply({'detail': f'{model.outpoint(kept[0])} stays owned through an address confirmation. '
                                            'Nothing was changed.'}, 409)
                after = await model.origin_detail(isolated, engine, entry)
                if f'{entry[0]}:{entry[1]}' not in after['no_acquisition_anchor_outpoints']:
                    return reply({'detail': 'The receiving output is not a resolvable origin. Nothing was changed.'}, 409)
                await activity.commit(conn)
            except aiosqlite.IntegrityError:
                return reply({'detail': 'Origin resolution conflicts with an Acquisition. Nothing was changed.'}, 409)
            except (ReadBudgetExceeded, TimeoutError, aiosqlite.OperationalError):
                return reply({'detail': 'Origin resolution unavailable; retry.'}, 503)
            finally:
                await conn.rollback()
        from backend.reporting.origin_resolution import OriginResolutions
        return reply(dict(origin_outpoint=model.outpoint(key), entry_outpoint=model.outpoint(entry),
                          moved=bool(old), ownership_status='EXTERNAL',
                          external_outpoints=[model.outpoint(k) for k in foreign],
                          origin_resolution=(await OriginResolutions.load(db)).resolve(entry)))

    @router.get("")
    @router.get("/export.csv")
    async def listing(request: Request,
        provenance_class: Literal["ACQUISITION", "NO_ACQUISITION", "MIXED", "UNRESOLVED"] | None = None,
        position_state: Literal["CURRENT", "PARTIALLY_DISPOSED", "DISPOSED", "NEEDS_REVIEW", "TRACING"] | None = None,
        origin_type: Literal['ACQUISITION', 'NO_ACQUISITION', 'UNRESOLVED'] | None = None,
        coverage_status: Literal['COVERED', 'MIXED', 'UNCOVERED', 'UNRESOLVED'] | None = None,
        wallet: str | None = None, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000)):
        db, engine = context()
        before = await revision(db)
        coverage = await coverage_endpoint(request, Response(), None, None)
        if isinstance(coverage, Response):
            return coverage
        try:
            if await revision(db) != before:
                raise ReadBudgetExceeded("Evidence changed.")
            exporting = request.url.path.endswith("/export.csv")
            result = await model.positions(db, engine, coverage,
                provenance_class=provenance_class, position_state=position_state, wallet=wallet,
                origin_type=origin_type, coverage_status=coverage_status,
                offset=0 if exporting else offset, limit=coverage.utxo_count if exporting else limit)
            if exporting:
                return Response(provenance_csv(result), media_type="text/csv; charset=utf-8", headers={
                    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                    "Content-Disposition": 'attachment; filename="wams-provenance-v1.csv"'})
            return reply(result)
        except (ReadBudgetExceeded, TimeoutError) as exc:
            return unavailable("Provenance unavailable", exc)

    @router.get("/anchors/{txid}/{vout}")
    async def detail(txid: str, vout: int):
        key = key_for(txid, vout)
        try:
            result = await model.anchor_detail(*context(), key)
            return reply(result if result else {"detail": "Anchor not found in this scope."}, 200 if result else 404)
        except (ReadBudgetExceeded, TimeoutError) as exc:
            return unavailable("Anchor evidence unavailable", exc)

    @router.get("/anchors")
    async def history():
        db, engine = context()
        try:
            saved = await model.annotations(db, engine)
            return reply([model.anchor_record(key, saved) for key in sorted(saved)])
        except ReadBudgetExceeded as exc:
            return unavailable("Annotation history unavailable", exc)

    @router.get("/positions/{txid}/{vout}")
    async def position_detail(txid: str, vout: int, request: Request):
        key = key_for(txid, vout)
        db, engine = context()
        before = await revision(db)
        coverage = await coverage_endpoint(request, Response(), None, None)
        if isinstance(coverage, Response):
            return coverage
        try:
            if await revision(db) != before:
                raise ReadBudgetExceeded("Evidence changed.")
            result = await model.positions(db, engine, coverage, limit=coverage.utxo_count)
            item = next((r for r in result["positions"] if r["outpoint"] == model.outpoint(key)), None)
            return reply(item if item else {"detail": "Current wallet position not found."}, 200 if item else 404)
        except (ReadBudgetExceeded, TimeoutError) as exc:
            return unavailable("Provenance evidence unavailable", exc)

    @router.patch("/anchors/{txid}/{vout}")
    async def edit(txid: str, vout: int, request: Request):
        key = key_for(txid, vout)
        try:
            # 4200 Unicode characters can exceed the discovery body's 16 KiB
            # cap, especially when JSON uses surrogate-pair escapes.
            payload = await body(request, AnnotationPatch, max_bytes=65536)
            check_sensitive(payload.source, "source")
            check_sensitive(payload.note, "note")
        except ApiError:
            return reply({"detail": "Invalid same-origin JSON annotation request (source ≤200, note ≤4000 characters)."}, 400)
        except HTTPException as exc:
            return reply({"detail": exc.detail}, exc.status_code)
        db, engine = context()
        # Dedicated connection: authorization and revision check are protected
        # by the same SQLite write lock as the update, without intermediate commits.
        isolated = Database(db.path)
        async with activity.tracked(db) as act, aiosqlite.connect(db.path) as conn:
            conn.row_factory = aiosqlite.Row
            isolated.db = conn
            await conn.execute("PRAGMA busy_timeout=5000")
            try:
                await conn.execute("BEGIN IMMEDIATE")
                await watches.anchor_notes(act, conn, model.network_scope(engine), [key])
                current = await model.anchor_detail(isolated, engine, key)
                if current is None:
                    return reply({"detail": "Anchor not found in this scope."}, 404)
                if payload.revision != current["revision"]:
                    return reply({"detail": "Annotation changed; reload before saving."}, 409)
                changes = payload.model_dump(exclude_unset=True)
                source = changes.get("source", current["source"])
                note = changes.get("note", current["note"])
                source = None if source is None or not source.strip() else source
                note = None if note is None or not note.strip() else note
                await conn.execute("""INSERT INTO no_acquisition_annotations(network,txid,vout,source,note)
                    VALUES(?,?,?,?,?) ON CONFLICT(network,txid,vout) DO UPDATE SET
                    source=excluded.source,note=excluded.note,revision=revision+1,
                    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')""",
                    (model.network_scope(engine), *key, source, note))
                await activity.commit(conn)
            except (ReadBudgetExceeded, TimeoutError):
                return reply({"detail": "Anchor evidence unavailable; retry."}, 503)
            except aiosqlite.OperationalError as exc:
                # Same message as the global SQLite-busy handler (server.py).
                if "database is locked" in str(exc):
                    return reply({"detail": "Database busy, please retry."}, 503)
                return reply({"detail": "Annotation storage is temporarily unavailable; retry."}, 503)
            finally:
                await conn.rollback()
        return await detail(*key)

    return router

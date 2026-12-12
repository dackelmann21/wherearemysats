"""No-store, bounded input API. Validation errors never echo watch material."""

from fastapi import APIRouter, Request

from backend import activity_watches as watches
from backend.activity_log import bulk_summary, detail_note as activity_detail, tracked
from backend.api.http_common import ApiError, body, reply, same_origin_ok
from backend.discovery.service import DiscoveryConfig
from backend.discovery.wallet_scan import SessionError
from backend.models.schemas import WalletScanRequest, WalletScanConfirmation


def _import_summary(added):
    """One DISCOVERY_IMPORTED entry with the wallet name and counts (no key)."""
    wallets = sorted({fields.get("wallet_name") or "" for _ref, fields in added.before.values()})
    name = ", ".join(w for w in wallets if w) or "wallet"
    return bulk_summary(
        "DISCOVERY_IMPORTED", "WALLET",
        f"Wallet discovery imported into {name}: "
        + watches.count_text(added.total, "new address", "new addresses") + activity_detail(added),
        {"new_addresses": added.total}, name)


def create_wallet_discovery_router(manager):
    router = APIRouter(prefix="/api/discovery/sessions")

    @router.post("")
    async def start(request: Request):
        payload = None
        try:
            payload = await body(request, WalletScanRequest)
            return reply(await manager().start(DiscoveryConfig(**payload.model_dump())), 202)
        except (ApiError, SessionError) as exc:
            return reply({"detail": str(exc)}, exc.status)
        finally:
            if payload:
                payload.key = ""

    @router.get("/{handle}")
    async def status(handle: str):
        try:
            return reply(await manager().status(handle))
        except SessionError as exc:
            return reply({"detail": str(exc)}, exc.status)

    @router.post("/{handle}/commit")
    async def commit(handle: str, request: Request):
        try:
            payload = await body(request, WalletScanConfirmation)
            db = manager().db
            async with tracked(db) as act:
                since = await watches.max_id(db, "known_addresses")
                added = await watches.known_addresses(act, db, {"created": "ADDRESS_ADDED"}, "id > ?", (since,))
                # A repeated confirmation of a committed session changes nothing.
                repeated = getattr(manager().sessions.get(handle), "state", None) == "COMMITTED"
                view = await manager().commit(handle, payload.revision)
                if not repeated:
                    act.summary(lambda scope: _import_summary(added))
            return reply(view)
        except (ApiError, SessionError) as exc:
            return reply({"detail": str(exc)}, exc.status)

    @router.delete("/{handle}")
    async def discard(handle: str, request: Request):
        if not same_origin_ok(request):
            return reply({"detail": "Use same-origin requests."}, 400)
        await manager().discard(handle)
        return reply({"discarded": True,
                      "message": "Pending result discarded. Bitcoin Core may still be finishing its scan."})

    return router

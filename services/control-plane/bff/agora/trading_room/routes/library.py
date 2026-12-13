"""Agora Library routes (SD_FREEZE_LIBRARY_PERSISTENCE §3.1).

Thin HTTP adapters over :class:`LibraryService`; every mutating route requires
an ``Idempotency-Key`` and returns ``Idempotency-Replayed: true`` on replay.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Cookie, Header, Query, Response

from ..library_models import AtomicCommitResult, LibraryError
from .common import TradingRoomRouteContext, _workspace_etag


def build_library_router(ctx: TradingRoomRouteContext) -> APIRouter:
    from ..library_service import LibraryService  # lazy: library_service imports routes.common

    router = APIRouter()
    library = LibraryService(
        repository=ctx.library_repository,
        workspace_port=ctx.workspace_revision_port,
        uow_factory=ctx.uow_factory,
        preview_port=ctx.workspace_preview_port,
        utc_now=ctx.utc_now,
        bff_error=ctx.bff_error,
        error_code_enum=ctx._error_code_enum,
        identity_roles=ctx.service._identity_roles,
        entitlement_fn=getattr(ctx, "library_entitlement_fn", None),
    )
    ctx.library = library  # type: ignore[attr-defined]

    def guard(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except LibraryError as exc:
            raise library.to_bff_error(exc)

    def read_ident(authorization: Optional[str], session: Optional[str]) -> Any:
        identity = ctx.extract_identity(authorization, session_cookie=session)
        ctx.require_read_role(identity)
        return identity

    def write_ident(authorization: Optional[str], session: Optional[str]) -> Any:
        identity = read_ident(authorization, session)
        ctx._check_write_auth(identity)
        return identity

    def key_of(value: Optional[str]) -> str:
        return ctx._require_idempotency_key(value)

    def finish(result: AtomicCommitResult, response: Response, identity: Any, *, status: Optional[int] = None,
               meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if result.replayed:
            response.headers["Idempotency-Replayed"] = "true"
        if result.etag:
            response.headers["ETag"] = result.etag
        response.status_code = result.status_code if status is None else status
        data = guard(lambda: library.render_result(result, identity))
        return {
            "data": data,
            "meta": ctx._meta(
                capability="agora.library.v1",
                snapshot_at=result.created_at,
                etag=result.etag,
                **(meta or {}),
            ),
        }

    def finish_workspace(result: AtomicCommitResult, response: Response, identity: Any) -> Dict[str, Any]:
        if result.replayed:
            response.headers["Idempotency-Replayed"] = "true"
        body = result.response_body
        workspace, version = result.workspace, result.version
        if workspace is None:  # idempotent replay: rebuild from the committed receipt
            workspace, version = guard(lambda: library.workspace_for_receipt(body, identity))
        installation = result.installation if result.installation is not None else body.get("installation")
        extra = {k: body[k] for k in ("mode", "draftAssetId") if body.get(k)}
        etag = result.etag or _workspace_etag(workspace)
        response.headers["ETag"] = etag
        response.status_code = result.status_code
        return {"data": {"installation": installation, "installationId": body.get("installationId"), "workspace": workspace,
                         "version": version, **extra},
                "meta": ctx._meta(
                    capability="agora.library.v1",
                    snapshot_at=result.created_at,
                    etag=etag,
                    workspace_id=workspace["id"],
                )}

    # ---- search / assets -------------------------------------------------

    @router.get("/bff/agora/library/search")
    def library_search(
        q: Optional[str] = None, kind: Optional[str] = None, scope: str = "all", renderer: Optional[str] = None,
        data_source: Optional[str] = None, compatibility: Optional[str] = None, publisher: Optional[str] = None,
        category: Optional[str] = None, tag: Optional[str] = None, page_size: int = Query(default=20, ge=1, le=50),
        cursor: Optional[str] = None, authorization: Optional[str] = Header(default=None),
        pantheon_session: Optional[str] = Cookie(default=None),
    ) -> Dict[str, Any]:
        identity = read_ident(authorization, pantheon_session)
        params = {"q": q, "kind": kind, "scope": scope, "renderer": renderer, "data_source": data_source,
                  "compatibility": compatibility, "publisher": publisher, "category": category, "tag": tag,
                  "page_size": page_size, "cursor": cursor}
        data = guard(lambda: library.search_library(identity, params))
        return {"data": data, "meta": ctx._meta(capability="agora.library.v1")}

    @router.post("/bff/agora/library/assets", status_code=201)
    def create_asset(body: Dict[str, Any], response: Response, authorization: Optional[str] = Header(default=None),
                     pantheon_session: Optional[str] = Cookie(default=None),
                     idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.create_asset(body, identity, key)), response, identity)

    @router.get("/bff/agora/library/assets/{asset_id}")
    def get_asset(asset_id: str, response: Response, authorization: Optional[str] = Header(default=None),
                  pantheon_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
        identity = read_ident(authorization, pantheon_session)
        view, etag = guard(lambda: library.get_asset(asset_id, identity))
        response.headers["ETag"] = etag
        return {"data": {"asset": view}, "meta": ctx._meta(capability="agora.library.v1", etag=etag)}

    @router.patch("/bff/agora/library/assets/{asset_id}")
    def update_asset(asset_id: str, body: Dict[str, Any], response: Response,
                     authorization: Optional[str] = Header(default=None), pantheon_session: Optional[str] = Cookie(default=None),
                     if_match: Optional[str] = Header(default=None, alias="If-Match"),
                     idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.update_asset(asset_id, body, identity, if_match, key)), response, identity)

    @router.delete("/bff/agora/library/assets/{asset_id}")
    def delete_asset(asset_id: str, response: Response, authorization: Optional[str] = Header(default=None),
                     pantheon_session: Optional[str] = Cookie(default=None),
                     if_match: Optional[str] = Header(default=None, alias="If-Match"),
                     idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.delete_asset(asset_id, identity, if_match, key)), response, identity)

    @router.post("/bff/agora/library/assets/{asset_id}/publish-preview")
    def publish_preview(asset_id: str, body: Dict[str, Any], authorization: Optional[str] = Header(default=None),
                        pantheon_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        return {"data": guard(lambda: library.preview_publish(asset_id, body, identity)),
                "meta": ctx._meta(capability="agora.library.v1")}

    @router.post("/bff/agora/library/assets/{asset_id}/releases", status_code=201)
    def publish_release(asset_id: str, body: Dict[str, Any], response: Response,
                        authorization: Optional[str] = Header(default=None), pantheon_session: Optional[str] = Cookie(default=None),
                        if_match: Optional[str] = Header(default=None, alias="If-Match"),
                        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.publish_release(asset_id, body, identity, if_match, key)), response, identity)

    # ---- releases ----------------------------------------------------------

    @router.get("/bff/agora/library/releases/{release_id}")
    def get_release(release_id: str, authorization: Optional[str] = Header(default=None),
                    pantheon_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
        identity = read_ident(authorization, pantheon_session)
        return {"data": {"release": guard(lambda: library.get_release(release_id, identity))},
                "meta": ctx._meta(capability="agora.library.v1")}

    def lifecycle(action: str) -> None:
        @router.post(f"/bff/agora/library/releases/{{release_id}}/{action}", name=f"library_release_{action}")
        def handler(release_id: str, response: Response, body: Optional[Dict[str, Any]] = None,
                    authorization: Optional[str] = Header(default=None), pantheon_session: Optional[str] = Cookie(default=None),
                    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
            identity = write_ident(authorization, pantheon_session)
            key = key_of(idempotency_key)
            if action == "unlist":
                result = guard(lambda: library.unlist_release(release_id, identity, key))
            elif action == "deprecate":
                result = guard(lambda: library.deprecate_release(release_id, body, identity, key))
            else:
                result = guard(lambda: library.revoke_release(release_id, body, identity, key))
            return finish(result, response, identity)

    for _action in ("deprecate", "unlist", "revoke"):
        lifecycle(_action)

    # ---- grants -------------------------------------------------------------

    @router.put("/bff/agora/library/assets/{asset_id}/grants")
    def put_grant(asset_id: str, body: Dict[str, Any], response: Response, authorization: Optional[str] = Header(default=None),
                  pantheon_session: Optional[str] = Cookie(default=None),
                  if_match: Optional[str] = Header(default=None, alias="If-Match"),
                  idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.put_grant(asset_id, body, identity, if_match, key)), response, identity)

    @router.delete("/bff/agora/library/assets/{asset_id}/grants/{grant_id}")
    def delete_grant(asset_id: str, grant_id: str, response: Response, authorization: Optional[str] = Header(default=None),
                     pantheon_session: Optional[str] = Cookie(default=None),
                     idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.revoke_grant(asset_id, grant_id, identity, key)), response, identity)

    # ---- collections ------------------------------------------------------------

    @router.get("/bff/agora/library/collections")
    def list_collections(authorization: Optional[str] = Header(default=None),
                         pantheon_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
        identity = read_ident(authorization, pantheon_session)
        return {"data": {"entries": guard(lambda: library.list_collections(identity))},
                "meta": ctx._meta(capability="agora.library.v1")}

    @router.post("/bff/agora/library/collections", status_code=201)
    def add_collection(body: Dict[str, Any], response: Response, authorization: Optional[str] = Header(default=None),
                       pantheon_session: Optional[str] = Cookie(default=None),
                       idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.add_collection_entry(body, identity, key)), response, identity)

    @router.patch("/bff/agora/library/collections/{entry_id}")
    def update_collection(entry_id: str, body: Dict[str, Any], response: Response,
                          authorization: Optional[str] = Header(default=None), pantheon_session: Optional[str] = Cookie(default=None),
                          idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.update_collection_entry(entry_id, body, identity, key)), response, identity)

    @router.delete("/bff/agora/library/collections/{entry_id}")
    def delete_collection(entry_id: str, response: Response, authorization: Optional[str] = Header(default=None),
                          pantheon_session: Optional[str] = Cookie(default=None),
                          idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.remove_collection_entry(entry_id, identity, key)), response, identity)

    # ---- export / import -------------------------------------------------------------

    @router.post("/bff/agora/library/assets/{asset_id}/export")
    def export_asset(asset_id: str, response: Response, authorization: Optional[str] = Header(default=None),
                     pantheon_session: Optional[str] = Cookie(default=None),
                     idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.export_package(identity, asset_id=asset_id, idempotency_key=key)), response, identity)

    @router.post("/bff/agora/library/releases/{release_id}/export")
    def export_release(release_id: str, response: Response, authorization: Optional[str] = Header(default=None),
                       pantheon_session: Optional[str] = Cookie(default=None),
                       idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.export_package(identity, release_id=release_id, idempotency_key=key)), response, identity)

    @router.post("/bff/agora/library/import", status_code=201)
    def import_package(body: Dict[str, Any], response: Response, authorization: Optional[str] = Header(default=None),
                       pantheon_session: Optional[str] = Cookie(default=None),
                       idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.import_package(body, identity, key)), response, identity)

    # ---- installations ------------------------------------------------------------------

    @router.post("/bff/agora/library/installations/preview", status_code=201)
    def install_preview(body: Dict[str, Any], response: Response, authorization: Optional[str] = Header(default=None),
                        pantheon_session: Optional[str] = Cookie(default=None),
                        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        return finish(guard(lambda: library.preview_installation(body, identity, key)), response, identity)

    @router.post("/bff/agora/library/installations/apply")
    def install_apply(body: Dict[str, Any], response: Response, authorization: Optional[str] = Header(default=None),
                      pantheon_session: Optional[str] = Cookie(default=None),
                      if_match: Optional[str] = Header(default=None, alias="If-Match"),
                      idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
        identity = write_ident(authorization, pantheon_session)
        key = key_of(idempotency_key)
        result = guard(lambda: library.apply_installation(body, identity, if_match, key))
        return finish_workspace(result, response, identity)

    @router.get("/bff/agora/library/installations")
    def list_installations(authorization: Optional[str] = Header(default=None),
                           pantheon_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
        identity = read_ident(authorization, pantheon_session)
        return {"data": {"installations": guard(lambda: library.list_installations(identity))},
                "meta": ctx._meta(capability="agora.library.v1")}

    @router.get("/bff/agora/library/installations/{installation_id}")
    def get_installation(installation_id: str, authorization: Optional[str] = Header(default=None),
                         pantheon_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
        identity = read_ident(authorization, pantheon_session)
        return {"data": {"installation": guard(lambda: library.get_installation(installation_id, identity))},
                "meta": ctx._meta(capability="agora.library.v1")}

    def lifecycle_pair(kind: str) -> None:
        @router.post(f"/bff/agora/library/installations/{{installation_id}}/{kind}-preview", status_code=201,
                     name=f"library_install_{kind}_preview")
        def preview(installation_id: str, response: Response, body: Optional[Dict[str, Any]] = None,
                    authorization: Optional[str] = Header(default=None), pantheon_session: Optional[str] = Cookie(default=None),
                    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
            identity = write_ident(authorization, pantheon_session)
            key = key_of(idempotency_key)
            fn = {"upgrade": library.preview_upgrade, "rollback": library.preview_rollback,
                  "uninstall": library.preview_uninstall}[kind]
            return finish(guard(lambda: fn(installation_id, body, identity, key)), response, identity)

        @router.post(f"/bff/agora/library/installations/{{installation_id}}/{kind}-apply", name=f"library_install_{kind}_apply")
        def apply(installation_id: str, response: Response, body: Optional[Dict[str, Any]] = None,
                  authorization: Optional[str] = Header(default=None), pantheon_session: Optional[str] = Cookie(default=None),
                  if_match: Optional[str] = Header(default=None, alias="If-Match"),
                  idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> Dict[str, Any]:
            identity = write_ident(authorization, pantheon_session)
            key = key_of(idempotency_key)
            fn = {"upgrade": library.apply_upgrade, "rollback": library.apply_rollback,
                  "uninstall": library.apply_uninstall}[kind]
            result = guard(lambda: fn(installation_id, body, identity, if_match, key))
            return finish_workspace(result, response, identity)

    for _kind in ("upgrade", "rollback", "uninstall"):
        lifecycle_pair(_kind)

    return router

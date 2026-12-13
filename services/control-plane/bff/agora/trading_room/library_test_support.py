"""Shared fixtures for Library / atomic-CAS tests (not imported by production code)."""
from __future__ import annotations

import copy
import uuid
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from .router import create_trading_room_router
from .store import TradingRoomStore

NONE_ETAG = '"tr-workspace:none"'


class Clock:
    def __init__(self, iso: str = "2026-06-22T10:00:00Z") -> None:
        self.iso = iso

    def __call__(self) -> str:
        return self.iso


class TickingClock:
    """Clock that advances by ``step_seconds`` on every read (catches intra-request timestamp drift)."""

    def __init__(self, iso: str = "2026-06-22T10:00:00Z", *, step_seconds: int = 1) -> None:
        from datetime import datetime, timedelta, timezone

        self._dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
        self._step = timedelta(seconds=step_seconds)

    def __call__(self) -> str:
        out = self._dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._dt += self._step
        return out


class _AllowAllSources(set):
    """TEST-ONLY allowlist that contains every source (production service is fail-closed)."""

    def __contains__(self, item: object) -> bool:
        return True


def _test_entitlement(fn: Any) -> Any:
    def wrapped(tenant_id: str, user_id: str, **_kw: Any) -> Any:
        allowed = fn(tenant_id, user_id) if fn is not None else None
        return _AllowAllSources() if allowed is None else allowed
    return wrapped


def make_app(
    store: TradingRoomStore,
    clock: Optional[Clock] = None,
    *,
    entitlement_fn: Any = None,
    require_write_role: Any = None,
) -> TestClient:
    clock = clock or Clock()

    def _bff_error(status_code: int, code: object, message: str, reason: str, **kw: Any) -> HTTPException:
        return HTTPException(
            status_code=status_code,
            detail={"code": getattr(code, "value", code), "message": message, "reason": reason, **kw},
        )

    def _extract(auth: Optional[str], session_cookie: Optional[str] = None) -> Dict[str, Any]:
        if not auth:
            raise _bff_error(401, "AUTH_REQUIRED", "Missing credentials", "no_credentials")
        user, tenant, roles = (auth.replace("Bearer ", "").split("|") + ["", ""])[:3]
        return {"user_id": user, "tenant_id": tenant, "session_id": f"s-{user}",
                "roles": [r for r in roles.split(",") if r]}

    app = FastAPI()
    app.include_router(create_trading_room_router(
        extract_identity=_extract, require_read_role=lambda _i: None,
        require_write_role=require_write_role or (lambda _i: None),
        bff_error=_bff_error, utc_now=clock, trading_room_store=store, library_entitlement_fn=_test_entitlement(entitlement_fn),
    ))
    client = TestClient(app)
    client.clock = clock  # type: ignore[attr-defined]
    return client


def h(user: str = "u1", tenant: str = "t1", roles: str = "", **extra: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user}|{tenant}|{roles}", **extra}


def idem() -> str:
    return f"k-{uuid.uuid4().hex}"


def make_workspace(client: TestClient, user: str = "u1", tenant: str = "t1", strategy: str = "strat-wb") -> Dict[str, Any]:
    created = client.post(
        f"/bff/agora/strategies/{strategy}/trading-room/proposals",
        headers=h(user, tenant, **{"Idempotency-Key": idem()}), json={"strategyVersion": "V4"})
    assert created.status_code == 201, created.text
    pid = created.json()["data"]["proposalId"]
    accepted = client.post(
        f"/bff/agora/strategies/{strategy}/trading-room/proposals/{pid}/accept",
        headers=h(user, tenant, **{"Idempotency-Key": idem(), "If-Match": NONE_ETAG}), json={"expectedStatus": "preview"})
    assert accepted.status_code == 200, accepted.text
    return {"workspace": accepted.json()["data"]["workspace"], "etag": accepted.headers["etag"]}


def sample_widget(ws: Dict[str, Any], index: int = 0) -> Dict[str, Any]:
    widgets = [w for v in ws["views"] for w in v["widgets"] if w["sensitivity"] in ("user_private", "public_market")]
    return copy.deepcopy(widgets[index])


def sample_view(ws: Dict[str, Any], index: int = 0) -> Dict[str, Any]:
    view = copy.deepcopy(ws["views"][index])
    view["widgets"] = [w for w in view["widgets"] if w["sensitivity"] in ("user_private", "public_market")]
    view["widgetCount"] = len(view["widgets"])
    return view

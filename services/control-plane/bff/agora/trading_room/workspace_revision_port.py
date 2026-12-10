"""Narrow Workspace mutation/revision port (SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §1.5).

Library orchestration and the Workspace service reach the one canonical Workspace writer only through this port,
never through the whole store object.  The adapter runs inside the caller's unit of work: it opens no connection
of its own and never commits (the store joins the ambient transaction).
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Protocol

from .library_models import AtomicCommitResult, IdempotencyContext


class WorkspaceRevisionPort(Protocol):
    def commit_workspace_mutation(self, **request: Any) -> AtomicCommitResult: ...

    def commit_library_workspace_operation(self, **request: Any) -> AtomicCommitResult: ...

    def get_workspace_version(
        self, workspace_id: str, version_id: str, *, tenant_id: str, user_id: str
    ) -> Optional[Dict[str, Any]]: ...


class StoreWorkspaceRevisionPort:
    """Adapter over the existing atomic store operations (legacy ``trading-room-v1`` row stays an adapter detail)."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def commit_workspace_mutation(self, **request: Any) -> AtomicCommitResult:
        return self._store.commit_workspace_mutation(**request)

    def commit_library_workspace_operation(self, **request: Any) -> AtomicCommitResult:
        return self._store.commit_library_workspace_operation(**request)

    def get_workspace_version(
        self, workspace_id: str, version_id: str, *, tenant_id: str, user_id: str
    ) -> Optional[Dict[str, Any]]:
        return self._store.get_workspace_version_record(
            workspace_id, version_id, tenant_id=tenant_id, user_id=user_id)

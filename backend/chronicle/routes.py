from __future__ import annotations

from fastapi import APIRouter, Header

from backend.chronicle import service as chronicle_svc
from backend.identity.routes import _require_session

router = APIRouter(prefix="/chronicle", tags=["chronicle"])


@router.get("/entries")
def entries(
    sample_tube_no: str | None = None,
    entry_type: str | None = None,
    authorization: str | None = Header(default=None),
) -> dict:
    _require_session(authorization)
    return {"items": chronicle_svc.list_entries(sample_tube_no, entry_type)}

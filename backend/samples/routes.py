from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from backend.identity.routes import _require_session
from backend.samples import service as samples_svc

router = APIRouter(prefix="/samples", tags=["samples"])


class RemediateBody(BaseModel):
    actor: str = Field(default="qc02", max_length=32)
    correct_mm: float | None = None


@router.get("")
def list_samples(authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return {"items": samples_svc.list_samples()}


@router.get("/consistency")
def consistency(authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return samples_svc.consistency_report()


@router.get("/{sample_tube_no}")
def sample_detail(sample_tube_no: str, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    detail = samples_svc.get_sample_detail(sample_tube_no)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"样管主档不存在：{sample_tube_no}")
    return detail


@router.post("/{sample_tube_no}/remediate")
def remediate(
    sample_tube_no: str,
    body: RemediateBody,
    authorization: str | None = Header(default=None),
) -> dict:
    session = _require_session(authorization)
    result = samples_svc.remediate_mis_hang(
        sample_tube_no,
        actor=body.actor or session.get("username", "qc02"),
        issued_by=session.get("user_id"),
        correct_mm=body.correct_mm,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason", "修复失败"))
    return result

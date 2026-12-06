from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from backend.gauges import service as gauge_svc
from backend.identity.routes import _require_session

router = APIRouter(prefix="/gauges", tags=["gauges"])


class GaugeBody(BaseModel):
    sample_tube_no: str
    kiln_slot_code: str
    measured_mm: float | None = None
    gauge_reading_ok: bool = True


class HangBody(BaseModel):
    sample_tube_no: str = Field(min_length=1, max_length=64)
    kiln_slot_code: str = Field(min_length=1, max_length=32)
    measured_mm: float | None = None
    gauge_reading_ok: bool = True


@router.get("/wall")
def wall_gauges(kiln_slot: str | None = None, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return {"items": gauge_svc.gauge_table_enriched(kiln_slot)}


@router.post("/wall")
def post_gauge(body: GaugeBody, authorization: str | None = Header(default=None)) -> dict:
    session = _require_session(authorization)
    result = gauge_svc.record_gauge_reading(
        body.sample_tube_no,
        body.kiln_slot_code,
        body.measured_mm,
        body.gauge_reading_ok,
        session["user_id"],
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason") or result.get("cuts"))
    return result


@router.post("/hang")
def hang_sample(body: HangBody, authorization: str | None = Header(default=None)) -> dict:
    """测厚联检页的样管窑位保存：与 /wall 共用唯一绑定写路径，跨窑错挂 400 回滚。"""
    session = _require_session(authorization)
    result = gauge_svc.hang_sample(
        body.sample_tube_no,
        body.kiln_slot_code,
        measured_mm=body.measured_mm,
        gauge_reading_ok=body.gauge_reading_ok,
        inspector_id=session["user_id"],
        actor=session.get("username", "operator"),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result)
    return result


@router.post("/wall/{gauge_id}/return")
def sample_return(gauge_id: int, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return gauge_svc.mark_sample_returned(gauge_id)


@router.get("/summary")
def summary(authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return gauge_svc.joint_inspection_summary()

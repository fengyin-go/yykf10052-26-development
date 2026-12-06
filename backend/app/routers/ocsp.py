"""在线验证补核专用接口：恢复一次有效核验、原轮重试、回执、旧轮回包与链确认详情。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import service_for

router = APIRouter(prefix="/api/ocsp", tags=["在线验证补核"])


class RecheckPayload(BaseModel):
    specified_chain: str = Field(default="", description="值班员指定采用的链编号，留空按已取证链优先")
    simulate_interrupt: bool = Field(default=False, description="模拟补核回包中断，供原轮重试演练")


class LatePacketPayload(BaseModel):
    round_no: int = Field(ge=1, description="回包实际发起的旧轮轮次")
    is_valid: bool = False
    note: str = ""


def _ocsp():
    service = service_for("ocsp")
    if service is None:  # pragma: no cover - 注册表里固定存在
        raise RuntimeError("在线验证模块未注册")
    return service


def _result(outcome: tuple[dict[str, Any] | None, str]) -> ActionResult:
    entry, message = outcome
    return ActionResult(ok=entry is not None, message=message, entry=entry)


@router.post("/{entry_id}/recheck", response_model=ActionResult)
def submit_recheck(entry_id: int, payload: RecheckPayload) -> ActionResult:
    """从原待补单接收补链依据，恢复一次有效核验。"""
    return _result(_ocsp().submit_recheck(
        entry_id,
        specified_chain=payload.specified_chain,
        simulate_interrupt=payload.simulate_interrupt,
    ))


@router.post("/{entry_id}/retry", response_model=ActionResult)
def retry_recheck(entry_id: int) -> ActionResult:
    """补核回包中断后在原轮重试，轮次保持不变。"""
    return _result(_ocsp().retry_recheck(entry_id))


@router.post("/{entry_id}/receipt", response_model=ActionResult)
def confirm_receipt(entry_id: int) -> ActionResult:
    """送达待补链复核回执，确认 L 实际采用的完整依据并同步验证待办。"""
    return _result(_ocsp().confirm_receipt(entry_id))


@router.post("/{entry_id}/late-packet", response_model=ActionResult)
def register_late_packet(entry_id: int, payload: LatePacketPayload) -> ActionResult:
    """迟到的旧轮验证只能登记到实际发起的旧轮，可查但不生效为新轮结论。"""
    return _result(_ocsp().register_late_packet(
        entry_id, payload.round_no, payload.is_valid, payload.note,
    ))


@router.get("/{entry_id}/chain-review")
def chain_review(entry_id: int) -> dict[str, Any]:
    """证书链确认详情：旧轮回包、实际领用链与本轮唯一结论逐项对照。"""
    detail, message = _ocsp().review_detail(entry_id)
    if detail is None:
        return {"ok": False, "message": message}
    detail["ok"] = True
    detail["message"] = message
    return detail

"""HTTP entry points for submitting questions, supplementing docks, and reading back."""

from fastapi import APIRouter, Depends, Query

from core.access import allow
from core.db import transaction
from domain.inquiries import (
    create,
    inquiry_detail,
    list_inquiries,
    queue_summary,
    resolve,
)
from domain.travel_contracts import DockChoice, InquiryState, TripQuestion

router = APIRouter(prefix="/inquiries", tags=["Travel inquiries"])


@router.get("")
def list_questions(
    state: InquiryState | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _user=Depends(allow()),
):
    with transaction() as conn:
        rows, total = list_inquiries(conn, state, limit, offset)
    return {"inquiries": rows, "total": total, "limit": limit, "offset": offset}


@router.get("/queue-summary")
def inquiry_queue_summary(_user=Depends(allow())):
    """队列计数：补完码头的原问句立即离开 clarify 待澄清队列。"""
    with transaction() as conn:
        return queue_summary(conn)


@router.get("/{inquiry_id}")
def read_inquiry(inquiry_id: int, _user=Depends(allow())):
    with transaction() as conn:
        return inquiry_detail(conn, inquiry_id)


@router.post("", status_code=202)
def submit_question(data: TripQuestion, user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return create(
            conn, utterance=data.utterance, service_day=data.service_day,
            context_scope=data.context_scope, actor=user["id"],
        )


@router.post("/{inquiry_id}/resolve", status_code=202)
def select_dock(inquiry_id: int, data: DockChoice, user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return resolve(conn, inquiry_id, data.departure, data.arrival, user["id"])

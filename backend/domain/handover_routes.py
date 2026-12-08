"""交班回读入口：300 条原问句的现行码头、状态与补问经过。

- ``GET /handover/inquiries``        分页列出每条原始问句的一条现行结果
- ``GET /handover/inquiries/{id}``   逐条回读（id 可为链根或任意补问节点）
- ``GET /handover/summary``          交班汇总计数与重复话术口径
- ``GET /handover/report``          完整交班报告负载（与 scripts.handover_pipeline 同构）
"""

from fastapi import APIRouter, Depends, Query

from core.access import allow
from core.db import transaction
from domain.handover import build_handover_item, build_handover_report
from domain.travel_contracts import InquiryState

router = APIRouter(prefix="/handover", tags=["Handover"])


@router.get("/summary")
def handover_summary(_user=Depends(allow())):
    with transaction() as conn:
        report = build_handover_report(conn)
    return {
        "report_id": report["report_id"],
        "generated_at": report["generated_at"],
        "query_elapsed_ms": report["query_elapsed_ms"],
        "performance_limit_ms": report["performance_limit_ms"],
        "summary": report["summary"],
    }


@router.get("/inquiries")
def list_handover(
    state: InquiryState | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    _user=Depends(allow()),
):
    with transaction() as conn:
        report = build_handover_report(conn)
    items = report["items"]
    if state is not None:
        wanted = state.value
        items = [item for item in items if item["status"] == wanted]
    total = len(items)
    page = items[offset:offset + limit]
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "report_id": report["report_id"],
        "query_elapsed_ms": report["query_elapsed_ms"],
        "items": page,
    }


@router.get("/inquiries/{root_id}")
def read_handover_item(root_id: int, _user=Depends(allow())):
    with transaction() as conn:
        return build_handover_item(conn, root_id)


@router.get("/report")
def handover_report(_user=Depends(allow())):
    with transaction() as conn:
        return build_handover_report(conn)

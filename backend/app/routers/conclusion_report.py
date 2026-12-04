"""实验结论版本报表契约路由：新版报表、核对回执、回滚开关与补证清单回写。

路由在 ``app.routers.__init__`` 中先于通用资源路由注册，因此
``/api/conclusion/report`` 这类两段路径不会被 ``/{module}/{entry_id}`` 吞掉。

设计要点：
- 旧契约 ``GET /api/conclusion/export`` 仍由 ``resource.py`` 原实现提供，列名/次序/转义不变；
- 新版所有报表都是同一套 ``V2_COLUMNS`` 列，签发即固化一张可签名恢复的回执；
- 回滚到旧入口后，新签发被拒绝（409），但已签回执的恢复、下载与核对回写始终可用。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse, Response

from app.report_contract import CONTRACT_ID, CONTRACT_VERSION
from app.services.conclusion_report import (
    ContractRolledBack,
    ReceiptNotFound,
    ReportContractError,
    SupplementNotFound,
    conclusion_report_service as report_service,
)

router = APIRouter(prefix="/api", tags=["结论版本报表"])


def error_response(exc: ReportContractError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "error": exc.code, "message": str(exc)},
    )


def receipt_csv_response(receipt: dict[str, Any]) -> Response:
    receipt_id = receipt["receipt_id"]
    return Response(
        content=receipt["csv_text"],
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="conclusion-report-{receipt_id}.csv"',
            "X-Receipt-Id": receipt_id,
            "X-Receipt-No": receipt_id,
            "X-Receipt-Signature": receipt.get("signature", ""),
            "X-Contract-Id": CONTRACT_ID,
            "X-Contract-Version": CONTRACT_VERSION,
            "X-Report-Relation": receipt.get("relation_filter", "all"),
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------- 契约开关
@router.get("/report-contract")
def get_report_contract() -> dict[str, Any]:
    return report_service.contract_state()


@router.post("/report-contract")
def set_report_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return report_service.set_state(body)


@router.post("/report-contract/rollback")
def rollback_report_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return report_service.rollback(body)


@router.post("/report-contract/activate")
def activate_report_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return report_service.activate(body)


@router.get("/conclusion/report-contract")
def get_conclusion_report_contract() -> dict[str, Any]:
    return report_service.contract_state()


@router.post("/conclusion/report-contract")
def set_conclusion_report_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return report_service.set_state(body)


@router.post("/conclusion/report-contract/rollback")
def rollback_conclusion_report_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return report_service.rollback(body)


@router.post("/conclusion/report-contract/activate")
def activate_conclusion_report_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return report_service.activate(body)


@router.get("/admin/report-contract")
def admin_get_report_contract() -> dict[str, Any]:
    return report_service.contract_state()


@router.post("/admin/report-contract/rollback")
def admin_rollback_report_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return report_service.rollback(body)


@router.post("/admin/report-contract/activate")
def admin_activate_report_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return report_service.activate(body)


# ------------------------------------------------- 新版报表下载（签发回执）
@router.get("/conclusion/report")
@router.get("/conclusion/report/csv")
def download_versioned_report(request: Request) -> Response:
    """按与旧下载相同的筛选生成新版 CSV，同时签发一张核对回执。

    回执在响应开始前已持久化并签名；即使客户端随后断开回包，
    也可用响应头 ``X-Receipt-Id`` 或签发记录凭回执恢复原报表。
    """
    try:
        receipt = report_service.issue(query=dict(request.query_params))
    except ReportContractError as exc:
        return error_response(exc)
    return receipt_csv_response(receipt)


@router.post("/conclusion/export")
def post_versioned_export(body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    """POST 形式的新版导出：JSON 签发回执（含 CSV 全文与快照）。"""
    try:
        receipt = report_service.issue(body=body)
    except ReportContractError as exc:
        return error_response(exc)
    return {"ok": True, "receipt": report_service._annotate(receipt)}  # noqa: SLF001


# ------------------------------------------------------------- 回执签发
@router.post("/conclusion/reports")
@router.post("/conclusion/receipts")
@router.post("/receipts")
def issue_receipt(body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    try:
        receipt = report_service.issue(body=body)
    except ReportContractError as exc:
        return error_response(exc)
    return {"ok": True, "receipt": report_service._annotate(receipt)}  # noqa: SLF001


@router.get("/conclusion/receipts")
@router.get("/conclusion/reports")
def list_receipts(limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
    return {"ok": True, "items": report_service.report_store.list_receipts(limit=limit)}


# ------------------------------------------------------------- 回执恢复
@router.get("/conclusion/receipts/{receipt_id}")
@router.get("/conclusion/reports/{receipt_id}")
@router.get("/receipts/{receipt_id}")
def recover_receipt(receipt_id: str) -> Any:
    try:
        receipt = report_service.recover(receipt_id)
    except ReceiptNotFound as exc:
        return error_response(exc)
    return {"ok": True, "receipt": receipt}


@router.get("/conclusion/receipts/{receipt_id}/csv")
@router.get("/conclusion/reports/{receipt_id}/csv")
@router.get("/conclusion/receipts/{receipt_id}/download")
@router.get("/conclusion/reports/{receipt_id}/download")
@router.get("/receipts/{receipt_id}/csv")
def download_receipt_csv(receipt_id: str) -> Any:
    try:
        csv_text, receipt = report_service.receipt_csv(receipt_id)
    except ReceiptNotFound as exc:
        return error_response(exc)
    return receipt_csv_response({**receipt, "csv_text": csv_text})


@router.post("/conclusion/receipts/{receipt_id}/verify")
@router.post("/conclusion/reports/{receipt_id}/verify")
@router.post("/conclusion/receipts/{receipt_id}/write-back")
@router.post("/conclusion/reports/{receipt_id}/write-back")
def verify_receipt(receipt_id: str, body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    try:
        return report_service.verify_receipt(receipt_id, body)
    except ReceiptNotFound as exc:
        return error_response(exc)
    except ReportContractError as exc:
        return error_response(exc)


# ----------------------------------------------------------- 补证清单
@router.get("/conclusion/supplements")
@router.get("/conclusion/supplement")
def list_conclusion_supplements(
    status: str | None = Query(default=None),
    conclusion_no: str | None = Query(default=None),
) -> dict[str, Any]:
    return report_service.list_supplements(status=status, conclusion_no=conclusion_no)


@router.get("/protocol/supplements")
@router.get("/protocol/supplement")
@router.get("/supplements")
def list_supplements_alias(
    status: str | None = Query(default=None),
    conclusion_no: str | None = Query(default=None),
) -> dict[str, Any]:
    return report_service.list_supplements(status=status, conclusion_no=conclusion_no)


@router.post("/conclusion/supplements/write-back")
@router.post("/conclusion/supplement/write-back")
@router.post("/protocol/supplements/write-back")
@router.post("/protocol/supplement/write-back")
@router.post("/supplements/write-back")
@router.post("/supplement/write-back")
def write_back_supplements(body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    try:
        return report_service.write_back(body)
    except ReportContractError as exc:
        return error_response(exc)


@router.post("/conclusion/supplements/{key}/resolve")
@router.post("/conclusion/supplement/{key}/resolve")
@router.post("/protocol/supplements/{key}/resolve")
@router.post("/protocol/supplement/{key}/resolve")
def resolve_supplement(key: str, body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    try:
        return report_service.resolve_supplement(key, body)
    except SupplementNotFound as exc:
        return error_response(exc)
    except ReportContractError as exc:
        return error_response(exc)

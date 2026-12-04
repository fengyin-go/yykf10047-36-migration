"""实验结论版本报表服务：筛选对齐旧契约、签发/恢复回执、核对结果回写补证清单。

路由层只做 HTTP 编排，所有业务判定都在本服务与 ``app.report_contract`` 中。
"""
from __future__ import annotations

from typing import Any, Mapping

from app import report_contract as rc
from app.report_store import ReportStore, report_store as default_report_store
from app.store import store
from app.services import SERVICES


class ReportContractError(Exception):
    """报表契约业务错误基类；``status_code`` 由路由层映射为 HTTP 状态。"""

    status_code = 400
    code = "report_error"


class ContractRolledBack(ReportContractError):
    """新版入口已回滚：不允许再签发新报表，但已签回执仍可恢复与办理。"""

    status_code = 409
    code = "contract_rolled_back"


class ReceiptNotFound(ReportContractError):
    """回执不存在或从未签发；不得用临时请求伪造交付。"""

    status_code = 404
    code = "receipt_not_found"


class SupplementNotFound(ReportContractError):
    status_code = 404
    code = "supplement_not_found"


# 回写条目里可能出现的字段别名 -> 规范键。
_ITEM_FIELD_ALIASES = {
    "conclusion_no": "conclusion_no",
    "conclusionNo": "conclusion_no",
    "结论编号": "conclusion_no",
    "编号": "conclusion_no",
    "link_raw": "link_raw",
    "link": "link_raw",
    "关联方案": "link_raw",
    "关联方案原文": "link_raw",
    "relation_kind": "relation_kind",
    "relation": "relation_kind",
    "关联分类": "relation_kind",
    "kind": "relation_kind",
    "protocol_no": "protocol_no",
    "方案编号": "protocol_no",
    "关联方案编号": "protocol_no",
    "protocol_version": "protocol_version",
    "方案版本": "protocol_version",
    "关联方案版本": "protocol_version",
    "conclusion_id": "conclusion_id",
    "结论ID": "conclusion_id",
    "结论id": "conclusion_id",
    "conclusion_summary": "conclusion_summary",
    "结论摘要": "conclusion_summary",
    "note": "note",
    "备注": "note",
    "decision": "decision",
    "核对结论": "decision",
}

_DECISION_VERIFIED = {"confirmed", "verified", "ok", "done", "已核对", "核对通过", "通过", "确认"}
_DECISION_SUPPLEMENT = {"supplement", "todo", "pending", "补证", "待补证", "需补证", "补充"}


class ConclusionReportService:
    """版本化结论报表 + 核对回执 + 补证回写。"""

    def __init__(self, report_store: ReportStore | None = None):
        self.report_store = report_store or default_report_store

    # ------------------------------------------------------------ 筛选对齐
    def select_conclusions(self, query: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """与 ``GET /api/conclusion/export`` 完全一致的筛选与选中行语义。

        只把结论模块 ``LIST_FIELDS`` 中的查询参数当作字段过滤，
        ``keyword`` 走第一列（结论编号），``status`` 精确匹配。
        """
        svc = SERVICES["conclusion"]
        list_fields = svc.LIST_FIELDS
        filters: dict[str, str] = {}
        for key, value in query.items():
            if key in list_fields and value is not None and str(value).strip():
                filters[key] = str(value).strip()
        keyword = query.get("keyword")
        keyword = str(keyword).strip() if keyword is not None and str(keyword).strip() else None
        status = query.get("status")
        status = str(status).strip() if status is not None and str(status).strip() else None
        items, _total = svc.list_entries(
            filters=filters, keyword=keyword, status=status, page=1, size=1_000_000
        )
        effective = {
            "filters": filters,
            "keyword": keyword or "",
            "status": status or "",
        }
        return items, effective

    @staticmethod
    def relation_from(query: Mapping[str, Any], body: Mapping[str, Any] | None = None) -> str:
        candidates: list[Any] = []
        for mapping in (query, body or {}):
            for key in ("relation", "relation_type", "basis", "kind", "scope", "类别"):
                if key in mapping and mapping[key] not in (None, ""):
                    candidates.append(mapping[key])
        return rc.normalize_relation(candidates[0] if candidates else None)

    # ------------------------------------------------------------ 签发回执
    def issue(
        self,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """按筛选构建新版报表、签发并持久化核对回执，返回完整回执（含快照与 CSV）。"""
        query = dict(query or {})
        body = dict(body or {})

        # POST 体既支持 {"filters": {...}, "relation": ...}，也支持扁平筛选字段。
        nested_filters = body.get("filters") if isinstance(body.get("filters"), Mapping) else None
        selection_source: dict[str, Any] = dict(query)
        if nested_filters is not None:
            selection_source.update({k: v for k, v in nested_filters.items() if v not in (None, "")})
        for key, value in body.items():
            if key not in ("filters",) and value not in (None, ""):
                selection_source.setdefault(key, value)

        relation = self.relation_from(query, body)
        operator = (
            body.get("operator") or body.get("负责人") or query.get("operator") or query.get("operator_name")
        )
        operator = str(operator).strip() if operator else None

        state = self.report_store.get_contract_state()
        if state["active_version"] != "versioned":
            raise ContractRolledBack(
                "报表契约已回滚到旧版入口，新版报表停止签发；已签发回执仍可按回执编号恢复与办理。"
            )

        conclusions, effective = self.select_conclusions(selection_source)
        protocols = store.rows("protocol")

        receipt_id = self.report_store.next_receipt_id()
        enriched: list[dict[str, Any]] = []
        for conclusion in conclusions:
            evidence = rc.resolve_relation(conclusion, protocols)
            row = rc.build_report_row(conclusion, evidence, receipt_id=receipt_id)
            enriched.append(row)
        selected = rc.filter_report_rows(enriched, relation)

        csv_text = rc.build_csv(rc.V2_COLUMNS, selected, receipt_id=receipt_id)
        content_hash = rc.sha256_text(csv_text)
        issued_at = _now()
        signature = rc.sign_receipt(
            secret=self.report_store.secret,
            receipt_id=receipt_id,
            content_hash=content_hash,
            issued_at=issued_at,
        )
        receipt = {
            "receipt_id": receipt_id,
            "receipt_no": receipt_id,
            "contract_id": rc.CONTRACT_ID,
            "contract_version": rc.CONTRACT_VERSION,
            "relation_filter": relation,
            "filters": effective,
            "columns": list(rc.V2_COLUMNS),
            "rows": selected,
            "csv_text": csv_text,
            "content_hash": content_hash,
            "signature": signature,
            "issued_at": issued_at,
            "operator": operator,
        }
        return self.report_store.insert_receipt(receipt)

    # ------------------------------------------------------------ 恢复回执
    def recover(self, token: str, *, count_recovery: bool = True) -> dict[str, Any]:
        receipt = self.report_store.get_receipt(str(token or "").strip())
        if receipt is None:
            raise ReceiptNotFound(f"核对回执 {token} 不存在或从未签发，不能据此交付报表")
        if count_recovery:
            self.report_store.mark_recovered(receipt["receipt_id"])
            receipt = self.report_store.get_receipt(receipt["receipt_id"])  # type: ignore[assignment]
        receipt = self._annotate(receipt)
        return receipt

    def receipt_csv(self, token: str) -> tuple[str, dict[str, Any]]:
        receipt = self.recover(token)
        return receipt["csv_text"], receipt

    def _annotate(self, receipt: dict[str, Any]) -> dict[str, Any]:
        signature_valid = rc.verify_signature(
            secret=self.report_store.secret,
            receipt_id=receipt["receipt_id"],
            content_hash=receipt["content_hash"],
            issued_at=receipt["issued_at"],
            signature=receipt["signature"],
        )
        rows = receipt.get("rows") or []
        kind_counts = {"versioned": 0, "number_only": 0}
        for row in rows:
            kind = (row.get("_evidence") or {}).get("kind")
            if kind in kind_counts:
                kind_counts[kind] += 1
        receipt["signature_algorithm"] = "HMAC-SHA256"
        receipt["signature_valid"] = signature_valid
        receipt["report"] = {
            "contract_id": rc.CONTRACT_ID,
            "contract_version": rc.CONTRACT_VERSION,
            "columns": receipt["columns"],
            "row_count": len(rows),
            "relation_filter": receipt["relation_filter"],
            "kind_counts": kind_counts,
            "rows": rows,
            "csv": receipt["csv_text"],
            "content_hash": receipt["content_hash"],
        }
        receipt["download_url"] = f"/api/conclusion/receipts/{receipt['receipt_id']}/csv"
        receipt["recovery_url"] = f"/api/conclusion/receipts/{receipt['receipt_id']}"
        return receipt

    # ----------------------------------------------------- 核对结果回写
    def verify_receipt(
        self,
        token: str,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """凭已签回执按签发时快照办理核对，并把结果幂等回写补证清单。

        回滚期间同样可用：不重新解析当前方案库，关系一律以回执快照为准。
        """
        receipt = self.recover(token)
        body = dict(body or {})
        operator = body.get("operator") or body.get("负责人")
        operator = str(operator).strip() if operator else None

        overrides: dict[str, str] = {}
        for item in body.get("items") or []:
            if not isinstance(item, Mapping):
                continue
            no = self._pick(item, "conclusion_no")
            decision = str(self._pick(item, "decision") or "").strip().lower()
            if no and decision:
                overrides[str(no).strip()] = decision

        results: list[dict[str, Any]] = []
        created_total = 0
        for row in receipt["rows"]:
            frozen = row.get("_conclusion") or {}
            evidence = row.get("_evidence") or {}
            conclusion_no = row.get("结论编号") or frozen.get("结论编号") or ""
            decision = overrides.get(conclusion_no)
            if decision in _DECISION_SUPPLEMENT:
                kind = rc.KIND_NUMBER_ONLY
                status = rc.CHECK_SUPPLEMENT
                todo = True
            elif decision in _DECISION_VERIFIED:
                kind = rc.KIND_VERSIONED if evidence.get("kind") == rc.KIND_VERSIONED else evidence.get("kind", rc.KIND_NUMBER_ONLY)
                status = rc.CHECK_VERIFIED
                todo = False
            else:
                kind = evidence.get("kind", rc.KIND_NUMBER_ONLY)
                status = rc.CHECK_VERIFIED if kind == rc.KIND_VERSIONED else rc.CHECK_SUPPLEMENT
                todo = kind != rc.KIND_VERSIONED

            item, created = self.report_store.upsert_supplement(
                conclusion_no=conclusion_no,
                conclusion_id=self._as_int(row.get("结论ID") or frozen.get("id")),
                conclusion_summary=frozen.get("结论摘要", "") or row.get("版本证据", ""),
                link_raw=row.get("关联方案") or frozen.get("关联方案", ""),
                relation_kind=kind,
                protocol_no=evidence.get("protocol_no") or row.get("关联方案编号") or None,
                protocol_version=evidence.get("protocol_version") or row.get("关联方案版本") or None,
                evidence=evidence,
                receipt_id=receipt["receipt_id"],
                receipt_signature=receipt["signature"],
                source="signed-receipt",
                status=status,
                todo=todo,
                note=str(self._pick(body, "note") or ""),
                operator=operator,
            )
            created_total += int(created)
            self.report_store.add_check_event(
                action="receipt-verify",
                result=status,
                receipt_id=receipt["receipt_id"],
                conclusion_no=conclusion_no,
                operator=operator,
                payload={"kind": kind, "todo": todo, "created": created},
            )
            results.append(
                {
                    "conclusion_no": conclusion_no,
                    "relation_kind": kind,
                    "protocol_version": item.get("protocol_version"),
                    "status": item["status"],
                    "todo": item["todo"],
                    "created": created,
                    "supplement_id": item["id"],
                }
            )

        checklist = self.report_store.list_supplements()
        open_todos = [item for item in checklist if item.get("todo")]
        return {
            "ok": True,
            "message": f"回执 {receipt['receipt_id']} 核对结果已回写实验方案补证清单",
            "receipt_id": receipt["receipt_id"],
            "signature_valid": receipt["signature_valid"],
            "processed": len(results),
            "created": created_total,
            "verified_count": sum(1 for r in results if r["status"] == rc.CHECK_VERIFIED),
            "todo_count": sum(1 for r in results if r["todo"]),
            "results": results,
            "checklist": checklist,
            "open_todo_count": len(open_todos),
        }

    def write_back(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """旧清单办理路径的回写：把一份旧 CSV/旧清单的核对结果归到旧结论编号。

        与回执回写共用同一个唯一键幂等表，因此两条路径并发或重复办理时，
        每个旧结论编号在补证清单中始终只有一条、最多一个待办。
        """
        body = dict(body or {})
        raw_items = body.get("items")
        if raw_items is None:
            raw_items = [body]
        if not isinstance(raw_items, list):
            raise ReportContractError("回写内容需要 items 列表")

        operator = body.get("operator") or body.get("负责人")
        operator = str(operator).strip() if operator else None
        source = str(body.get("source") or "legacy-manifest").strip()
        receipt_id = body.get("receipt_id") or body.get("回执编号")
        receipt_signature = body.get("receipt_signature") or body.get("signature")

        protocols = store.rows("protocol")
        results: list[dict[str, Any]] = []
        created_total = 0
        for raw in raw_items:
            if not isinstance(raw, Mapping):
                continue
            no = str(self._pick(raw, "conclusion_no") or "").strip()
            if not no:
                continue
            link_raw = str(self._pick(raw, "link_raw") or "")
            kind_raw = str(self._pick(raw, "relation_kind") or "").strip()
            kind = self._normalize_kind(kind_raw)
            evidence: dict[str, Any] = {}
            protocol_no = self._pick(raw, "protocol_no")
            protocol_version = self._pick(raw, "protocol_version")

            if kind is None:
                # 旧清单本身只有关联原文：按当前库做一次核对（旧清单办理路径）。
                pseudo = {"关联方案": link_raw or no}
                ev = rc.resolve_relation(pseudo, protocols)
                kind = ev.kind
                evidence = ev.as_dict()
                protocol_no = protocol_no or ev.protocol_no or None
                protocol_version = protocol_version or ev.protocol_version or None
            elif kind == rc.KIND_VERSIONED:
                evidence = {"kind": kind, "source": "legacy-manifest", "reason": "旧清单标注有版本依据"}

            status_raw = str(self._pick(raw, "status") or "").strip()
            status = None
            if status_raw:
                status = status_raw if status_raw in ("待补证", "已核对", "已补证") else None
            todo = raw.get("todo")
            if isinstance(todo, str):
                todo = todo in ("1", "true", "True", "是")

            item, created = self.report_store.upsert_supplement(
                conclusion_no=no,
                conclusion_id=self._as_int(self._pick(raw, "conclusion_id")),
                conclusion_summary=str(self._pick(raw, "conclusion_summary") or ""),
                link_raw=link_raw,
                relation_kind=kind,
                protocol_no=str(protocol_no) if protocol_no else None,
                protocol_version=str(protocol_version) if protocol_version else None,
                evidence=evidence,
                receipt_id=str(receipt_id) if receipt_id else None,
                receipt_signature=str(receipt_signature) if receipt_signature else None,
                source=source,
                status=status,
                todo=bool(todo) if todo is not None else None,
                note=str(self._pick(raw, "note") or ""),
                operator=operator,
            )
            created_total += int(created)
            self.report_store.add_check_event(
                action="legacy-manifest-writeback",
                result=item["status"],
                receipt_id=str(receipt_id) if receipt_id else None,
                conclusion_no=no,
                operator=operator,
                payload={"source": source, "created": created},
            )
            results.append(
                {
                    "conclusion_no": no,
                    "supplement_id": item["id"],
                    "status": item["status"],
                    "todo": item["todo"],
                    "created": created,
                }
            )

        checklist = self.report_store.list_supplements(
            status=body.get("status") if isinstance(body.get("status"), str) else None
        )
        open_todos = [item for item in checklist if item.get("todo")]
        return {
            "ok": True,
            "message": f"旧清单核对结果已按旧结论编号回写补证清单（{len(results)} 条）",
            "processed": len(results),
            "created": created_total,
            "results": results,
            "checklist": checklist,
            "open_todo_count": len(open_todos),
        }

    # ------------------------------------------------------------ 清单查询
    def list_supplements(self, status: str | None = None, conclusion_no: str | None = None) -> dict[str, Any]:
        items = self.report_store.list_supplements(status=status, conclusion_no=conclusion_no)
        return {
            "ok": True,
            "items": items,
            "total": len(items),
            "open_todo_count": sum(1 for item in items if item.get("todo")),
        }

    def resolve_supplement(self, key: str | int, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        body = dict(body or {})
        status = str(body.get("status") or "已补证").strip()
        if status not in ("待补证", "已核对", "已补证"):
            raise ReportContractError(f"非法补证状态：{status}")
        item = self.report_store.resolve_supplement(
            key, status=status, note=str(body.get("note") or ""), operator=body.get("operator")
        )
        if item is None:
            raise SupplementNotFound(f"补证清单项 {key} 不存在")
        return {"ok": True, "message": f"补证项 {item['conclusion_no']} 已更新为{status}", "item": item}

    # ------------------------------------------------------------ 契约开关
    def contract_state(self) -> dict[str, Any]:
        return {"ok": True, **self.report_store.get_contract_state()}

    def rollback(self, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        body = dict(body or {})
        state = self.report_store.set_contract_state(
            "legacy",
            operator=body.get("operator") or body.get("by") or "发布负责人",
            reason=body.get("reason") or "新版报表上线后回滚到旧版入口；已签发回执仍可恢复",
        )
        self.report_store.add_check_event(
            action="contract-rollback", result="legacy", operator=body.get("operator")
        )
        return {"ok": True, "message": "报表入口已回滚到旧版契约（旧 CSV 接口保持可用）", "contract": state}

    def activate(self, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        body = dict(body or {})
        state = self.report_store.set_contract_state(
            "versioned",
            operator=body.get("operator") or body.get("by") or "发布负责人",
            reason=body.get("reason") or "重新启用带版本报表契约",
        )
        self.report_store.add_check_event(
            action="contract-activate", result="versioned", operator=body.get("operator")
        )
        return {"ok": True, "message": "带版本报表入口已启用", "contract": state}

    def set_state(self, body: Mapping[str, Any]) -> dict[str, Any]:
        raw = str(body.get("active_version") or body.get("version") or body.get("contract") or "").strip().lower()
        action = str(body.get("action") or "").strip().lower()
        if action in ("rollback", "rollback_to_legacy", "legacy") or raw in ("legacy", "v1", "old"):
            return self.rollback(body)
        if action in ("activate", "enable", "versioned") or raw in ("versioned", "v2", "new"):
            return self.activate(body)
        raise ReportContractError("需要 active_version=versioned|legacy 或 action=rollback|activate")

    # ------------------------------------------------------------ 小工具
    @staticmethod
    def _pick(mapping: Mapping[str, Any], canonical: str) -> Any:
        aliases = [name for name, target in _ITEM_FIELD_ALIASES.items() if target == canonical]
        for name in [canonical, *aliases]:
            if name in mapping and mapping[name] is not None:
                return mapping[name]
        return None

    @staticmethod
    def _normalize_kind(value: str) -> str | None:
        key = str(value or "").strip().lower()
        if not key:
            return None
        if key in (rc.KIND_VERSIONED, "versioned", "with_version", "provable") or "有版本" in key or "可证明" in key:
            return rc.KIND_VERSIONED
        if key in (rc.KIND_NUMBER_ONLY, "number_only", "number-only", "number") or "仅有编号" in key or "只有编号" in key:
            return rc.KIND_NUMBER_ONLY
        return None

    @staticmethod
    def _as_int(value: Any) -> int | None:
        try:
            return int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


conclusion_report_service = ConclusionReportService()

"""实验方案补证清单服务：把版本报表仓库里的幂等清单适配为通用模块资源。

补证清单的权威存储是 ``app.report_store.supplement_todos``（以旧结论编号为
唯一键）；本服务让它同时能走统一的 ``/api/supplement`` 列表/导出/动作接口，
旧脚本与通用工作台也能读取同一份清单，而不会产生第二份数据。
"""
from __future__ import annotations

from typing import Any

from app.report_contract import KIND_NUMBER_ONLY_CN, KIND_VERSIONED_CN
from app.report_store import report_store
from app.services.base import BaseModuleService


class SupplementService(BaseModuleService):
    MODULE = "supplement"
    ENTITY = "实验方案补证清单"
    LIST_FIELDS = ["补证编号", "结论编号", "关联方案", "关联分类", "方案编号", "方案版本", "负责人", "备注"]
    REQUIRED_FIELDS = ["结论编号"]
    STATUS_ORDER = ["待补证", "已核对", "已补证"]
    ACTION_RULES = {
        "核对通过": "已核对",
        "标记已补证": "已补证",
        "退回补证": "待补证",
    }
    NEGATIVE_ACTIONS = ["退回补证"]

    # ------------------------------------------------------------ 映射
    @staticmethod
    def _to_row(item: dict[str, Any]) -> dict[str, Any]:
        kind_cn = KIND_VERSIONED_CN if item.get("relation_kind") == "versioned" else KIND_NUMBER_ONLY_CN
        return {
            "id": item["id"],
            "补证编号": f"BZ-{int(item['id']):06d}",
            "结论编号": item.get("conclusion_no", ""),
            "关联方案": item.get("link_raw", ""),
            "关联分类": kind_cn,
            "方案编号": item.get("protocol_no") or "",
            "方案版本": item.get("protocol_version") or "",
            "负责人": "",
            "备注": item.get("note") or "",
            "status": item.get("status", "待补证"),
            "pending": bool(item.get("todo")),
            "abnormal": item.get("status") == "待补证",
            "receipt_id": item.get("receipt_id") or "",
            "check_count": item.get("check_count", 0),
        }

    def _all_rows(self) -> list[dict[str, Any]]:
        return [self._to_row(item) for item in report_store.list_supplements()]

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = self._all_rows()
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        item = report_store.get_supplement(entry_id)
        return self._to_row(item) if item else None

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [field for field in self.REQUIRED_FIELDS if not str(values.get(field) or "").strip()]
        if missing:
            return None, missing
        # 复用版本报表服务的幂等回写，保证与回执/旧清单路径同一张表、同一个待办。
        from app.services.conclusion_report import conclusion_report_service

        result = conclusion_report_service.write_back(
            {
                "items": [
                    {
                        "conclusion_no": values.get("结论编号"),
                        "link_raw": values.get("关联方案", ""),
                        "relation_kind": values.get("关联分类", ""),
                        "protocol_no": values.get("方案编号", ""),
                        "protocol_version": values.get("方案版本", ""),
                        "note": values.get("备注", ""),
                        "source": "generic-supplement-create",
                    }
                ]
            }
        )
        no = str(values.get("结论编号")).strip()
        row = self._all_rows()
        match = next((r for r in row if r["结论编号"] == no), None)
        return match, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        item = report_store.resolve_supplement(entry_id, status=target)
        if item is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        return self._to_row(item), f"{self.ENTITY}已{action}"

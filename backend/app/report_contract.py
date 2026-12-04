"""实验结论「带版本的报表契约」领域逻辑（与 Web/存储无关，可独立测试）。

迁移目标：
- 旧 CSV 契约（``/api/conclusion/export``）保持原列名、次序、BOM 与转义，
  本模块不参与旧契约的输出；
- 新契约 ``conclusion-report/v2`` 使用一套固定列，所有行同构，
  并把每条结论区分为：
  * ``versioned``（有版本依据）：能在实验方案库中定位到唯一的方案记录与版本；
  * ``number_only``（仅有编号）：关联值只有旧编号、无法证明被采用的版本。

回执在签发时把报表行快照与 CSV 全文固化并签名；恢复回执只读取快照，
绝不按当前数据库重新解释（例如签发后才发布的同编号更正）。
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

CONTRACT_ID = "conclusion-report"
CONTRACT_VERSION = "v2.0"
CONTRACT_LABEL = "实验结论带版本报表契约"

# 关联分类的规范值（同时也是新报表「关联分类」列的输出文案）。
KIND_VERSIONED = "versioned"
KIND_NUMBER_ONLY = "number_only"
KIND_VERSIONED_CN = "有版本依据"
KIND_NUMBER_ONLY_CN = "仅有编号"

# 核对状态文案。
CHECK_ISSUED = "已签发待核对"
CHECK_VERIFIED = "已核对"        # 凭已签回执核对到可证明版本
CHECK_SUPPLEMENT = "待补证"      # 仅有旧编号，需回结论页补证
CHECK_SUPPLEMENTED = "已补证"    # 负责人已回结论页补齐版本依据

# 新报表唯一列集合：一次报表只有这一套列，任何分类的行都同构。
V2_COLUMNS: list[str] = [
    "回执编号",
    "契约版本",
    "结论ID",
    "结论编号",
    "关联方案",
    "关联分类",
    "关联方案编号",
    "关联方案版本",
    "方案记录ID",
    "方案批准日期",
    "方案负责人",
    "版本证据",
    "核对状态",
    "备注",
]

# 旧契约表头（仅用于测试/文档对照；旧导出路由仍在 resource.py 内原实现）。
LEGACY_COLUMNS: list[str] = ["id", "结论编号", "关联方案", "结论摘要", "数据附件", "负责人", "附注", "status"]

# 关联分类筛选参数的别名 -> 规范值。
RELATION_ALIASES: dict[str, str] = {
    "": "all",
    "all": "all",
    "any": "all",
    "全部": "all",
    "所有": "all",
    "versioned": KIND_VERSIONED,
    "with_version": KIND_VERSIONED,
    "with-version": KIND_VERSIONED,
    "version": KIND_VERSIONED,
    "versions": KIND_VERSIONED,
    "provable": KIND_VERSIONED,
    "evidence": KIND_VERSIONED,
    "有版本依据": KIND_VERSIONED,
    "有版本": KIND_VERSIONED,
    "版本依据": KIND_VERSIONED,
    "可证明": KIND_VERSIONED,
    "版本可核对": KIND_VERSIONED,
    "number_only": KIND_NUMBER_ONLY,
    "number-only": KIND_NUMBER_ONLY,
    "numberonly": KIND_NUMBER_ONLY,
    "number": KIND_NUMBER_ONLY,
    "numbers": KIND_NUMBER_ONLY,
    "legacy": KIND_NUMBER_ONLY,
    "old_number": KIND_NUMBER_ONLY,
    "仅有编号": KIND_NUMBER_ONLY,
    "只有编号": KIND_NUMBER_ONLY,
    "仅编号": KIND_NUMBER_ONLY,
    "无版本依据": KIND_NUMBER_ONLY,
    "旧记录": KIND_NUMBER_ONLY,
}

# CSV 公式注入防护：与旧导出保持同一套规则。
_INJECTION_PREFIX = ("=", "+", "-", "@")

# 关联值里编号与版本之间允许的分隔符。
_VERSION_SPLIT_RE = re.compile(r"[@/／|｜:：#\t ]+")


def normalize_relation(value: str | None) -> str:
    """把各种 ``relation``/``basis`` 取值归一为 ``all``/``versioned``/``number_only``。"""
    if value is None:
        return "all"
    key = str(value).strip().lower()
    if key in RELATION_ALIASES:
        return RELATION_ALIASES[key]
    # 中文别名不做 lower 影响（中文无大小写），再直接查一次原文。
    return RELATION_ALIASES.get(str(value).strip(), "all")


def csv_safe(value: Any) -> Any:
    """与旧接口一致的 CSV 注入转义：危险起始字符前补单引号。"""
    text = "" if value is None else str(value)
    if text.startswith(_INJECTION_PREFIX):
        return "'" + text
    return value


def build_csv(columns: list[str], rows: Iterable[dict[str, Any]], *, receipt_id: str = "") -> str:
    """按固定列集合生成带 BOM、LF 行尾、标准 quoting 与注入防护的 CSV 全文。

    ``rows`` 中每行只需包含 ``columns`` 里的键；缺失键按空串处理。
    第一列 ``回执编号`` 由本函数统一填充，保证整张报表可追溯到同一张回执。
    """
    buffer = io.StringIO()
    buffer.write("\ufeff")  # UTF-8 BOM，与旧导出契约一致（Excel 直接打开不乱码）
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        line: list[Any] = []
        for column in columns:
            if column == "回执编号":
                line.append(receipt_id or row.get("回执编号", ""))
            elif column == "契约版本":
                line.append(f"{CONTRACT_ID}/{CONTRACT_VERSION}")
            else:
                line.append(csv_safe(row.get(column, "")))
        writer.writerow(line)
    return buffer.getvalue()


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def sign_receipt(*, secret: str, receipt_id: str, content_hash: str, issued_at: str) -> str:
    """对回执关键事实做 HMAC-SHA256 签名；恢复时可据此验证回执未被伪造/篡改。"""
    payload = "\n".join([receipt_id, CONTRACT_ID, CONTRACT_VERSION, content_hash, issued_at])
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_signature(*, secret: str, receipt_id: str, content_hash: str, issued_at: str, signature: str) -> bool:
    expected = sign_receipt(
        secret=secret,
        receipt_id=receipt_id,
        content_hash=content_hash,
        issued_at=issued_at,
    )
    return hmac.compare_digest(expected, str(signature or ""))


@dataclass
class VersionEvidence:
    """一条结论关联到方案库的核对结果（签发时冻结）。"""

    kind: str = KIND_NUMBER_ONLY
    rule: str = "unresolved"
    reason: str = ""
    protocol_id: int | None = None
    protocol_no: str | None = None
    protocol_version: str | None = None
    protocol_status: str | None = None
    approved_date: str | None = None
    owner: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "kind_cn": KIND_VERSIONED_CN if self.kind == KIND_VERSIONED else KIND_NUMBER_ONLY_CN,
            "match_rule": self.rule,
            "reason": self.reason,
            "protocol_id": self.protocol_id,
            "protocol_no": self.protocol_no,
            "protocol_version": self.protocol_version,
            "protocol_status": self.protocol_status,
            "approved_date": self.approved_date,
            "owner": self.owner,
        }


def _norm_text(value: Any) -> str:
    return str(value or "").strip()


def _version_matches(claimed: str, actual: str) -> bool:
    """版本判别：精确相等，或互相包含（兼容 ``V1.0`` 与 ``V1.0（初版）`` 这类写法）。"""
    claimed = _norm_text(claimed)
    actual = _norm_text(actual)
    if not claimed or not actual:
        return False
    if claimed == actual:
        return True
    return claimed in actual or actual in claimed


def parse_link(link_raw: str, protocol_rows: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """从结论的 ``关联方案`` 原文中解析出（方案编号, 版本判别）。

    优先用库内已知方案编号做最长匹配，避免 ``FA-1`` 误匹配 ``FA-10``；
    编号之后的残留文本按分隔符切出可能的版本写法。
    """
    raw = _norm_text(link_raw)
    if not raw:
        return None, None

    numbers = sorted(
        {_norm_text(row.get("方案编号")) for row in protocol_rows if _norm_text(row.get("方案编号"))},
        key=len,
        reverse=True,
    )
    for pno in numbers:
        if raw == pno:
            return pno, None
        if raw.startswith(pno):
            remainder = raw[len(pno):].strip()
            # 去掉开头的分隔符；剩余整体作为版本判别（允许内部含空格/括号说明）。
            remainder = _VERSION_SPLIT_RE.sub(" ", remainder, count=1).strip() if remainder else ""
            remainder = remainder.strip(" @/／|｜:：#\t")
            return pno, (remainder or None)
        # 关联原文里把编号包在更长描述中时的兜底包含匹配。
        if pno in raw:
            idx = raw.find(pno) + len(pno)
            remainder = raw[idx:].strip(" @/／|｜:：#\t")
            return pno, (remainder or None)

    # 库内没有任何方案编号能对上：尝试把第一段形似编号的 token 当作旧编号。
    token = re.split(r"[\s@/／|｜:：#]+", raw, maxsplit=1)[0]
    return (token or raw) if token else raw, None


def resolve_relation(conclusion: dict[str, Any], protocol_rows: list[dict[str, Any]]) -> VersionEvidence:
    """核对一条结论与方案库的关系，产出可证明版本证据或「仅有编号」判定。

    判定规则（全部基于调用时刻的数据库；回执层会把结果快照冻结）：
    1. 关联原文显式带版本且能命中某条方案记录 -> ``versioned``（explicit_version）；
    2. 只给编号，但该编号在库内唯一对应一条方案记录 -> ``versioned``（unique_number，
       数据库能证明该编号下的唯一版本）；
    3. 其余情况（编号在库内不存在、同编号多版本且无法判别、显式版本查无记录）
       -> ``number_only``，不输出任何版本依据。
    """
    raw = _norm_text(conclusion.get("关联方案"))
    protocols = [row for row in protocol_rows if _norm_text(row.get("方案编号"))]
    pno, claimed_version = parse_link(raw, protocols)

    if not pno:
        return VersionEvidence(
            kind=KIND_NUMBER_ONLY,
            rule="empty_link",
            reason="结论未填写关联方案编号，无法核对版本",
        )

    same_no = [row for row in protocols if _norm_text(row.get("方案编号")) == pno]
    if not same_no:
        return VersionEvidence(
            kind=KIND_NUMBER_ONLY,
            rule="number_without_protocol",
            protocol_no=pno,
            reason=f"关联编号 {pno} 在实验方案库中没有对应记录，仅有旧编号",
        )

    if claimed_version:
        matched = [
            row for row in same_no
            if _version_matches(claimed_version, _norm_text(row.get("方案版本")))
        ]
        if len(matched) == 1:
            row = matched[0]
            return _evidence_from_row(row, KIND_VERSIONED, "explicit_version",
                                      f"关联原文标注版本 {claimed_version}，与方案记录#{row.get('id')} 一致")
        if len(matched) > 1:
            # 同一版本写法命中多条（极端数据），无法唯一证明。
            return VersionEvidence(
                kind=KIND_NUMBER_ONLY,
                rule="ambiguous_version",
                protocol_no=pno,
                reason=f"编号 {pno} 下版本 {claimed_version} 命中多条方案记录，无法唯一核对",
            )
        return VersionEvidence(
            kind=KIND_NUMBER_ONLY,
            rule="version_not_evidenced",
            protocol_no=pno,
            reason=f"编号 {pno} 下找不到版本 {claimed_version} 的方案记录，版本无依据",
        )

    if len(same_no) == 1:
        row = same_no[0]
        return _evidence_from_row(
            row, KIND_VERSIONED, "unique_number",
            f"编号 {pno} 在库内唯一对应版本 {_norm_text(row.get('方案版本'))}",
        )

    versions = "、".join(_norm_text(row.get("方案版本")) or f"#{row.get('id')}" for row in same_no)
    return VersionEvidence(
        kind=KIND_NUMBER_ONLY,
        rule="same_number_multiple_versions",
        protocol_no=pno,
        reason=f"编号 {pno} 存在同编号多版本（{versions}），关联未指明采用版本，不能证明",
    )


def _evidence_from_row(row: dict[str, Any], kind: str, rule: str, reason: str) -> VersionEvidence:
    return VersionEvidence(
        kind=kind,
        rule=rule,
        reason=reason,
        protocol_id=int(row["id"]) if str(row.get("id", "")).isdigit() else row.get("id"),
        protocol_no=_norm_text(row.get("方案编号")),
        protocol_version=_norm_text(row.get("方案版本")),
        protocol_status=_norm_text(row.get("status")),
        approved_date=_norm_text(row.get("批准日期")),
        owner=_norm_text(row.get("负责人")),
    )


def build_report_row(conclusion: dict[str, Any], evidence: VersionEvidence, *, receipt_id: str) -> dict[str, Any]:
    """把一条结论 + 核对证据展开成新契约的一行（列与 V2_COLUMNS 对齐）。"""
    versioned = evidence.kind == KIND_VERSIONED
    if versioned:
        evidence_text = evidence.reason or (
            f"方案记录#{evidence.protocol_id} {evidence.protocol_no} {evidence.protocol_version}"
        )
        check_status = CHECK_ISSUED
    else:
        evidence_text = evidence.reason or "仅有编号，数据库中无可证明的关联版本"
        check_status = CHECK_SUPPLEMENT
    return {
        "回执编号": receipt_id,
        "契约版本": f"{CONTRACT_ID}/{CONTRACT_VERSION}",
        "结论ID": conclusion.get("id", ""),
        "结论编号": _norm_text(conclusion.get("结论编号")),
        "关联方案": _norm_text(conclusion.get("关联方案")),
        "关联分类": KIND_VERSIONED_CN if versioned else KIND_NUMBER_ONLY_CN,
        "关联方案编号": evidence.protocol_no or "",
        "关联方案版本": evidence.protocol_version or "",
        "方案记录ID": evidence.protocol_id if evidence.protocol_id is not None else "",
        "方案批准日期": evidence.approved_date or "",
        "方案负责人": evidence.owner or "",
        "版本证据": evidence_text,
        "核对状态": check_status,
        "备注": _norm_text(conclusion.get("附注")),
        # 结构化证据随快照保存（不进 CSV 列），供回执恢复与回写使用。
        "_evidence": evidence.as_dict(),
        "_conclusion": {
            "id": conclusion.get("id"),
            "结论编号": _norm_text(conclusion.get("结论编号")),
            "关联方案": _norm_text(conclusion.get("关联方案")),
            "结论摘要": _norm_text(conclusion.get("结论摘要")),
            "负责人": _norm_text(conclusion.get("负责人")),
            "status": _norm_text(conclusion.get("status")),
        },
    }


def filter_report_rows(rows: list[dict[str, Any]], relation: str) -> list[dict[str, Any]]:
    """按关联分类筛选报表行；``all`` 原样返回（保持与旧下载同一筛选的选中行）。"""
    if relation == KIND_VERSIONED:
        return [row for row in rows if row.get("_evidence", {}).get("kind") == KIND_VERSIONED]
    if relation == KIND_NUMBER_ONLY:
        return [row for row in rows if row.get("_evidence", {}).get("kind") == KIND_NUMBER_ONLY]
    return list(rows)

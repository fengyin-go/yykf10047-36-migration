"""版本报表的持久化仓库：核对回执、契约开关、实验方案补证清单与核对流水。

复用 ``WORKBENCH_DB`` 指向的同一个 SQLite 文件（与 ``app.store.Store`` 的
``modules`` 表共存），所有写操作使用 ``BEGIN IMMEDIATE`` 串行化，
补证清单以「旧结论编号」为唯一键做幂等 upsert，保证并发/重试下只产生一个待办。
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import report_contract as rc


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_receipt_id() -> str:
    return f"RCPT-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{secrets.token_hex(4).upper()}"


class ReportStore:
    """回执/契约/补证清单的 SQLite 仓库；单例见模块底部 ``report_store``。"""

    def __init__(self, path: str | Path | None = None, secret: str | None = None):
        self.path = Path(path or os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._secret_override = secret
        self._init_schema()
        self.secret = secret or os.environ.get("REPORT_RECEIPT_SECRET") or self._load_secret()
        # 首次使用时把契约开关初始化为「新版在线」，与迁移上线后的故事起点一致；
        # 可用环境变量 REPORT_CONTRACT_ACTIVE=legacy 让部署以回滚态启动。
        self._init_contract_state()

    def next_receipt_id(self) -> str:
        """生成一个库内尚未使用的回执号（回执号同时作为回执编号）。"""
        for _ in range(10):
            candidate = new_receipt_id()
            if self.get_receipt(candidate) is None:
                return candidate
        raise RuntimeError("无法生成唯一回执编号")  # pragma: no cover

    # ------------------------------------------------------------------ 基础
    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        return db

    def _init_schema(self) -> None:
        with closing(self.connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS report_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS report_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    receipt_no TEXT NOT NULL UNIQUE,
                    contract_id TEXT NOT NULL,
                    contract_version TEXT NOT NULL,
                    relation_filter TEXT NOT NULL,
                    query_json TEXT NOT NULL,
                    columns_json TEXT NOT NULL,
                    rows_json TEXT NOT NULL,
                    csv_text TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    issued_at TEXT NOT NULL,
                    operator TEXT,
                    status TEXT NOT NULL DEFAULT 'issued',
                    recover_count INTEGER NOT NULL DEFAULT 0,
                    last_recovered_at TEXT
                );
                CREATE TABLE IF NOT EXISTS contract_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active_version TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    updated_by TEXT,
                    reason TEXT
                );
                CREATE TABLE IF NOT EXISTS supplement_todos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conclusion_no TEXT NOT NULL UNIQUE,
                    conclusion_id INTEGER,
                    conclusion_summary TEXT,
                    link_raw TEXT,
                    relation_kind TEXT NOT NULL,
                    protocol_no TEXT,
                    protocol_version TEXT,
                    evidence_json TEXT,
                    receipt_id TEXT,
                    receipt_signature TEXT,
                    source TEXT NOT NULL DEFAULT 'receipt',
                    status TEXT NOT NULL DEFAULT '待补证',
                    todo INTEGER NOT NULL DEFAULT 1,
                    check_count INTEGER NOT NULL DEFAULT 0,
                    note TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS check_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    receipt_id TEXT,
                    conclusion_no TEXT,
                    action TEXT NOT NULL,
                    result TEXT NOT NULL,
                    operator TEXT,
                    created_at TEXT NOT NULL,
                    payload_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_supplement_status ON supplement_todos(status);
                CREATE INDEX IF NOT EXISTS idx_receipts_issued ON report_receipts(issued_at);
                """
            )

    def _load_secret(self) -> str:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT value FROM report_meta WHERE key='receipt_secret'"
            ).fetchone()
            if row:
                return row["value"]
            secret = secrets.token_hex(32)
            db.execute(
                "INSERT OR IGNORE INTO report_meta(key, value) VALUES ('receipt_secret', ?)",
                (secret,),
            )
            db.commit()
            return secret

    # ------------------------------------------------------------- 契约开关
    def _init_contract_state(self) -> None:
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT active_version FROM contract_state WHERE id=1").fetchone()
            if row is None:
                initial = (os.environ.get("REPORT_CONTRACT_ACTIVE", "versioned").strip().lower()
                           in ("legacy", "v1", "old", "old_entry")) and "legacy" or "versioned"
                db.execute(
                    "INSERT INTO contract_state(id, active_version, updated_at, updated_by, reason) "
                    "VALUES (1, ?, ?, 'system', '首次启动：按环境/默认值初始化报表入口')",
                    (initial, _now_iso()),
                )
                db.commit()

    def get_contract_state(self) -> dict[str, Any]:
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM contract_state WHERE id=1").fetchone()
        active = row["active_version"] if row else "versioned"
        return {
            "contract_id": rc.CONTRACT_ID,
            "contract_version": rc.CONTRACT_VERSION,
            "active_version": active,  # versioned=新版入口在线；legacy=已回滚到旧版入口
            "rolled_back": active == "legacy",
            "legacy_entry": "/api/conclusion/export",
            "versioned_entry": "/api/conclusion/report",
            "updated_at": row["updated_at"] if row else None,
            "updated_by": row["updated_by"] if row else None,
            "reason": row["reason"] if row else None,
        }

    def set_contract_state(
        self, active_version: str, *, operator: str | None = None, reason: str | None = None
    ) -> dict[str, Any]:
        if active_version not in ("versioned", "legacy"):
            raise ValueError(f"未知报表入口版本：{active_version}")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO contract_state(id, active_version, updated_at, updated_by, reason) "
                "VALUES (1, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET active_version=excluded.active_version, "
                "updated_at=excluded.updated_at, updated_by=excluded.updated_by, reason=excluded.reason",
                (active_version, _now_iso(), operator or "负责人", reason),
            )
        return self.get_contract_state()

    # --------------------------------------------------------------- 回执
    def insert_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        """持久化一张已签发回执（含不可变报表快照与签名）。

        回执号必须由调用方先用 :meth:`next_receipt_id` 取得并据此构建 CSV/签名，
        因此这里不再改换 ID，保证 CSV 内回执编号、签名载荷与主键三者一致。
        """
        record = dict(receipt)
        receipt_id = record["receipt_id"]
        record.setdefault("receipt_no", receipt_id)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                INSERT INTO report_receipts (
                    receipt_id, receipt_no, contract_id, contract_version,
                    relation_filter, query_json, columns_json, rows_json, csv_text,
                    content_hash, signature, issued_at, operator, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued')
                """,
                (
                    receipt_id,
                    record["receipt_no"],
                    record["contract_id"],
                    record["contract_version"],
                    record.get("relation_filter", "all"),
                    json.dumps(record.get("filters", {}), ensure_ascii=False, sort_keys=True),
                    json.dumps(record["columns"], ensure_ascii=False),
                    json.dumps(record["rows"], ensure_ascii=False),
                    record["csv_text"],
                    record["content_hash"],
                    record["signature"],
                    record["issued_at"],
                    record.get("operator"),
                ),
            )
        return self.get_receipt(receipt_id)  # type: ignore[return-value]

    def get_receipt(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM report_receipts WHERE receipt_id=? OR receipt_no=?",
                (token, token),
            ).fetchone()
        if row is None:
            return None
        return self._receipt_row_to_dict(row)

    def list_receipts(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT receipt_id, receipt_no, contract_version, relation_filter, "
                "content_hash, signature, issued_at, operator, status, recover_count "
                "FROM report_receipts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_recovered(self, receipt_id: str) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                "UPDATE report_receipts SET recover_count=recover_count+1, "
                "last_recovered_at=? WHERE receipt_id=?",
                (_now_iso(), receipt_id),
            )

    def _receipt_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "receipt_id": row["receipt_id"],
            "receipt_no": row["receipt_no"],
            "contract_id": row["contract_id"],
            "contract_version": row["contract_version"],
            "relation_filter": row["relation_filter"],
            "filters": json.loads(row["query_json"] or "{}"),
            "columns": json.loads(row["columns_json"] or "[]"),
            "rows": json.loads(row["rows_json"] or "[]"),
            "csv_text": row["csv_text"],
            "content_hash": row["content_hash"],
            "signature": row["signature"],
            "issued_at": row["issued_at"],
            "operator": row["operator"],
            "status": row["status"],
            "recover_count": row["recover_count"],
            "last_recovered_at": row["last_recovered_at"],
        }

    # ---------------------------------------------------------- 补证清单
    def upsert_supplement(
        self,
        *,
        conclusion_no: str,
        conclusion_id: int | None = None,
        conclusion_summary: str = "",
        link_raw: str = "",
        relation_kind: str = rc.KIND_NUMBER_ONLY,
        protocol_no: str | None = None,
        protocol_version: str | None = None,
        evidence: dict[str, Any] | None = None,
        receipt_id: str | None = None,
        receipt_signature: str | None = None,
        source: str = "receipt",
        status: str | None = None,
        todo: bool | None = None,
        note: str = "",
        operator: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """按旧结论编号幂等写入补证清单；返回 (清单行, 是否本次新建)。

        已存在时合并核对依据与计数，绝不新增第二条；状态/待办标记按本次结果收敛。
        """
        conclusion_no = str(conclusion_no or "").strip()
        if not conclusion_no:
            raise ValueError("补证清单必须归属到旧结论编号（结论编号不能为空）")
        now = _now_iso()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM supplement_todos WHERE conclusion_no=?", (conclusion_no,)
            ).fetchone()
            if existing is None:
                new_status = status or (
                    rc.CHECK_VERIFIED if relation_kind == rc.KIND_VERSIONED else rc.CHECK_SUPPLEMENT
                )
                new_todo = 0 if (todo is False or (todo is None and relation_kind == rc.KIND_VERSIONED)) else 1
                cur = db.execute(
                    """
                    INSERT INTO supplement_todos (
                        conclusion_no, conclusion_id, conclusion_summary, link_raw, relation_kind,
                        protocol_no, protocol_version, evidence_json, receipt_id, receipt_signature,
                        source, status, todo, check_count, note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        conclusion_no, conclusion_id, conclusion_summary, link_raw, relation_kind,
                        protocol_no, protocol_version,
                        json.dumps(evidence or {}, ensure_ascii=False),
                        receipt_id, receipt_signature, source, new_status, new_todo, note, now, now,
                    ),
                )
                row_id = cur.lastrowid
                created = True
            else:
                # 合并：新版本依据（来自已签回执快照）优先补全；核对次数累加。
                merged_kind = existing["relation_kind"]
                if relation_kind == rc.KIND_VERSIONED:
                    merged_kind = rc.KIND_VERSIONED
                merged_status = existing["status"]
                merged_todo = existing["todo"]
                if status:
                    merged_status = status
                elif relation_kind == rc.KIND_VERSIONED and existing["status"] == rc.CHECK_SUPPLEMENT:
                    # 凭已签回执取得可证明版本后，补证项收敛为核对通过、不再是待办。
                    merged_status = rc.CHECK_VERIFIED
                    merged_todo = 0
                if todo is not None:
                    merged_todo = 1 if todo else 0
                elif relation_kind == rc.KIND_VERSIONED:
                    merged_todo = 0
                # 证据合并：已有的回执快照证据优先保留， incoming 中的空值
                # （例如回滚后用旧清单重新核对得到的「同编号多版本」空版本）不得覆盖。
                existing_evidence = json.loads(existing["evidence_json"] or "{}")
                merged_evidence = dict(existing_evidence)
                for key, value in (evidence or {}).items():
                    if value is None or value == "":
                        continue
                    merged_evidence[key] = value
                db.execute(
                    """
                    UPDATE supplement_todos SET
                        conclusion_id = COALESCE(?, conclusion_id),
                        conclusion_summary = CASE WHEN ? <> '' THEN ? ELSE conclusion_summary END,
                        link_raw = CASE WHEN ? <> '' THEN ? ELSE link_raw END,
                        relation_kind = ?,
                        protocol_no = COALESCE(?, protocol_no),
                        protocol_version = COALESCE(?, protocol_version),
                        evidence_json = ?,
                        receipt_id = COALESCE(?, receipt_id),
                        receipt_signature = COALESCE(?, receipt_signature),
                        source = ?,
                        status = ?,
                        todo = ?,
                        check_count = check_count + 1,
                        note = CASE WHEN ? <> '' THEN ? ELSE note END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        conclusion_id,
                        conclusion_summary, conclusion_summary,
                        link_raw, link_raw,
                        merged_kind,
                        protocol_no, protocol_version,
                        json.dumps(merged_evidence, ensure_ascii=False),
                        receipt_id, receipt_signature, source,
                        merged_status, merged_todo,
                        note, note, now, existing["id"],
                    ),
                )
                row_id = existing["id"]
                created = False
            row = db.execute("SELECT * FROM supplement_todos WHERE id=?", (row_id,)).fetchone()
        return self._supplement_row_to_dict(row), created

    def list_supplements(self, status: str | None = None, conclusion_no: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM supplement_todos WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if conclusion_no:
            sql += " AND conclusion_no=?"
            params.append(conclusion_no)
        sql += " ORDER BY id ASC"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [self._supplement_row_to_dict(row) for row in rows]

    def get_supplement(self, key: str | int) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            if isinstance(key, int) or str(key).isdigit():
                row = db.execute("SELECT * FROM supplement_todos WHERE id=?", (int(key),)).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM supplement_todos WHERE conclusion_no=?", (str(key),)
                ).fetchone()
        return self._supplement_row_to_dict(row) if row else None

    def resolve_supplement(
        self, key: str | int, *, status: str = "已补证", note: str = "", operator: str | None = None
    ) -> dict[str, Any] | None:
        row = self.get_supplement(key)
        if row is None:
            return None
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE supplement_todos SET status=?, todo=0, note=?, updated_at=? WHERE id=?",
                (status, note or row.get("note") or "", _now_iso(), row["id"]),
            )
        return self.get_supplement(row["id"])

    def add_check_event(
        self, *, action: str, result: str, receipt_id: str | None = None,
        conclusion_no: str | None = None, operator: str | None = None, payload: dict[str, Any] | None = None
    ) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO check_events(receipt_id, conclusion_no, action, result, operator, created_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt_id, conclusion_no, action, result, operator, _now_iso(),
                    json.dumps(payload or {}, ensure_ascii=False),
                ),
            )

    def _supplement_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            data["evidence"] = json.loads(data.pop("evidence_json") or "{}")
        except json.JSONDecodeError:
            data["evidence"] = {}
        data["todo"] = bool(data.get("todo"))
        data["check_count"] = int(data.get("check_count") or 0)
        return data


report_store = ReportStore()

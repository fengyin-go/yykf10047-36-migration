"""版本报表契约的单元测试：列契约、关系判定、CSV 转义、签名与幂等补证。"""
from __future__ import annotations

import csv
import io

import pytest

from app import report_contract as rc
from app.report_store import ReportStore


PROTOCOLS = [
    {"id": 1, "status": "已确认", "方案编号": "FA-001", "方案版本": "V1.0",
     "批准日期": "2026-11-01", "负责人": "林方案"},
    {"id": 2, "status": "已确认", "方案编号": "FA-002", "方案版本": "V1.0-核前",
     "批准日期": "2026-11-02", "负责人": "林方案"},
    {"id": 3, "status": "已确认", "方案编号": "FA-002", "方案版本": "V2.0-更正",
     "批准日期": "2026-12-01", "负责人": "林方案"},
]


def test_v2_columns_are_single_fixed_set():
    assert rc.V2_COLUMNS == [
        "回执编号", "契约版本", "结论ID", "结论编号", "关联方案", "关联分类",
        "关联方案编号", "关联方案版本", "方案记录ID", "方案批准日期", "方案负责人",
        "版本证据", "核对状态", "备注",
    ]
    # 新旧契约表头不得混用。
    assert set(rc.LEGACY_COLUMNS).isdisjoint({"关联方案版本", "关联分类", "回执编号"})


@pytest.mark.parametrize("link,kind,rule,version", [
    ("FA-001@V1.0", rc.KIND_VERSIONED, "explicit_version", "V1.0"),
    ("FA-001/V1.0", rc.KIND_VERSIONED, "explicit_version", "V1.0"),
    ("FA-001", rc.KIND_VERSIONED, "unique_number", "V1.0"),
    ("FA-GHOST-9", rc.KIND_NUMBER_ONLY, "number_without_protocol", None),
    ("FA-002", rc.KIND_NUMBER_ONLY, "same_number_multiple_versions", None),
    ("FA-002@V1.0-核前", rc.KIND_VERSIONED, "explicit_version", "V1.0-核前"),
    ("FA-002@V9.9", rc.KIND_NUMBER_ONLY, "version_not_evidenced", None),
    ("", rc.KIND_NUMBER_ONLY, "empty_link", None),
])
def test_relation_classification(link, kind, rule, version):
    evidence = rc.resolve_relation({"关联方案": link}, PROTOCOLS)
    assert evidence.kind == kind
    assert evidence.rule == rule
    assert evidence.protocol_version == version


def test_build_csv_has_bom_fixed_header_and_escaping():
    rows = [
        rc.build_report_row(
            {"id": 1, "结论编号": "C1", "关联方案": "FA-001@V1.0", "附注": "=1+1"},
            rc.resolve_relation({"关联方案": "FA-001@V1.0"}, PROTOCOLS),
            receipt_id="RCPT-X",
        ),
        rc.build_report_row(
            {"id": 2, "结论编号": "C2", "关联方案": "FA-GHOST", "附注": "普通"},
            rc.resolve_relation({"关联方案": "FA-GHOST"}, PROTOCOLS),
            receipt_id="RCPT-X",
        ),
    ]
    csv_text = rc.build_csv(rc.V2_COLUMNS, rows, receipt_id="RCPT-X")
    assert csv_text.startswith("﻿")
    parsed = list(csv.reader(io.StringIO(csv_text.lstrip("﻿"))))
    assert parsed[0] == rc.V2_COLUMNS
    assert [r[3] for r in parsed[1:]] == ["C1", "C2"]
    # 危险公式字符沿用旧契约的单引号防护。
    assert parsed[1][rc.V2_COLUMNS.index("备注")] == "'=1+1"
    # 仅有编号行不给出任何版本列。
    c2 = parsed[2]
    assert c2[rc.V2_COLUMNS.index("关联分类")] == "仅有编号"
    assert c2[rc.V2_COLUMNS.index("关联方案版本")] == ""


def test_signature_roundtrip_and_tamper_detection():
    sig = rc.sign_receipt(secret="s", receipt_id="R1", content_hash="sha256:abc", issued_at="t")
    assert len(sig) == 64
    assert rc.verify_signature(secret="s", receipt_id="R1", content_hash="sha256:abc",
                               issued_at="t", signature=sig)
    assert not rc.verify_signature(secret="s", receipt_id="R1", content_hash="sha256:changed",
                                   issued_at="t", signature=sig)
    assert not rc.verify_signature(secret="other", receipt_id="R1", content_hash="sha256:abc",
                                   issued_at="t", signature=sig)


def test_relation_alias_normalization():
    assert rc.normalize_relation("有版本依据") == rc.KIND_VERSIONED
    assert rc.normalize_relation("number_only") == rc.KIND_NUMBER_ONLY
    assert rc.normalize_relation("仅有编号") == rc.KIND_NUMBER_ONLY
    assert rc.normalize_relation(None) == "all"
    assert rc.normalize_relation("whatever") == "all"


def test_report_store_receipt_and_idempotent_supplement(tmp_path):
    store = ReportStore(path=tmp_path / "r.sqlite3", secret="test-secret")
    assert store.get_contract_state()["active_version"] == "versioned"

    rid = store.next_receipt_id()
    assert rid.startswith("RCPT-")
    receipt = {
        "receipt_id": rid, "contract_id": rc.CONTRACT_ID, "contract_version": rc.CONTRACT_VERSION,
        "relation_filter": "all", "filters": {"结论编号": "C1"},
        "columns": rc.V2_COLUMNS, "rows": [{"结论编号": "C1"}], "csv_text": "csv",
        "content_hash": "sha256:x", "signature": "sig", "issued_at": "2026-12-04T00:00:00+00:00",
    }
    saved = store.insert_receipt(receipt)
    assert saved["receipt_id"] == rid
    assert store.get_receipt(rid)["csv_text"] == "csv"
    assert store.get_receipt("missing") is None

    # 同一旧结论编号反复回写只产生一条清单、一个待办。
    first, created = store.upsert_supplement(
        conclusion_no="CONC-OLD-1", link_raw="FA-GHOST", relation_kind=rc.KIND_NUMBER_ONLY,
        source="receipt", receipt_id=rid)
    assert created and first["todo"] is True and first["status"] == "待补证"
    for _ in range(5):
        again, created2 = store.upsert_supplement(
            conclusion_no="CONC-OLD-1", link_raw="FA-GHOST", relation_kind=rc.KIND_NUMBER_ONLY,
            source="legacy-manifest")
        assert created2 is False
    items = store.list_supplements()
    assert len([i for i in items if i["conclusion_no"] == "CONC-OLD-1"]) == 1
    assert items[0]["check_count"] == 6

    # 凭已签回执取得版本依据后，同一条目收敛为已核对、待办清零，版本不被空值覆盖。
    merged, _ = store.upsert_supplement(
        conclusion_no="CONC-OLD-1", relation_kind=rc.KIND_VERSIONED,
        protocol_no="FA-001", protocol_version="V1.0",
        evidence={"kind": "versioned", "protocol_version": "V1.0"},
        receipt_id=rid, receipt_signature="sig", source="signed-receipt")
    assert merged["status"] == "已核对" and merged["todo"] is False
    assert merged["protocol_version"] == "V1.0"

    # 契约回滚开关持久化。
    state = store.set_contract_state("legacy", reason="演练回滚")
    assert state["active_version"] == "legacy" and state["rolled_back"] is True
    reopened = ReportStore(path=tmp_path / "r.sqlite3", secret="test-secret")
    assert reopened.get_contract_state()["active_version"] == "legacy"
    assert reopened.get_receipt(rid)["signature"] == "sig"


def test_supplement_requires_conclusion_no(tmp_path):
    store = ReportStore(path=tmp_path / "r2.sqlite3")
    with pytest.raises(ValueError):
        store.upsert_supplement(conclusion_no="  ")


def test_concurrent_first_write_produces_single_todo(tmp_path):
    """多个进程/线程同时为同一个旧结论编号首次回写，UNIQUE + IMMEDIATE 锁只允许一条。"""
    from concurrent.futures import ThreadPoolExecutor

    store = ReportStore(path=tmp_path / "r3.sqlite3")

    def write(_i: int):
        item, created = store.upsert_supplement(
            conclusion_no="CONC-RACE-1", link_raw="FA-RACE",
            relation_kind=rc.KIND_NUMBER_ONLY, source="concurrent",
        )
        return created, item["id"]

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(write, range(24)))
    rows = store.list_supplements(conclusion_no="CONC-RACE-1")
    assert len(rows) == 1
    assert sum(1 for created, _ in outcomes if created) == 1
    assert rows[0]["todo"] is True
    assert rows[0]["check_count"] == 24

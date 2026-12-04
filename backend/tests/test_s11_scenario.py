"""S11 叙事级端到端验收：版本报表迁移、回执签发/断开/恢复、回滚与补证幂等。

本测试自启一个隔离的 uvicorn 子进程（随机端口 + 临时 SQLite），
只用标准库 urllib 驱动完整业务序列，不依赖外部服务。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    not (BACKEND_DIR / ".venv" / "bin" / "python").exists()
    and os.environ.get("S11_E2E") != "1",
    reason="需要后端虚拟环境运行 uvicorn 子进程",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ServerHarness:
    def __init__(self, db_path: Path, log_path: Path):
        self.db_path = db_path
        self.log_path = log_path
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None
        self._log = None

    def start(self) -> None:
        self._log = self.log_path.open("wb")
        env = {
            **os.environ,
            "WORKBENCH_DB": str(self.db_path),
            "REPORT_RECEIPT_SECRET": "pytest-s11-secret",
            "PYTHONUNBUFFERED": "1",
        }
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(BACKEND_DIR), env=env, stdout=self._log, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 40
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"uvicorn 提前退出，见 {self.log_path}")
            try:
                with urllib.request.urlopen(f"{self.base}/api/health", timeout=2) as resp:
                    if resp.status == 200:
                        return
            except (OSError, urllib.error.URLError):
                time.sleep(0.4)
        self.stop()
        raise RuntimeError(f"uvicorn 启动超时，见 {self.log_path}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        if self._log is not None:
            self._log.close()
        self.proc = None

    def restart(self) -> None:
        self.stop()
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.start()

    # ------------------------------------------------------------ HTTP
    def call(self, method: str, path: str, body=None, timeout: int = 20):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def json(self, method: str, path: str, body=None):
        status, headers, content = self.call(method, path, body)
        try:
            return status, headers, json.loads(content.decode("utf-8"))
        except json.JSONDecodeError:
            return status, headers, content.decode("utf-8", "replace")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("s11-e2e")
    harness = ServerHarness(tmp / "workbench.sqlite3", tmp / "server.log")
    harness.start()
    try:
        yield harness
    finally:
        harness.stop()


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def test_s11_versioned_report_rollback_receipt_and_supplement_flow(server: ServerHarness):
    h = server
    mark = f"S11T{int(time.time()) % 1000000}"
    q = f"{quote('结论编号')}={quote(f'{mark}-CONC')}"

    def create(module: str, values: dict) -> dict:
        st, _, data = h.json("POST", f"/api/{module}", {"values": values})
        _expect(st == 200 and data.get("ok"), f"create {module} failed: {st} {data}")
        return data["entry"]

    def action(module: str, eid: int, act: str) -> dict:
        st, _, data = h.json("POST", f"/api/{module}/{eid}/actions", {"action": act})
        _expect(st == 200 and data.get("ok"), f"action {act} failed: {st} {data}")
        return data["entry"]

    # 1) 场景数据：可证明版本 / 仅有编号 / 裸编号（随后发生同编号更正）。
    p1 = create("protocol", {"方案编号": f"{mark}-FA-001", "方案版本": "V1.0",
                             "适用范围": "S11 验收", "批准日期": "2026-11-01", "负责人": "林方案"})
    action("protocol", p1["id"], "批准方案")
    p2 = create("protocol", {"方案编号": f"{mark}-FA-002", "方案版本": "V1.0-核前",
                             "适用范围": "S11 验收", "批准日期": "2026-11-02", "负责人": "林方案"})
    action("protocol", p2["id"], "批准方案")
    c_ver = create("conclusion", {"结论编号": f"{mark}-CONC-VER",
                                   "关联方案": f"{mark}-FA-001@V1.0",
                                   "结论摘要": '有版本,"含逗号"', "负责人": "周结论",
                                   "附注": "=摘要公式"})
    c_only = create("conclusion", {"结论编号": f"{mark}-CONC-ONLY",
                                    "关联方案": f"{mark}-FA-GHOST", "结论摘要": "仅有编号"})
    c_bare = create("conclusion", {"结论编号": f"{mark}-CONC-BARE",
                                    "关联方案": f"{mark}-FA-002", "结论摘要": "裸编号"})

    # 2) 旧契约：表头、BOM、次序、转义、选中行完全保持。
    st, _, old_bytes = h.call("GET", f"/api/conclusion/export?{q}")
    _expect(st == 200, f"old export {st}")
    _expect(old_bytes[:3] == b"\xef\xbb\xbf", "旧 CSV 缺少 UTF-8 BOM")
    old_text = old_bytes.decode("utf-8-sig")
    old_rows = list(csv.reader(io.StringIO(old_text)))
    _expect(old_rows[0] == ["id", "结论编号", "关联方案", "结论摘要", "数据附件", "负责人", "附注", "status"],
            f"旧表头被改变：{old_rows[0]}")
    _expect(len(old_rows) - 1 == 3, f"旧下载选中行应为 3，实际 {len(old_rows) - 1}")
    old_by_no = {row[1]: row for row in old_rows[1:]}
    _expect(old_by_no[f"{mark}-CONC-VER"][3] == '有版本,"含逗号"', "旧 CSV 逗号/引号转义被破坏")
    _expect(old_by_no[f"{mark}-CONC-VER"][6] == "'=摘要公式", "旧 CSV 公式注入防护被破坏")

    # 3) 新契约：固定一套列、同一筛选同样 3 行、分类正确。
    expected_header = ["回执编号", "契约版本", "结论ID", "结论编号", "关联方案", "关联分类",
                       "关联方案编号", "关联方案版本", "方案记录ID", "方案批准日期", "方案负责人",
                       "版本证据", "核对状态", "备注"]
    st, new_headers, new_bytes = h.call("GET", f"/api/conclusion/report?{q}&relation=all")
    _expect(st == 200, f"new report {st}")
    new_rows = list(csv.reader(io.StringIO(new_bytes.decode("utf-8-sig"))))
    _expect(new_rows[0] == expected_header, f"新报表列集合不一致：{new_rows[0]}")
    _expect(len(new_rows) - 1 == 3, f"新下载选中行应为 3，实际 {len(new_rows) - 1}")
    new_by_no = {row[3]: row for row in new_rows[1:]}
    _expect(new_by_no[f"{mark}-CONC-VER"][5] == "有版本依据"
            and new_by_no[f"{mark}-CONC-VER"][7] == "V1.0", "显式版本未被证明")
    _expect(new_by_no[f"{mark}-CONC-BARE"][5] == "有版本依据"
            and new_by_no[f"{mark}-CONC-BARE"][7] == "V1.0-核前", "唯一编号版本未被证明")
    _expect(new_by_no[f"{mark}-CONC-ONLY"][5] == "仅有编号"
            and new_by_no[f"{mark}-CONC-ONLY"][7] == "", "仅有编号记录不应给出版本")
    rid_header = new_headers.get("X-Receipt-Id")
    _expect(bool(rid_header), "新版下载未签发回执号响应头")

    # 4) 分别导出两类结论。
    for relation, count, kind_cell in [("versioned", 2, "有版本依据"), ("number_only", 1, "仅有编号")]:
        st, _, subset = h.call("GET", f"/api/conclusion/report?{q}&relation={relation}")
        rows = list(csv.reader(io.StringIO(subset.decode("utf-8-sig"))))
        _expect(st == 200 and len(rows) - 1 == count, f"子集 {relation} 行数错误：{st}/{len(rows) - 1}")
        _expect(all(r[5] == kind_cell for r in rows[1:]), f"子集 {relation} 分类列不一致")
        if relation == "versioned":
            _expect(all(r[7] for r in rows[1:]), "有版本依据子集必须都给出可核对版本")
        else:
            _expect(all(r[7] == "" for r in rows[1:]), "仅有编号子集不得给出版本")

    # 5) 正式签发回执 R0（三条结论的全量快照）。
    st, _, data = h.json("POST", "/api/conclusion/reports",
                          {"filters": {"结论编号": f"{mark}-CONC"}, "relation": "all",
                           "operator": "方案负责人阿林"})
    _expect(st == 200 and data.get("ok"), f"签发回执失败：{st} {data}")
    r0 = data["receipt"]
    r0_id = r0["receipt_id"]
    _expect(r0["signature_valid"] is True and len(r0["signature"]) == 64, "回执签名缺失/无效")
    r0_hash = r0["content_hash"]
    bare_snapshot = next(r for r in r0["report"]["rows"] if r["结论编号"] == f"{mark}-CONC-BARE")
    _expect(bare_snapshot["关联方案版本"] == "V1.0-核前" and bare_snapshot["方案记录ID"] == p2["id"],
            "R0 快照中的裸编号关系不是签发当时的 V1.0-核前")

    # 6) 签发后断开回包：只读到响应头即关 socket，回执仍已持久化。
    sock = socket.create_connection(("127.0.0.1", h.port), timeout=5)
    try:
        sock.sendall(
            f"GET /api/conclusion/report?{q} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            "Connection: close\r\n\r\n".encode("utf-8")
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
    finally:
        sock.close()
    head_text = head.split(b"\r\n\r\n", 1)[0].decode("latin1", "replace")
    r2_id = None
    for line in head_text.split("\r\n"):
        if line.lower().startswith("x-receipt-id:"):
            r2_id = line.split(":", 1)[1].strip()
    _expect(bool(r2_id), f"断开的响应没有带回执号：{head_text[:200]}")

    # 7) 签发之后才发布同编号更正；此刻实时核对会变成同编号多版本（不可唯一证明）。
    p3 = create("protocol", {"方案编号": f"{mark}-FA-002", "方案版本": "V2.0-同编号更正",
                             "适用范围": "S11 验收-更正", "批准日期": "2026-12-01",
                             "负责人": "林方案", "附注": "后来的更正"})
    action("protocol", p3["id"], "批准方案")
    st, _, live = h.json("POST", "/api/conclusion/reports",
                          {"filters": {"结论编号": f"{mark}-CONC-BARE"}, "relation": "all"})
    _expect(st == 200, f"更正后实时报表失败：{st}")
    _expect(live["receipt"]["report"]["rows"][0]["关联分类"] == "仅有编号",
            "同编号多版本且未指版本时不应判为可证明")

    # 8) 回滚到旧版入口。
    st, _, rb = h.json("POST", "/api/report-contract/rollback", {"reason": "S11 验收回滚"})
    _expect(st == 200 and rb["contract"]["active_version"] == "legacy", f"回滚失败：{st} {rb}")
    st, _, state = h.json("GET", "/api/report-contract")
    _expect(state["active_version"] == "legacy" and state["rolled_back"] is True, "契约状态不是回滚态")

    # 旧入口在回滚期间继续按原契约服务。
    st, _, old2 = h.call("GET", f"/api/conclusion/export?{q}")
    _expect(st == 200 and old2[:3] == b"\xef\xbb\xbf"
            and old2.decode("utf-8-sig").split("\n")[0] == "id,结论编号,关联方案,结论摘要,数据附件,负责人,附注,status",
            "回滚期间旧 CSV 契约被破坏")

    # 新签发/新下载/旧接口的 v2 协商都应被拒绝（409），但不是 500。
    st, _, blocked = h.json("POST", "/api/conclusion/reports",
                              {"filters": {"结论编号": f"{mark}-CONC"}})
    _expect(st == 409 and blocked.get("error") == "contract_rolled_back",
            f"回滚后新签发应 409：{st} {blocked}")
    st, _, _ = h.call("GET", f"/api/conclusion/report?{q}")
    _expect(st == 409, f"回滚后新版下载应 409，实际 {st}")
    st, _, _ = h.call("GET", f"/api/conclusion/export?{q}&contract=v2")
    _expect(st == 409, f"回滚后 export?contract=v2 应 409，实际 {st}")

    # 9) 断线重进，凭原回执恢复：保留原报表与当时关系，不按后来更正重释。
    st, _, rec = h.json("GET", f"/api/conclusion/receipts/{r0_id}")
    _expect(st == 200 and rec["ok"], f"恢复 R0 失败：{st} {rec}")
    restored = rec["receipt"]
    _expect(restored["signature_valid"] is True, "恢复回执签名校验失败")
    _expect(restored["content_hash"] == r0_hash, "恢复的报表哈希与签发时不一致")
    restored_bare = next(r for r in restored["report"]["rows"]
                         if r["结论编号"] == f"{mark}-CONC-BARE")
    _expect(restored_bare["关联方案版本"] == "V1.0-核前"
            and restored_bare["方案记录ID"] == p2["id"],
            "恢复结果被后来的同编号更正重新解释")
    st, _, csv_rec = h.call("GET", f"/api/conclusion/receipts/{r0_id}/csv")
    rec_hash = hashlib.sha256(csv_rec.decode("utf-8").encode("utf-8")).hexdigest()
    _expect(st == 200 and rec_hash == r0_hash.removeprefix("sha256:"), "回执 CSV 恢复后字节不一致")
    _expect(csv_rec.decode("utf-8-sig").split("\n")[0] == ",".join(expected_header),
            "恢复的 CSV 表头不是新版固定列")

    # 断开时签发的回执同样可恢复；伪造/未签发回执不得交付。
    st, _, rec2 = h.json("GET", f"/api/conclusion/receipts/{r2_id}")
    _expect(st == 200 and rec2["receipt"]["signature_valid"], "断连回执无法恢复")
    st, _, fake = h.json("GET", "/api/conclusion/receipts/RCPT-20261204-NOPE0000")
    _expect(st == 404 and fake.get("error") == "receipt_not_found", f"伪造回执应 404：{st} {fake}")
    st, _, _ = h.call("GET", "/api/conclusion/receipts/RCPT-20261204-NOPE0000/csv")
    _expect(st == 404, "伪造回执 CSV 应 404")

    # 10) 核对结果回写补证清单（凭已签回执按原据办理）。
    st, _, vr = h.json("POST", f"/api/conclusion/receipts/{r0_id}/verify",
                        {"operator": "方案负责人阿林", "note": "按签发原据核对"})
    _expect(st == 200 and vr["ok"], f"回执核对回写失败：{st} {vr}")
    _expect(vr["processed"] == 3 and vr["verified_count"] == 2 and vr["todo_count"] == 1,
            f"回写统计错误：{vr.get('processed')}/{vr.get('verified_count')}/{vr.get('todo_count')}")

    # 11) 回滚阶段另一位继续办理一份旧清单；两条路径归到同一旧结论编号。
    st, _, wb = h.json("POST", "/api/conclusion/supplements/write-back", {"items": [
        {"conclusion_no": f"{mark}-CONC-ONLY", "link_raw": f"{mark}-FA-GHOST",
         "relation_kind": "仅有编号", "source": "legacy-manifest", "operator": "旧脚本值班员"},
        {"conclusion_no": f"{mark}-CONC-BARE", "link_raw": f"{mark}-FA-002",
         "source": "legacy-manifest", "operator": "旧脚本值班员"},
    ]})
    _expect(st == 200 and wb["ok"], f"旧清单回写失败：{st} {wb}")

    # 并发重复办理同一条仅有编号结论，只能产生一个待办。
    def dup(_i: int):
        return h.json("POST", "/api/conclusion/supplements/write-back",
                       {"items": [{"conclusion_no": f"{mark}-CONC-ONLY",
                                   "link_raw": f"{mark}-FA-GHOST",
                                   "source": "legacy-manifest-concurrent"}]})
    with ThreadPoolExecutor(max_workers=8) as pool:
        concurrent = list(pool.map(dup, range(8)))
    _expect(all(s == 200 for s, _, _ in concurrent), "并发回写存在非 200")

    st, _, sl = h.json("GET", "/api/conclusion/supplements?size=200")
    mine = [it for it in sl["items"] if it["conclusion_no"].startswith(mark)]
    _expect(len(mine) == 3, f"每个旧结论编号应只有一条清单，实际 {len(mine)}：{[(i['conclusion_no']) for i in mine]}")
    only = [it for it in mine if it["conclusion_no"] == f"{mark}-CONC-ONLY"]
    _expect(len(only) == 1 and only[0]["todo"] is True and only[0]["status"] == "待补证",
            f"仅有编号结论应恰好一个待办：{only}")
    bare = [it for it in mine if it["conclusion_no"] == f"{mark}-CONC-BARE"]
    _expect(len(bare) == 1 and bare[0]["protocol_version"] == "V1.0-核前"
            and bare[0]["receipt_id"] == r0_id, f"裸编号条目应保留回执原据：{bare}")
    _expect(sum(1 for it in mine if it["todo"]) == 1, "场景内应只有一个开放待办")

    # 通用资源路径也能读到同一份补证清单。
    st, _, gen = h.json("GET", "/api/supplement?size=200")
    _expect(st == 200 and any(i["结论编号"] == f"{mark}-CONC-ONLY" for i in gen["items"]),
            "通用 /api/supplement 未读到补证清单")
    st, _, gexp = h.call("GET", "/api/supplement/export")
    _expect(st == 200 and gexp.decode("utf-8-sig").split("\n")[0].startswith("id,补证编号,结论编号"),
            "补证清单通用导出表头异常")

    # 兼容别名路径：顶层回执恢复、/download、结论级单数清单、方案模块下清单。
    st, _, top_rec = h.json("GET", f"/api/receipts/{r0_id}")
    _expect(st == 200 and top_rec["receipt"]["receipt_id"] == r0_id, "顶层 /api/receipts 恢复别名失败")
    st, _, dl_alias = h.call("GET", f"/api/conclusion/reports/{r0_id}/download")
    _expect(st == 200 and dl_alias[:3] == b"\xef\xbb\xbf", "/reports/{id}/download 别名失败")
    st, _, sing_sup = h.json("GET", "/api/conclusion/supplement")
    _expect(st == 200 and sing_sup["total"] >= 3, "结论级 /conclusion/supplement 别名失败")
    st, _, proto_sup = h.json("GET", "/api/protocol/supplements")
    _expect(st == 200 and proto_sup["total"] >= 3, "/protocol/supplements 别名失败")

    # 回写不改变已签发回执快照。
    st, _, rec_after = h.json("GET", f"/api/conclusion/receipts/{r0_id}")
    _expect(rec_after["receipt"]["content_hash"] == r0_hash, "回写后回执快照被改变")

    # 12) 进程重启（模拟部署/断线重进的持久化边界）后，原回执仍可恢复且内容不变。
    h.restart()
    st, _, rec_restart = h.json("GET", f"/api/conclusion/receipts/{r0_id}")
    _expect(st == 200 and rec_restart["receipt"]["content_hash"] == r0_hash
            and rec_restart["receipt"]["signature_valid"] is True,
            "重启后回执无法按原据恢复")
    st, _, state_after_restart = h.json("GET", "/api/report-contract")
    _expect(state_after_restart["active_version"] == "legacy", "重启后回滚状态丢失")
    st, _, old_after = h.call("GET", f"/api/conclusion/export?{q}")
    _expect(st == 200 and old_after[:3] == b"\xef\xbb\xbf", "重启后旧接口不可用")

    # 补证办理闭环：标记已补证后待办清零。
    only_id = only[0]["id"]
    st, _, resolved = h.json("POST", f"/api/conclusion/supplements/{only_id}/resolve",
                              {"status": "已补证", "note": "已回结论页补传版本依据"})
    _expect(st == 200 and resolved["item"]["status"] == "已补证"
            and resolved["item"]["todo"] is False, f"补证办理失败：{st} {resolved}")

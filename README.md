# 实验记录协作台

实验室人员协同管理实验方案、试剂配制批次和观测记录，按项目归属核对实验结论。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 实验项目 | `project` | 实验项目 | 项目名称、立项日期、研究目标 |
| 实验方案 | `protocol` | 实验方案 | 方案编号、方案版本、适用范围 |
| 试剂配制 | `reagent` | 试剂配制 | 试剂名称、配制日期、批次编号 |
| 样本登记 | `sample` | 样本 | 样本编号、样本类型、采集日期 |
| 观测记录 | `observation` | 观测记录 | 观测时间、观测指标、测量数值 |
| 仪器校准 | `instrument` | 仪器校准 | 仪器名称、校准日期、校准结果 |
| 实验结论 | `conclusion` | 实验结论 | 结论编号、关联方案、结论摘要 |
| 偏差记录 | `deviation` | 偏差记录 | 偏差描述、发现时间、影响评估 |
| 温控日志 | `temperature` | 温控日志 | 记录时间、设定温度、实际温度 |
| 耗材领用 | `consumable` | 耗材领用 | 耗材名称、领用数量、领用日期 |
| 标本制作 | `specimen` | 标本制作 | 标本编号、来源样本、制作方法 |
| 培养监测 | `culture` | 培养监测 | 培养基批号、接种日期、生长状态 |
| 灭菌记录 | `sterilization` | 灭菌记录 | 灭菌方法、灭菌温度、持续时间 |
| 溶液标定 | `solution` | 溶液标定 | 溶液名称、标定日期、标定浓度 |
| 检测方法 | `method` | 检测方法 | 方法编号、方法来源、适用范围 |
| 方法验证 | `validation` | 方法验证 | 验证方法、验证参数、回收率值 |
| 废液处理 | `waste` | 废液处理 | 废液类型、产生日期、处理方式 |
| 安全巡检 | `safety` | 安全巡检 | 巡检日期、巡检区域、隐患描述 |
| 标准物质 | `reference` | 标准物质 | 物质名称、证书编号、定值日期 |
| 同行评审 | `review` | 同行评审 | 评审编号、评审意见、评审日期 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 实验结论：带版本的报表契约（S11 迁移）

实验结论的 CSV 下载已迁移到带版本的报表契约，旧清单契约保持不变、可并行使用：

- **旧契约（原封不动）**：`GET /api/conclusion/export`
  仍返回 BOM + 原表头 `id,结论编号,关联方案,结论摘要,数据附件,负责人,附注,status`，
  列次序、CSV  quoting 与 `= + - @` 前补 `'` 的转义规则不变，旧脚本可直接读取。
  也可用 `?contract=v2` 显式协商到新契约（默认永远是旧契约）。
- **新契约 `conclusion-report/v2`**：`GET /api/conclusion/report`
  （或 `POST /api/conclusion/reports` 用 JSON 签发）。新报表只有一套固定 14 列
  （`回执编号,契约版本,结论ID,结论编号,关联方案,关联分类,关联方案编号,关联方案版本,
  方案记录ID,方案批准日期,方案负责人,版本证据,核对状态,备注`），所有行同构：
  - `有版本依据`：关联能在方案库定位到唯一方案记录与版本，输出可核对的
    `关联方案编号/关联方案版本/方案记录ID` 等证据；
  - `仅有编号`：只有旧编号、无法证明被采用版本，版本列留空，进入补证清单待办。
  - 筛选参数与旧导出完全一致（`结论编号` 等 LIST_FIELDS 子串过滤、`keyword`、`status`），
    另支持 `relation=all|versioned|number_only`（兼容 `basis/scope` 与中文取值）分别导出两类。
- **核对回执**：每次新版签发都会生成 `RCPT-YYYYMMDD-XXXXXXXX` 回执，
  把报表列、行快照、CSV 全文、内容哈希与 HMAC-SHA256 签名持久化到 SQLite。
  - 恢复：`GET /api/conclusion/receipts/{receipt_id}`（别名 `/api/conclusion/reports/{id}`、
    `/api/receipts/{id}`），返回的是**签发当时的不可变快照**，不会按之后发布的
    同编号更正重新解释；
  - 原报表 CSV：`GET /api/conclusion/receipts/{receipt_id}/csv`（含 `/download` 别名）；
  - 未知/未签发回执返回 404 `receipt_not_found`，不会伪造交付。
- **回滚开关**：`GET /api/report-contract` 查看状态；`POST /api/report-contract/rollback`
  （或 `activate`，另有 `/conclusion/report-contract/...`、`/admin/report-contract/...` 别名）
  切换 `active_version=legacy|versioned`，状态持久化。回滚到旧入口后，
  新报表签发/下载返回 409 `contract_rolled_back`，旧 CSV 照常服务；
  已签回执的恢复、下载与核对回写在回滚期间始终可用。
- **实验方案补证清单**：`POST /api/conclusion/receipts/{id}/verify` 凭回执快照把核对结果
  回写；`POST /api/conclusion/supplements/write-back` 供旧清单办理路径回写；
  `GET /api/conclusion/supplements` 查看；`POST /api/conclusion/supplements/{id}/resolve`
  标记已补证。清单以**旧结论编号**为唯一键幂等 upsert（SQLite 唯一约束 + 立即事务），
  重复/并发办理只产生一条记录、一个待办。同一份清单也可经通用资源接口
  `GET /api/supplement`（及 `/api/supplement/export`）读取。
- 前端在「实验结论」工作台内嵌「版本报表与核对回执」面板
  （`frontend/src/views/ConclusionReportPanel.vue`），支持按当前筛选签发/恢复回执、
  预览快照、回写补证与办理待办。
- 验收测试：`cd backend && .venv/bin/python -m pytest tests/ -q`
  （`tests/test_report_contract.py` 为契约/存储单元测试，
  `tests/test_s11_scenario.py` 自启隔离 uvicorn 子进程跑完整叙事序列，含断开回包、
  同编号更正、回滚、回执恢复、重启持久化与并发幂等）。

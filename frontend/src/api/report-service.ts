/**
 * 实验结论「带版本报表契约」前端封装：
 * 新版报表签发、核对回执恢复、回滚开关与实验方案补证清单回写。
 * 旧版 CSV 下载仍走 backend-service 的 downloadEntries（/api/conclusion/export）。
 */
import { request } from './client'

export type RelationScope = 'all' | 'versioned' | 'number_only'

export interface ContractState {
  ok?: boolean
  contract_id: string
  contract_version: string
  active_version: 'versioned' | 'legacy'
  rolled_back: boolean
  legacy_entry: string
  versioned_entry: string
  updated_at: string | null
  updated_by: string | null
  reason: string | null
}

export interface ReportRow {
  [column: string]: string | number | boolean | null | undefined
}

export interface ReportReceipt {
  receipt_id: string
  receipt_no: string
  contract_id: string
  contract_version: string
  relation_filter: string
  filters: Record<string, string>
  columns: string[]
  rows: ReportRow[]
  csv_text: string
  content_hash: string
  signature: string
  issued_at: string
  operator: string | null
  signature_algorithm?: string
  signature_valid?: boolean
  report?: {
    contract_id: string
    contract_version: string
    columns: string[]
    row_count: number
    relation_filter: string
    kind_counts: { versioned: number; number_only: number }
    rows: ReportRow[]
    csv: string
    content_hash: string
  }
  download_url?: string
  recovery_url?: string
}

export interface SupplementItem {
  id: number
  conclusion_no: string
  conclusion_id: number | null
  conclusion_summary: string
  link_raw: string
  relation_kind: 'versioned' | 'number_only' | string
  protocol_no: string | null
  protocol_version: string | null
  evidence: Record<string, unknown>
  receipt_id: string | null
  receipt_signature: string | null
  source: string
  status: string
  todo: boolean
  check_count: number
  note: string | null
  created_at: string
  updated_at: string
}

export interface VerifyResult {
  ok: boolean
  message: string
  receipt_id: string
  signature_valid: boolean
  processed: number
  created: number
  verified_count: number
  todo_count: number
  results: Array<{
    conclusion_no: string
    relation_kind: string
    protocol_version: string | null
    status: string
    todo: boolean
    created: boolean
    supplement_id: number
  }>
  checklist: SupplementItem[]
  open_todo_count: number
}

async function readJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(path, init)
  const payload = await response.json().catch(() => null)
  if (!response.ok) {
    const message = payload?.message ?? `接口返回 ${response.status}`
    const error = new Error(message) as Error & { status?: number; payload?: unknown }
    error.status = response.status
    error.payload = payload
    throw error
  }
  return payload as T
}

function buildQuery(filters: Record<string, string>, scope: RelationScope): string {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(filters)) {
    if (value && value.trim()) query.set(key, value.trim())
  }
  if (scope !== 'all') query.set('relation', scope)
  const text = query.toString()
  return text ? `?${text}` : ''
}

export function getContractState(): Promise<ContractState> {
  return readJson<ContractState>('/api/report-contract')
}

export function rollbackContract(reason?: string): Promise<{ ok: boolean; message: string; contract: ContractState }> {
  return readJson(`/api/report-contract/rollback`, {
    method: 'POST',
    body: JSON.stringify({ reason: reason ?? '工作台手动回滚到旧版入口' }),
  })
}

export function activateContract(): Promise<{ ok: boolean; message: string; contract: ContractState }> {
  return readJson('/api/report-contract/activate', { method: 'POST', body: JSON.stringify({}) })
}

export function issueConclusionReport(
  filters: Record<string, string>,
  scope: RelationScope,
  operator?: string,
): Promise<{ ok: boolean; receipt: ReportReceipt }> {
  return readJson('/api/conclusion/reports', {
    method: 'POST',
    body: JSON.stringify({ filters, relation: scope, operator: operator ?? '实验方案负责人' }),
  })
}

export function recoverConclusionReceipt(receiptId: string): Promise<{ ok: boolean; receipt: ReportReceipt }> {
  return readJson(`/api/conclusion/receipts/${encodeURIComponent(receiptId.trim())}`)
}

export function verifyConclusionReceipt(
  receiptId: string,
  operator?: string,
): Promise<VerifyResult> {
  return readJson(`/api/conclusion/receipts/${encodeURIComponent(receiptId.trim())}/verify`, {
    method: 'POST',
    body: JSON.stringify({ operator: operator ?? '实验方案负责人' }),
  })
}

export function listSupplements(): Promise<{ ok: boolean; items: SupplementItem[]; total: number; open_todo_count: number }> {
  return readJson('/api/conclusion/supplements')
}

export function resolveSupplement(
  id: number,
  status: '已补证' | '已核对' = '已补证',
  note?: string,
): Promise<{ ok: boolean; message: string; item: SupplementItem }> {
  return readJson(`/api/conclusion/supplements/${id}/resolve`, {
    method: 'POST',
    body: JSON.stringify({ status, note: note ?? '' }),
  })
}

async function downloadBlob(path: string, filename: string): Promise<void> {
  const response = await request(path)
  if (!response.ok) {
    let message = `报表下载失败（${response.status}）`
    try {
      const payload = await response.json()
      message = payload?.message ?? message
    } catch {
      /* 非 JSON 错误体 */
    }
    throw new Error(message)
  }
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export function downloadVersionedReportCsv(filters: Record<string, string>, scope: RelationScope): Promise<void> {
  return downloadBlob(`/api/conclusion/report${buildQuery(filters, scope)}`, 'conclusion-report-v2.csv')
}

export function downloadReceiptCsv(receiptId: string): Promise<void> {
  return downloadBlob(
    `/api/conclusion/receipts/${encodeURIComponent(receiptId.trim())}/csv`,
    `conclusion-report-${receiptId.trim()}.csv`,
  )
}

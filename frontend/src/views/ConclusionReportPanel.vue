<template>
  <section class="rp-panel" data-testid="conclusion-report-panel">
    <header class="rp-head">
      <div>
        <h3>带版本报表契约 · 核对回执与补证清单</h3>
        <p class="rp-sub">
          新版报表固定一套列，区分「有版本依据」与「仅有编号」；签发的回执带签名并快照当时关系，
          回滚旧入口后仍可凭回执编号恢复原报表。上方「导出实验结论清单」仍走旧 CSV 原契约。
        </p>
      </div>
      <div class="rp-contract" :data-active="contract?.active_version ?? 'unknown'">
        <span class="rp-badge" data-testid="contract-badge">
          {{ contract?.rolled_back ? '已回滚 · 旧版入口' : '新版入口在线 · v2' }}
        </span>
        <button
          v-if="!contract?.rolled_back"
          class="btn"
          type="button"
          data-testid="rollback-contract"
          :disabled="contractBusy"
          @click="rollback"
        >
          回滚到旧版入口
        </button>
        <button
          v-else
          class="btn primary"
          type="button"
          data-testid="activate-contract"
          :disabled="contractBusy"
          @click="activate"
        >
          重新启用新版
        </button>
      </div>
    </header>

    <div class="rp-actions">
      <label class="rp-field">
        <span>关联范围</span>
        <select v-model="scope" data-testid="report-scope">
          <option value="all">全部结论（同筛选）</option>
          <option value="versioned">仅「有版本依据」</option>
          <option value="number_only">仅「仅有编号」</option>
        </select>
      </label>
      <button class="btn primary" type="button" data-testid="issue-receipt" :disabled="busy" @click="issue">
        {{ busy ? '签发中…' : '签发新版核对回执' }}
      </button>
      <button class="btn" type="button" data-testid="download-new-csv" :disabled="busy" @click="downloadLive">
        下载新版 CSV
      </button>
      <span class="rp-divider" />
      <input
        v-model="recoveryId"
        class="rp-input"
        data-testid="recover-input"
        placeholder="输入回执编号，如 RCPT-20261204-ABCD1234"
        @keyup.enter="recover"
      />
      <button class="btn" type="button" data-testid="recover-receipt" :disabled="busy" @click="recover">
        凭回执恢复
      </button>
    </div>

    <p v-if="errorMessage" class="error-text rp-error" data-testid="report-error">{{ errorMessage }}</p>
    <p v-if="successMessage" class="rp-ok" data-testid="report-success">{{ successMessage }}</p>

    <article v-if="receipt" class="rp-receipt" data-testid="receipt-card">
      <div class="rp-receipt-head">
        <div>
          <strong>核对回执 {{ receipt.receipt_id }}</strong>
          <span class="rp-meta">签发于 {{ formatTime(receipt.issued_at) }}</span>
          <span class="rp-meta">签名 {{ receipt.signature_algorithm ?? 'HMAC-SHA256' }}</span>
          <span class="rp-sign" :class="receipt.signature_valid === false ? 'bad' : 'good'" data-testid="signature-state">
            {{ receipt.signature_valid === false ? '签名校验失败' : '签名有效' }}
          </span>
        </div>
        <div class="rp-receipt-btns">
          <button class="btn" type="button" data-testid="download-receipt-csv" @click="downloadReceipt">
            下载回执原报表 CSV
          </button>
          <button class="btn primary" type="button" data-testid="verify-receipt" :disabled="busy" @click="verify">
            核对并回写补证清单
          </button>
        </div>
      </div>
      <p class="rp-hash">内容指纹：{{ receipt.content_hash }}</p>
      <div class="table-scroll rp-table-scroll">
        <table class="data-table rp-table">
          <thead>
            <tr>
              <th v-for="column in receipt.columns" :key="column">{{ column }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, index) in previewRows" :key="index" :data-testid="`receipt-row-${index}`">
              <td v-for="column in receipt.columns" :key="column">{{ display(row[column]) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p class="rp-meta">
        报表 {{ receipt.report?.row_count ?? receipt.rows.length }} 行；
        有版本依据 {{ receipt.report?.kind_counts.versioned ?? 0 }} 行，
        仅有编号 {{ receipt.report?.kind_counts.number_only ?? 0 }} 行。
        恢复始终读取签发快照，不按后来的同编号更正重新解释。
      </p>
    </article>

    <section class="rp-supplements" data-testid="supplement-panel">
      <div class="rp-supp-head">
        <h4>实验方案补证清单</h4>
        <div>
          <span class="rp-meta">开放待办 {{ openTodoCount }} 个</span>
          <button class="btn ghost" type="button" data-testid="refresh-supplements" @click="loadSupplements">
            刷新清单
          </button>
        </div>
      </div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>旧结论编号</th>
              <th>关联方案原文</th>
              <th>关联分类</th>
              <th>可核对方案版本</th>
              <th>状态</th>
              <th>回执</th>
              <th>办理</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in supplements" :key="item.id" :data-testid="`supplement-row-${item.id}`">
              <td>{{ item.conclusion_no }}</td>
              <td>{{ item.link_raw || '—' }}</td>
              <td>
                <span :class="item.relation_kind === 'versioned' ? 'rp-tag ok' : 'rp-tag warn'">
                  {{ item.relation_kind === 'versioned' ? '有版本依据' : '仅有编号' }}
                </span>
              </td>
              <td>{{ item.protocol_version ? `${item.protocol_no ?? ''} ${item.protocol_version}`.trim() : '—' }}</td>
              <td>{{ item.status }}<span v-if="item.todo" class="rp-todo-dot">待办</span></td>
              <td class="rp-mono">{{ item.receipt_id ?? '旧清单' }}</td>
              <td>
                <button
                  v-if="item.todo"
                  class="link"
                  type="button"
                  :data-testid="`resolve-${item.id}`"
                  @click="resolve(item)"
                >
                  已回结论页补证，标记已补证
                </button>
                <span v-else class="rp-meta">已办结</span>
              </td>
            </tr>
            <tr v-if="!supplements.length">
              <td colspan="7" class="empty-state">暂无补证记录；签发回执并核对后，结果会按旧结论编号回写到这里。</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  activateContract,
  downloadReceiptCsv,
  downloadVersionedReportCsv,
  getContractState,
  listSupplements,
  issueConclusionReport,
  recoverConclusionReceipt,
  resolveSupplement,
  rollbackContract,
  verifyConclusionReceipt,
  type ContractState,
  type RelationScope,
  type ReportReceipt,
  type SupplementItem,
} from '@/api/report-service'

const props = defineProps<{ filters: Record<string, string> }>()

const contract = ref<ContractState | null>(null)
const scope = ref<RelationScope>('all')
const receipt = ref<ReportReceipt | null>(null)
const recoveryId = ref('')
const supplements = ref<SupplementItem[]>([])
const busy = ref(false)
const contractBusy = ref(false)
const errorMessage = ref('')
const successMessage = ref('')

const openTodoCount = computed(() => supplements.value.filter((item) => item.todo).length)
const previewRows = computed(() => receipt.value?.report?.rows ?? receipt.value?.rows ?? [])

function display(value: unknown): string | number {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return value as string | number
}

function formatTime(value: string | null | undefined): string {
  if (!value) return '—'
  return value.replace('T', ' ').replace(/\+00:00$/, ' UTC')
}

function showError(error: unknown, fallback: string): void {
  errorMessage.value = error instanceof Error ? error.message : fallback
  successMessage.value = ''
}

async function loadContract(): Promise<void> {
  try {
    contract.value = await getContractState()
  } catch (error) {
    showError(error, '契约状态读取失败')
  }
}

async function loadSupplements(): Promise<void> {
  try {
    const result = await listSupplements()
    supplements.value = result.items
  } catch (error) {
    showError(error, '补证清单读取失败')
  }
}

async function rollback(): Promise<void> {
  contractBusy.value = true
  errorMessage.value = ''
  try {
    const result = await rollbackContract()
    contract.value = result.contract
    successMessage.value = result.message
  } catch (error) {
    showError(error, '回滚失败')
  } finally {
    contractBusy.value = false
  }
}

async function activate(): Promise<void> {
  contractBusy.value = true
  errorMessage.value = ''
  try {
    const result = await activateContract()
    contract.value = result.contract
    successMessage.value = result.message
  } catch (error) {
    showError(error, '启用新版失败')
  } finally {
    contractBusy.value = false
  }
}

async function issue(): Promise<void> {
  busy.value = true
  errorMessage.value = ''
  successMessage.value = ''
  try {
    const result = await issueConclusionReport(props.filters, scope.value)
    receipt.value = result.receipt
    recoveryId.value = result.receipt.receipt_id
    successMessage.value = `回执 ${result.receipt.receipt_id} 已签发并持久化，可凭编号恢复`
  } catch (error) {
    showError(error, '新版回执签发失败')
  } finally {
    busy.value = false
  }
}

async function downloadLive(): Promise<void> {
  busy.value = true
  errorMessage.value = ''
  try {
    await downloadVersionedReportCsv(props.filters, scope.value)
  } catch (error) {
    showError(error, '新版 CSV 下载失败')
  } finally {
    busy.value = false
  }
}

async function recover(): Promise<void> {
  const id = recoveryId.value.trim()
  if (!id) {
    errorMessage.value = '请先填写回执编号'
    return
  }
  busy.value = true
  errorMessage.value = ''
  successMessage.value = ''
  try {
    const result = await recoverConclusionReceipt(id)
    receipt.value = result.receipt
    successMessage.value = `已按原回执恢复 ${result.receipt.receipt_id} 的签发快照（签名校验 ${result.receipt.signature_valid ? '通过' : '失败'}）`
  } catch (error) {
    showError(error, '回执恢复失败：未签发或编号不存在的请求不能交付报表')
  } finally {
    busy.value = false
  }
}

async function downloadReceipt(): Promise<void> {
  if (!receipt.value) return
  try {
    await downloadReceiptCsv(receipt.value.receipt_id)
  } catch (error) {
    showError(error, '回执 CSV 下载失败')
  }
}

async function verify(): Promise<void> {
  if (!receipt.value) return
  busy.value = true
  errorMessage.value = ''
  try {
    const result = await verifyConclusionReceipt(receipt.value.receipt_id)
    successMessage.value = result.message + `；待办 ${result.todo_count} 个`
    supplements.value = result.checklist
  } catch (error) {
    showError(error, '核对结果回写失败')
  } finally {
    busy.value = false
  }
}

async function resolve(item: SupplementItem): Promise<void> {
  errorMessage.value = ''
  try {
    const result = await resolveSupplement(item.id, '已补证', '负责人已回结论页补齐版本依据')
    const index = supplements.value.findIndex((entry) => entry.id === item.id)
    if (index >= 0) supplements.value[index] = result.item
    successMessage.value = result.message
  } catch (error) {
    showError(error, '补证办理失败')
  }
}

onMounted(() => {
  void loadContract()
  void loadSupplements()
})
</script>

<style scoped>
.rp-panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  margin: 0 0 16px;
}
.rp-head {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  align-items: flex-start;
  flex-wrap: wrap;
}
.rp-head h3 {
  margin: 0 0 4px;
  font-size: 17px;
}
.rp-sub {
  margin: 0;
  color: var(--muted);
  font-size: 12.5px;
  line-height: 1.6;
  max-width: 760px;
}
.rp-contract {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.rp-badge {
  font-size: 12px;
  padding: 5px 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: #e6ede7;
  color: #344e40;
  white-space: nowrap;
}
.rp-contract[data-active='legacy'] .rp-badge {
  background: #fdf3ec;
  border-color: #e7c3a5;
  color: #9a4a12;
}
.rp-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: flex-end;
  margin: 14px 0 8px;
}
.rp-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
}
.rp-field select,
.rp-input {
  font: inherit;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 8px 10px;
  background: #fff;
  min-height: 40px;
}
.rp-input {
  min-width: 280px;
  flex: 1 1 260px;
}
.rp-divider {
  width: 1px;
  align-self: stretch;
  background: var(--border);
  margin: 0 2px;
}
.rp-error {
  margin: 6px 0;
}
.rp-ok {
  margin: 6px 0;
  color: #175849;
  font-size: 13px;
}
.rp-receipt {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  margin: 12px 0;
  background: #fafcfb;
}
.rp-receipt-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.rp-receipt-btns {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.rp-meta {
  color: var(--muted);
  font-size: 12px;
  margin-left: 10px;
}
.rp-hash {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11.5px;
  color: var(--muted);
  word-break: break-all;
  margin: 8px 0;
}
.rp-sign {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 999px;
  margin-left: 8px;
}
.rp-sign.good {
  background: #e3f2e8;
  color: #176b3a;
}
.rp-sign.bad {
  background: #fdecea;
  color: #b42318;
}
.rp-table-scroll {
  max-height: 340px;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: #fff;
  margin: 8px 0;
}
.rp-table {
  min-width: 1200px;
}
.rp-table th,
.rp-table td {
  white-space: nowrap;
  font-size: 12px;
}
.rp-supplements {
  margin-top: 14px;
}
.rp-supp-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
}
.rp-supp-head h4 {
  margin: 0;
  font-size: 15px;
}
.rp-tag {
  display: inline-block;
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 999px;
}
.rp-tag.ok {
  background: #e3f2e8;
  color: #176b3a;
}
.rp-tag.warn {
  background: #fdf3ec;
  color: #9a4a12;
}
.rp-todo-dot {
  margin-left: 6px;
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  background: #b42318;
  color: #fff;
}
.rp-mono {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11.5px;
}
</style>

<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" :required="meta.fields.slice(0, 3).includes(field)" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>

    <div v-if="reviewDetail" class="modal-backdrop" data-testid="review-modal" @click.self="reviewDetail = null">
      <div class="modal review-modal">
        <h3>证书链确认详情 · {{ reviewDetail['验证编号'] }}</h3>
        <dl class="review-grid">
          <template v-for="(value, key) in reviewDetail" :key="String(key)">
            <dt v-if="key !== 'ok' && key !== 'message'">{{ key }}</dt>
            <dd v-if="key !== 'ok' && key !== 'message'">{{ formatDetail(value) }}</dd>
          </template>
        </dl>
        <div class="page-actions">
          <button class="btn primary" type="button" @click="reviewDetail = null">关闭</button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  chainReview,
  confirmReceipt,
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  registerLatePacket,
  retryRecheck,
  runAction as applyAction,
  submitRecheck,
} from '@/api/backend-service'
import type { ActionResult, EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const reviewDetail = ref<Record<string, unknown> | null>(null)
// 在线验证补核专用动作不走通用资源路由，改调补核接口。
const OCSP_RECHECK_ACTIONS = ['提交补核', '中断补核重试', '回执确认', '登记旧轮回包', '查补链复核']
const stats = computed(() => {
  const pendingLike = meta.key === 'ocsp'
    ? rows.value.filter((row) => ['待补链', '核验中', '待确认'].includes(String(row.status))).length
    : rows.value.filter((row) => row.status === meta.statuses[1]).length
  return [
    { label: meta.metrics[0], value: total.value },
    { label: meta.metrics[1], value: pendingLike },
    {
      label: meta.metrics[2],
      value: rows.value.filter((row) => String(row.status) === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1])).length,
    },
  ]
})
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

function formatDetail(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

async function runOcspAction(action: string, row: EntryRow): Promise<ActionResult> {
  const id = Number(row.id)
  if (action === '提交补核') {
    const chainCode = window.prompt('指定采用的已批准完整链编号（留空则优先使用已取证链，如 K1）：', String(row['指定链'] ?? ''))
    if (chainCode === null) return { ok: true, message: '已取消补核' }
    const interrupt = window.confirm('是否模拟补核回包中断？（确定=中断演练，取消=正常补核）')
    return await submitRecheck(id, chainCode.trim(), interrupt)
  }
  if (action === '中断补核重试') return await retryRecheck(id)
  if (action === '回执确认') return await confirmReceipt(id)
  if (action === '登记旧轮回包') {
    const roundText = window.prompt('迟到回包实际发起的旧轮轮次：', '1')
    if (roundText === null) return { ok: true, message: '已取消登记' }
    const roundNo = Number(roundText)
    if (!Number.isInteger(roundNo) || roundNo < 1) throw new Error('轮次必须为正整数')
    return await registerLatePacket(id, roundNo, false, '值班员补登记的旧轮迟到回包，可查但不生效')
  }
  if (action === '查补链复核') {
    reviewDetail.value = await chainReview(id)
    return { ok: true, message: '证书链确认详情已打开' }
  }
  throw new Error(`未识别的在线验证动作：${action}`)
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const result = meta.key === 'ocsp' && OCSP_RECHECK_ACTIONS.includes(action)
      ? await runOcspAction(action, row)
      : await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    if (action !== '查补链复核') await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>

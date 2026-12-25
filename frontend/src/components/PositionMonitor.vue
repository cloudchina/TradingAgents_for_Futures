<template>
  <div class="monitor-panel">
    <el-alert type="info" :closable="false" show-icon class="mode-alert">
      <template #title>
        {{ mode.notice || '当前为提醒/指令模式，不会真实下单。' }}
        <span class="mode-extra">
          默认动作：{{ actionModeLabel(mode.default_action_mode) }} ·
          默认反手：{{ reverseModeLabel(mode.default_reverse_mode) }} ·
          交易时段每 {{ mode.interval_minutes }} 分钟轮询（{{ mode.session_windows || '09:00-15:00,21:00-02:30' }}）
        </span>
      </template>
    </el-alert>

    <div class="monitor-toolbar">
      <div class="toolbar-left">
        <span class="monitor-count">我的盯盘 {{ items.length }} 项</span>
        <span class="muted">证伪判定只使用假设周期的已收盘 K 线；另一周期仅作辅助</span>
      </div>
      <div class="toolbar-right">
        <el-button :loading="loading" @click="loadItems">
          <el-icon><Refresh /></el-icon> 刷新
        </el-button>
        <el-button type="primary" @click="openCreate">
          <el-icon><Plus /></el-icon> 新建盯盘
        </el-button>
      </div>
    </div>

    <el-table
      v-loading="loading"
      :data="items"
      size="small"
      border
      highlight-current-row
      class="monitor-table"
      :row-class-name="rowClassName"
      @row-click="openDetail"
    >
      <el-table-column label="品种 / 合约" width="150">
        <template #default="{ row }">
          <div class="symbol-cell">
            <span class="symbol">{{ row.symbol }}</span>
            <span class="name">{{ row.name }}</span>
          </div>
          <div class="contract">{{ row.contract || '未绑定合约' }}</div>
          <el-tag v-if="row.version > 1" size="small" type="info" effect="plain">v{{ row.version }}</el-tag>
        </template>
      </el-table-column>

      <el-table-column label="方向 / 周期" width="120">
        <template #default="{ row }">
          <div class="dir-cell">
            <el-tag size="small" :type="row.direction === 'long' ? 'danger' : 'success'">
              {{ directionLabel(row.direction) }}
            </el-tag>
            <el-tag size="small" type="info" effect="plain">
              {{ timeframeLabel(row.resolved_timeframe) }}
            </el-tag>
          </div>
          <el-tag v-if="row.counter_system" size="small" type="warning" effect="plain" class="mini-tag">
            逆系统
          </el-tag>
        </template>
      </el-table-column>

      <el-table-column label="证伪状态" width="110">
        <template #default="{ row }">
          <el-tag size="small" :type="statusMeta(row.status).type" effect="dark">
            {{ statusMeta(row.status).label }}
          </el-tag>
          <div v-if="row.contract_mismatch" class="mini-warn">合约已变化</div>
        </template>
      </el-table-column>

      <el-table-column label="数据健康" width="100">
        <template #default="{ row }">
          <el-tag size="small" :type="dataMeta(row.effective_data_status).type" effect="plain">
            {{ dataMeta(row.effective_data_status).label }}
          </el-tag>
          <div v-if="row.last_eval_error_code" class="mini-warn" :title="row.last_eval_error_message">
            {{ row.last_eval_error_code }}
          </div>
        </template>
      </el-table-column>

      <el-table-column label="证据摘要" min-width="260">
        <template #default="{ row }">
          <div class="proof-cell">
            <div class="proof-line">{{ proofSummary(row) }}</div>
            <div v-if="proofMeta(row).falsified_at" class="proof-time">
              证伪于 {{ proofMeta(row).falsified_at }}
              <span v-if="proofMeta(row).strength"> · 强度 {{ strengthLabel(proofMeta(row).strength) }}</span>
            </div>
            <div v-else class="proof-time">
              {{ proofMeta(row).established_at ? `成立 ${proofMeta(row).established_at}` : row.arming_status === 'armed' ? '已起算' : '等待首根已收盘K' }}
            </div>
          </div>
        </template>
      </el-table-column>

      <el-table-column label="动作 / 执行" min-width="220">
        <template #default="{ row }">
          <div class="action-cell">
            <div class="muted">{{ actionModeLabel(row.action_mode) }} · {{ reverseModeLabel(row.reverse_mode) }}反手</div>
            <div class="leg-line">{{ legSummary(row) }}</div>
          </div>
        </template>
      </el-table-column>

      <el-table-column label="最近评估" width="150">
        <template #default="{ row }">
          <div class="asof-cell">
            <span>{{ row.last_eval_at || '尚未评估' }}</span>
            <span class="muted">K线 {{ row.last_bar_time || '—' }}</span>
          </div>
        </template>
      </el-table-column>

      <el-table-column label="操作" width="210" fixed="right">
        <template #default="{ row }">
          <el-button link type="primary" :loading="checkingId === row.id" @click.stop="checkNow(row)">
            立即检查
          </el-button>
          <el-button
            v-if="['falsified', 'wait_reverse', 'weakened'].includes(row.status)"
            link type="success"
            @click.stop="ackItem(row)"
          >确认</el-button>
          <el-button link @click.stop="openDetail(row)">详情</el-button>
          <el-button link type="danger" @click.stop="closeItem(row)">关闭</el-button>
        </template>
      </el-table-column>

      <template #empty>
        <div class="empty-hint">
          还没有人工盯盘项。点击「新建盯盘」录入品种与方向，系统只负责监督该假设是否被证伪。
        </div>
      </template>
    </el-table>

    <!-- 新建 / 编辑 -->
    <el-dialog
      v-model="dialogVisible"
      :title="editingId ? '编辑盯盘' : '新建盯盘'"
      width="680px"
      destroy-on-close
      class="monitor-dialog"
    >
      <el-form :model="form" label-width="96px" size="default">
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="品种" required>
              <el-select
                v-model="form.symbol"
                filterable
                allow-create
                default-first-option
                placeholder="选择或输入品种代码"
                style="width: 100%"
                @change="schedulePrecheck"
              >
                <el-option
                  v-for="opt in symbolOptions"
                  :key="opt.symbol"
                  :label="`${opt.symbol} ${opt.name}`"
                  :value="opt.symbol"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="做单方向" required>
              <el-radio-group v-model="form.direction" @change="schedulePrecheck">
                <el-radio-button value="long">做多</el-radio-button>
                <el-radio-button value="short">做空</el-radio-button>
              </el-radio-group>
            </el-form-item>
          </el-col>
        </el-row>

        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="证伪周期">
              <el-select v-model="form.timeframe" style="width: 100%" @change="schedulePrecheck">
                <el-option label="自动（与系统同向的最高周期）" value="auto" />
                <el-option label="日线" value="daily" />
                <el-option label="小时线" value="hourly" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="实际合约">
              <el-input v-model="form.contract" placeholder="留空取当前主力合约" clearable />
            </el-form-item>
          </el-col>
        </el-row>

        <el-row :gutter="12">
          <el-col :span="8">
            <el-form-item label="入场价">
              <el-input-number v-model="form.entry_price" :controls="false" :precision="2" style="width: 100%" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="手数">
              <el-input-number v-model="form.lots" :min="0" :step="1" style="width: 100%" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="证伪后动作">
              <el-select v-model="form.action_mode" style="width: 100%">
                <el-option label="仅提醒" value="notify" />
                <el-option label="自动平仓（指令/模拟）" value="auto_close" />
                <el-option label="自动反手（指令/模拟）" value="auto_reverse" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>

        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="反手策略">
              <el-select v-model="form.reverse_mode" style="width: 100%">
                <el-option label="跟随全局（稳健）" value="inherit" />
                <el-option label="稳健（先平仓，确认后反手）" value="conservative" />
                <el-option label="激进（证伪即反手）" value="immediate" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="备注">
              <el-input v-model="form.note" placeholder="可选" clearable />
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>

      <div v-loading="precheckLoading" class="precheck-box">
        <template v-if="precheckResult && !precheckResult.error">
          <div class="precheck-head">
            <span class="precheck-title">录入预检</span>
            <el-tag size="small" effect="plain">
              系统：日 {{ precheckResult.daily_trend }} / 时 {{ precheckResult.hourly_trend }}
            </el-tag>
            <el-tag size="small" effect="plain">
              解析周期：{{ timeframeLabel(precheckResult.resolved_timeframe) }}（{{ precheckResult.resolve_reason }}）
            </el-tag>
          </div>
          <div class="precheck-grid">
            <div class="precheck-item">
              <span>主力合约</span><b>{{ precheckResult.contract }}</b>
            </div>
            <div class="precheck-item">
              <span>日K截至</span><b>{{ precheckResult.daily_time || '—' }}</b>
            </div>
            <div class="precheck-item">
              <span>小时K截至</span><b>{{ precheckResult.hourly_time || '—' }}</b>
            </div>
            <div class="precheck-item">
              <span>日K 20EMA</span>
              <b>{{ precheckResult.ema20_daily ?? '—' }}（{{ fmtPct(precheckResult.dist_ema20_daily_pct) }}）</b>
            </div>
            <div class="precheck-item">
              <span>小时K 20EMA</span>
              <b>{{ precheckResult.ema20_hourly ?? '—' }}（{{ fmtPct(precheckResult.dist_ema20_hourly_pct) }}）</b>
            </div>
            <div class="precheck-item">
              <span>数据同步</span>
              <b :class="precheckResult.data?.synced ? 'ok' : 'bad'">
                {{ precheckResult.data?.synced ? '日K/小时K 已同步' : `不同步：${precheckResult.data?.sync_reason}` }}
              </b>
            </div>
          </div>
          <el-alert
            v-if="precheckResult.timeframe_unresolved"
            type="error" :closable="false" show-icon class="precheck-alert"
          >
            <template #title>{{ precheckResult.resolve_reason }}，请手动选择证伪周期</template>
          </el-alert>
          <el-alert
            v-if="precheckResult.counter_system"
            type="warning" :closable="false" show-icon class="precheck-alert"
          >
            <template #title>{{ precheckResult.counter_note }}</template>
          </el-alert>
          <el-alert
            v-if="precheckResult.near_falsification"
            type="error" :closable="false" show-icon class="precheck-alert"
          >
            <template #title>{{ precheckResult.near_falsification }}</template>
          </el-alert>
          <el-alert
            v-if="precheckResult.data_note"
            type="warning" :closable="false" show-icon class="precheck-alert"
          >
            <template #title>{{ precheckResult.data_note }}</template>
          </el-alert>
          <div class="muted precheck-note">{{ precheckResult.arming_note }}</div>
        </template>
        <el-alert
          v-else-if="precheckResult?.error"
          type="error" :closable="false" show-icon
        >
          <template #title>{{ precheckResult.error }}</template>
        </el-alert>
        <div v-else class="muted">选择品种与方向后自动预检（趋势、逆系统、20EMA 距离、数据同步）。</div>
      </div>

      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="submitForm">
          {{ editingId ? '保存修改' : '开始盯盘' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 盯盘详情 -->
    <el-drawer v-model="detailVisible" :title="detailTitle" size="66%" destroy-on-close>
      <div v-loading="detailLoading" class="drawer-body">
        <template v-if="detail">
          <div class="detail-tags">
            <el-tag size="small" :type="detail.direction === 'long' ? 'danger' : 'success'">
              {{ directionLabel(detail.direction) }}
            </el-tag>
            <el-tag size="small" type="info" effect="plain">
              {{ timeframeLabel(detail.resolved_timeframe) }}
            </el-tag>
            <el-tag size="small" :type="statusMeta(detail.status).type" effect="dark">
              {{ statusMeta(detail.status).label }}
            </el-tag>
            <el-tag size="small" :type="dataMeta(detail.effective_data_status).type" effect="plain">
              数据{{ dataMeta(detail.effective_data_status).label }}
            </el-tag>
            <el-tag v-if="detail.counter_system" size="small" type="warning" effect="plain">逆系统录入</el-tag>
            <el-tag v-if="detail.contract_mismatch" size="small" type="danger" effect="plain">合约已变化</el-tag>
          </div>

          <div class="panel">
            <div class="panel-title">人工录入信息</div>
            <div class="info-grid">
              <div class="info-item"><span>品种</span><b>{{ detail.symbol }} {{ detail.name }}</b></div>
              <div class="info-item"><span>实际合约</span><b>{{ detail.contract || '—' }}</b></div>
              <div class="info-item"><span>动作模式</span><b>{{ actionModeLabel(detail.action_mode) }}</b></div>
              <div class="info-item"><span>反手策略</span><b>{{ reverseModeLabel(detail.reverse_mode) }}</b></div>
              <div class="info-item"><span>声明手数</span><b>{{ detail.lots || '—' }}</b></div>
              <div class="info-item"><span>入场参考</span><b>{{ detail.entry_price ?? '—' }}</b></div>
              <div class="info-item"><span>版本</span><b>v{{ detail.version }}（{{ detail.rule_version }}）</b></div>
              <div class="info-item"><span>成立状态</span><b>{{ detail.arming_status === 'armed' ? '已起算' : '等待首根K线' }}</b></div>
              <div class="info-item"><span>最近评估</span><b>{{ detail.last_eval_at || '—' }}</b></div>
              <div class="info-item"><span>最近K线</span><b>{{ detail.last_bar_time || '—' }}</b></div>
              <div class="info-item"><span>日K收盘时间</span><b>{{ detail.last_closed_daily_bar_time || '—' }}</b></div>
              <div class="info-item"><span>小时K收盘时间</span><b>{{ detail.last_closed_hourly_bar_time || '—' }}</b></div>
            </div>
            <div v-if="detail.last_eval_error_message" class="error-line">
              最近一次评估失败：{{ detail.last_eval_error_message }}
            </div>
            <div v-if="detail.note" class="muted note-line">备注：{{ detail.note }}</div>
          </div>

          <div class="panel">
            <div class="panel-title">趋势假设与证伪证据</div>
            <TrendProofPanel :proof="detail.last_proof" />
          </div>

          <div class="panel">
            <div class="panel-title">动作计划与执行记录</div>
            <template v-if="(detail.plans || []).length">
              <div v-for="plan in detail.plans" :key="plan.plan_id" class="plan-block">
                <div class="plan-head">
                  <el-tag size="small" effect="plain">{{ plan.adapter }}</el-tag>
                  <el-tag size="small" :type="plan.status === 'completed' ? 'success' : plan.status === 'failed' ? 'danger' : 'warning'">
                    {{ planStatusLabel(plan.status) }}
                  </el-tag>
                  <span class="muted">证伪 {{ plan.falsified_at }} · 规则 {{ plan.rule_version }} · {{ plan.created_at }}</span>
                </div>
                <div v-for="leg in plan.legs" :key="leg.leg_id" class="leg-row">
                  <div class="leg-head">
                    <el-tag size="small" :type="leg.leg_type === 'close' ? 'danger' : 'warning'" effect="plain">
                      {{ leg.leg_type === 'close' ? '平仓腿' : '反手腿' }}
                    </el-tag>
                    <el-tag size="small" :type="legStatusType(leg.status)">{{ legStatusLabel(leg.status) }}</el-tag>
                    <span class="leg-text">{{ leg.intent?.text || `${actionLabel(leg.action)} ${leg.lots} 手` }}</span>
                    <el-button v-if="leg.intent?.text" link type="primary" @click="copyText(leg.intent.text)">
                      复制指令
                    </el-button>
                  </div>
                  <div class="muted leg-meta">
                    手数 {{ leg.lots }} · 价格 {{ leg.price ?? '—' }} · 适配器 {{ leg.adapter }}
                    <template v-if="leg.intent?.not_sent"> · 未发送（not_sent）</template>
                    <template v-if="leg.intent?.note"> · {{ leg.intent.note }}</template>
                    <template v-if="leg.error"> · 错误：{{ leg.error }}</template>
                  </div>
                </div>
              </div>
            </template>
            <div v-else class="muted">
              {{ detail.action_mode === 'notify' ? '当前为仅提醒模式，不生成动作腿。' : '尚未派发动作（未证伪或数据不可用）。' }}
            </div>
          </div>

          <div class="panel">
            <div class="panel-title">模拟台账（Paper，与真实账户隔离）</div>
            <div v-if="(detail.paper_positions || []).length" class="paper-grid">
              <div v-for="pos in detail.paper_positions" :key="`${pos.direction}-${pos.contract}`" class="paper-item">
                <span>{{ pos.contract }} · {{ directionLabel(pos.direction) }}</span>
                <b>{{ pos.lots }} 手 · 均价 {{ pos.avg_price }}</b>
              </div>
            </div>
            <div v-else class="muted">无模拟持仓（Signal 模式不写入模拟台账）。</div>
          </div>

          <div class="panel">
            <div class="panel-title">事件与提醒</div>
            <div class="event-list">
              <div v-for="event in detail.events" :key="event.id" class="event-row">
                <span class="event-time">{{ event.created_at }}</span>
                <el-tag size="small" effect="plain">{{ event.event_type }}</el-tag>
                <span class="event-detail">{{ event.detail }}</span>
              </div>
              <div v-if="!(detail.events || []).length" class="muted">暂无事件</div>
            </div>
            <div class="alert-list">
              <div v-for="alert in detail.alerts || []" :key="alert.id" class="alert-row">
                <el-tag size="small" :type="alert.level === 'falsified' || alert.level === 'falsified_late' ? 'danger' : 'warning'" effect="plain">
                  {{ alertLevelLabel(alert.level) }}
                </el-tag>
                <span class="alert-title">{{ alert.title }}</span>
                <span class="muted">{{ alert.created_at }} · 邮件 {{ alert.email_status }}</span>
              </div>
            </div>
          </div>

          <div class="drawer-actions">
            <el-button :loading="checkingId === detail.id" @click="checkNow(detail)">立即检查</el-button>
            <el-button @click="openEdit(detail)">编辑</el-button>
            <el-button
              v-if="['falsified', 'wait_reverse', 'weakened'].includes(detail.status)"
              type="success"
              @click="ackItem(detail)"
            >确认已处理</el-button>
            <el-button type="danger" plain @click="closeItem(detail)">关闭盯盘</el-button>
          </div>
        </template>
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { positionMonitorApi } from '@/api'
import TrendProofPanel from '@/components/TrendProofPanel.vue'

const props = defineProps({
  symbols: { type: Array, default: () => [] },
})

const loading = ref(false)
const items = ref([])
const mode = ref({
  notice: '',
  default_action_mode: 'notify',
  default_reverse_mode: 'conservative',
  interval_minutes: 5,
  session_windows: '09:00-15:00,21:00-02:30',
})
const checkingId = ref('')

const dialogVisible = ref(false)
const editingId = ref('')
const form = ref(blankForm())
const precheckResult = ref(null)
const precheckLoading = ref(false)
const submitting = ref(false)
let precheckTimer = null

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref(null)

const symbolOptions = computed(() => {
  const seen = new Set()
  return (props.symbols || []).filter((row) => {
    const symbol = String(row.symbol || '').toUpperCase()
    if (!symbol || seen.has(symbol)) return false
    seen.add(symbol)
    return true
  }).map((row) => ({ symbol: row.symbol, name: row.name }))
})

const detailTitle = computed(() => {
  if (!detail.value) return '盯盘详情'
  return `${detail.value.symbol} ${detail.value.name}（${detail.value.contract || '未绑定'}） · ${statusMeta(detail.value.status).label}`
})

function blankForm() {
  return {
    symbol: '', direction: 'long', timeframe: 'auto', contract: '',
    entry_price: null, lots: null, action_mode: 'notify', reverse_mode: 'inherit', note: '',
  }
}

const STATUS_META = {
  watching: { label: '盯盘中', type: 'info' },
  weakened: { label: '预警', type: 'warning' },
  falsified: { label: '已证伪', type: 'danger' },
  wait_reverse: { label: '等待反手', type: 'warning' },
  acknowledged: { label: '已确认', type: 'success' },
  expired: { label: '已过期', type: 'info' },
  disabled: { label: '已关闭', type: 'info' },
}
const DATA_META = {
  healthy: { label: '正常', type: 'success' },
  delayed: { label: '延迟', type: 'warning' },
  stale: { label: '过期', type: 'danger' },
  misaligned: { label: '不同步', type: 'danger' },
  unavailable: { label: '不可用', type: 'danger' },
  pending: { label: '待首根K', type: 'info' },
}
const LEG_STATUS = {
  intent_created: { label: '指令已生成', type: 'warning' },
  awaiting_confirmation: { label: '待人工确认', type: 'warning' },
  submitted: { label: '已提交', type: 'warning' },
  accepted: { label: '通道已接受', type: 'warning' },
  partially_filled: { label: '部分成交', type: 'warning' },
  filled: { label: '已成交', type: 'success' },
  simulated_filled: { label: '模拟成交', type: 'success' },
  cancelled: { label: '已撤单', type: 'info' },
  rejected: { label: '已拒绝', type: 'danger' },
  failed: { label: '执行失败', type: 'danger' },
}

function statusMeta(status) {
  return STATUS_META[status] || { label: status || '—', type: 'info' }
}
function dataMeta(status) {
  return DATA_META[status] || { label: status || '—', type: 'info' }
}
function directionLabel(direction) {
  return direction === 'short' ? '做空' : '做多'
}
function timeframeLabel(tf) {
  return { daily: '日K', hourly: '小时K', auto: '自动' }[tf] || tf || '—'
}
function actionModeLabel(modeValue) {
  return { notify: '仅提醒', auto_close: '自动平仓', auto_reverse: '自动反手' }[modeValue] || modeValue || '—'
}
function reverseModeLabel(value) {
  return { inherit: '跟随全局', conservative: '稳健', immediate: '激进' }[value] || value || '—'
}
function strengthLabel(value) {
  return { high: '高', medium: '中', low: '低' }[value] || value || '—'
}
function actionLabel(code) {
  return {
    CLOSE_LONG: '平多', CLOSE_SHORT: '平空', OPEN_LONG: '开多', OPEN_SHORT: '开空',
  }[code] || code || '—'
}
function legStatusLabel(status) {
  return LEG_STATUS[status]?.label || status || '—'
}
function legStatusType(status) {
  return LEG_STATUS[status]?.type || 'info'
}
function planStatusLabel(status) {
  return { active: '进行中', completed: '已完成', failed: '执行失败' }[status] || status || '—'
}
function proofMeta(row) {
  const proof = row.last_proof || {}
  const hyp = proof.hypothesis || row.hypothesis || {}
  return {
    falsified_at: hyp.falsified_at,
    strength: proof.evidence_strength,
    established_at: hyp.established_at,
  }
}
function proofSummary(row) {
  return (row.last_proof || {}).summary || '—'
}
function legSummary(row) {
  const plan = (row.plans || [])[0]
  if (!plan) return row.action_mode === 'notify' ? '仅提醒，无动作腿' : '尚未派发动作'
  return (plan.legs || []).map(
    (leg) => `${actionLabel(leg.action)} ${leg.lots}手 ${legStatusLabel(leg.status)}`,
  ).join(' · ')
}
function alertLevelLabel(level) {
  return {
    falsified: '已证伪', falsified_late: '迟到证伪', weakened: '预警',
    provisional: '盘中预警', data_stale: '数据异常',
    contract_mismatch: '合约变化', action_failed: '执行失败',
  }[level] || level
}
function rowClassName({ row }) {
  const classes = []
  if (row.status === 'falsified') classes.push('falsified-row')
  else if (row.status === 'wait_reverse') classes.push('wait-reverse-row')
  // 逆系统录入（人工方向与系统同周期趋势相反）整行醒目标红，优先级最高
  if (row.counter_system) classes.push('counter-system-row')
  return classes.join(' ')
}
function fmtPct(value) {
  if (value === null || value === undefined) return '—'
  const num = Number(value)
  return `${num >= 0 ? '+' : ''}${num.toFixed(2)}%`
}

// ---------- 数据加载 ----------
async function loadItems() {
  loading.value = true
  try {
    const res = await positionMonitorApi.list()
    items.value = res.items || []
    mode.value = { ...mode.value, ...(res.mode || {}) }
  } catch (e) {
    console.error('获取盯盘列表失败', e)
  } finally {
    loading.value = false
  }
}

// ---------- 预检 ----------
function schedulePrecheck() {
  clearTimeout(precheckTimer)
  precheckTimer = setTimeout(runPrecheck, 350)
}

async function runPrecheck() {
  const symbol = String(form.value.symbol || '').trim().toUpperCase()
  if (!symbol) {
    precheckResult.value = null
    return
  }
  precheckLoading.value = true
  try {
    precheckResult.value = await positionMonitorApi.precheck({
      symbol,
      direction: form.value.direction,
      timeframe: form.value.timeframe,
    })
  } catch (e) {
    precheckResult.value = {
      error: e.response?.data?.detail || e.message || '预检失败',
    }
  } finally {
    precheckLoading.value = false
  }
}

// ---------- 新建 / 编辑 ----------
function openCreate() {
  editingId.value = ''
  form.value = blankForm()
  precheckResult.value = null
  dialogVisible.value = true
}

function openEdit(row) {
  detailVisible.value = false
  editingId.value = row.id
  form.value = {
    symbol: row.symbol,
    direction: row.direction,
    timeframe: row.timeframe,
    contract: row.contract,
    entry_price: row.entry_price,
    lots: row.lots,
    action_mode: row.action_mode,
    reverse_mode: row.reverse_mode,
    note: row.note,
  }
  precheckResult.value = null
  dialogVisible.value = true
  runPrecheck()
}

async function submitForm() {
  const symbol = String(form.value.symbol || '').trim().toUpperCase()
  if (!symbol) {
    ElMessage.warning('请选择或输入品种')
    return
  }
  if (precheckResult.value?.timeframe_unresolved && form.value.timeframe === 'auto') {
    ElMessage.warning('证伪周期无法自动解析，请手动选择日线或小时线')
    return
  }
  if (precheckResult.value?.error && !editingId.value) {
    ElMessage.warning('预检未通过，请先解决行情或周期问题')
    return
  }
  if (form.value.action_mode !== 'notify' && !(Number(form.value.lots) > 0)) {
    ElMessage.warning('自动执行需要填写手数，否则会降级为仅提醒')
  }
  if (precheckResult.value?.near_falsification) {
    try {
      await ElMessageBox.confirm(
        `${precheckResult.value.near_falsification}。仍要建立盯盘吗？`,
        '录入即接近证伪',
        { type: 'warning', confirmButtonText: '仍然建立', cancelButtonText: '取消' },
      )
    } catch (e) {
      return
    }
  }
  submitting.value = true
  try {
    const payload = {
      symbol,
      direction: form.value.direction,
      timeframe: form.value.timeframe,
      contract: String(form.value.contract || '').trim() || null,
      entry_price: form.value.entry_price === '' ? null : form.value.entry_price,
      lots: form.value.lots === '' ? null : form.value.lots,
      action_mode: form.value.action_mode,
      reverse_mode: form.value.reverse_mode,
      note: form.value.note || '',
    }
    if (editingId.value) {
      await positionMonitorApi.update(editingId.value, payload)
      ElMessage.success('盯盘已更新')
    } else {
      await positionMonitorApi.create(payload)
      ElMessage.success('盯盘已建立，将从录入后的第一根已收盘K开始监督')
    }
    dialogVisible.value = false
    await loadItems()
  } catch (e) {
    // 错误提示由 axios 拦截器统一展示
  } finally {
    submitting.value = false
  }
}

// ---------- 详情 ----------
async function openDetail(row) {
  detailVisible.value = true
  detailLoading.value = true
  detail.value = null
  try {
    detail.value = await positionMonitorApi.get(row.id)
  } catch (e) {
    console.error('获取盯盘详情失败', e)
  } finally {
    detailLoading.value = false
  }
}

// ---------- 操作 ----------
async function checkNow(row) {
  checkingId.value = row.id
  try {
    const res = await positionMonitorApi.evaluate(row.id, { fetch: true })
    const item = res.item || {}
    if (res.error) {
      ElMessage.warning(`检查失败：${res.error}`)
    } else if (res.skipped) {
      ElMessage.info(res.reason || '当前状态不参与评估')
    } else if (item.status === 'falsified') {
      ElMessage.warning(`${item.symbol} 已证伪：${(item.last_proof || {}).summary || ''}`)
    } else {
      ElMessage.success(`${item.symbol || row.symbol} 检查完成：${statusMeta(item.status).label}`)
    }
    await loadItems()
    if (detailVisible.value && detail.value?.id === row.id) {
      detail.value = await positionMonitorApi.get(row.id)
    }
  } catch (e) {
    // 拦截器已提示
  } finally {
    checkingId.value = ''
  }
}

async function ackItem(row) {
  try {
    await ElMessageBox.confirm('确认已处理该盯盘的证伪提醒？确认后不再重复提醒。', '确认提醒', {
      type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消',
    })
  } catch (e) {
    return
  }
  try {
    await positionMonitorApi.ack(row.id)
    ElMessage.success('已确认')
    await loadItems()
    if (detailVisible.value) {
      detail.value = await positionMonitorApi.get(row.id)
    }
  } catch (e) {
    // 拦截器已提示
  }
}

async function closeItem(row) {
  try {
    await ElMessageBox.confirm(
      '关闭后不再评估与提醒，历史事件与动作记录保留。确认关闭？',
      '关闭盯盘',
      { type: 'warning', confirmButtonText: '关闭', cancelButtonText: '取消' },
    )
  } catch (e) {
    return
  }
  try {
    await positionMonitorApi.remove(row.id)
    ElMessage.success('盯盘已关闭')
    if (detailVisible.value) detailVisible.value = false
    await loadItems()
  } catch (e) {
    // 拦截器已提示
  }
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(String(text))
    ElMessage.success('指令已复制')
  } catch (e) {
    ElMessage.warning('复制失败，请手动选择文本')
  }
}

watch(() => [form.value.symbol, form.value.direction, form.value.timeframe], () => {
  if (dialogVisible.value) schedulePrecheck()
})

onMounted(loadItems)
onBeforeUnmount(() => clearTimeout(precheckTimer))
</script>

<style scoped>
.monitor-panel {
  padding-top: 4px;
}
.mode-alert {
  margin-bottom: 12px;
}
.mode-extra {
  margin-left: 12px;
  font-size: 12px;
  color: #909399;
}
.monitor-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.toolbar-left {
  display: flex;
  align-items: baseline;
  gap: 12px;
}
.monitor-count {
  font-weight: 600;
}
.toolbar-right {
  display: flex;
  gap: 8px;
}
.monitor-table {
  cursor: pointer;
}
.monitor-table :deep(.falsified-row) {
  background: #fef0f0;
}
.monitor-table :deep(.wait-reverse-row) {
  background: #fdf6ec;
}
/* 逆系统盯盘：整行醒目红色填充（含固定列），左侧加红色标记条 */
.monitor-table :deep(.counter-system-row) > td.el-table__cell {
  background-color: #fde2e2 !important;
}
.monitor-table :deep(.counter-system-row:hover) > td.el-table__cell {
  background-color: #fbd0d0 !important;
}
.monitor-table :deep(.counter-system-row) > td.el-table__cell:first-child {
  box-shadow: inset 3px 0 0 #f56c6c;
}
.symbol-cell {
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.symbol {
  font-weight: 700;
  font-size: 14px;
}
.name {
  font-size: 12px;
  color: #606266;
}
.contract {
  font-size: 12px;
  color: #606266;
  margin-top: 2px;
}
.dir-cell {
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
}
.mini-tag {
  margin-top: 4px;
}
.mini-warn {
  margin-top: 4px;
  font-size: 11px;
  color: #f56c6c;
}
.proof-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.proof-line {
  font-size: 12px;
  color: #303133;
}
.proof-time {
  font-size: 11px;
  color: #a8abb2;
}
.action-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.leg-line {
  font-size: 12px;
  color: #606266;
}
.asof-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 12px;
}
.empty-hint {
  padding: 24px 0;
  color: #909399;
}
.precheck-box {
  background: #fafafa;
  border: 1px solid #ebeef5;
  border-radius: 6px;
  padding: 10px 12px;
  min-height: 70px;
}
.precheck-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.precheck-title {
  font-weight: 600;
}
.precheck-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  gap: 6px;
}
.precheck-item {
  display: flex;
  justify-content: space-between;
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 4px;
  padding: 5px 8px;
  font-size: 12px;
}
.precheck-item span {
  color: #909399;
}
.precheck-item b.ok {
  color: #67c23a;
}
.precheck-item b.bad {
  color: #f56c6c;
}
.precheck-alert {
  margin-top: 8px;
}
.precheck-note {
  margin-top: 8px;
}
.drawer-body {
  min-height: 240px;
}
.detail-tags {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.panel {
  background: #fafafa;
  border: 1px solid #ebeef5;
  border-radius: 6px;
  padding: 12px 14px;
  margin-bottom: 12px;
}
.panel-title {
  font-size: 13px;
  font-weight: 600;
  color: #303133;
  margin-bottom: 8px;
}
.info-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 6px;
}
.info-item {
  display: flex;
  justify-content: space-between;
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 4px;
  padding: 5px 8px;
  font-size: 12px;
}
.info-item span {
  color: #909399;
}
.error-line {
  margin-top: 8px;
  font-size: 12px;
  color: #f56c6c;
}
.note-line {
  margin-top: 6px;
}
.plan-block {
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 4px;
  padding: 8px 10px;
  margin-bottom: 8px;
}
.plan-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}
.leg-row {
  border-top: 1px dashed #ebeef5;
  padding-top: 6px;
  margin-top: 6px;
}
.leg-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.leg-text {
  font-size: 12px;
  color: #303133;
}
.leg-meta {
  margin-top: 2px;
}
.paper-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.paper-item {
  display: flex;
  gap: 10px;
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 4px;
  padding: 5px 10px;
  font-size: 12px;
}
.event-list,
.alert-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.alert-list {
  margin-top: 8px;
}
.event-row,
.alert-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}
.event-time {
  color: #a8abb2;
  min-width: 132px;
}
.event-detail {
  color: #606266;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.alert-title {
  color: #303133;
}
.drawer-actions {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
  padding: 4px 0 16px;
}
.muted {
  color: #a8abb2;
  font-size: 12px;
}
</style>

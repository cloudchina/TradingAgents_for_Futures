<template>
  <div v-if="proof" class="proof-panel">
    <template v-if="hyp">
      <div class="proof-head">
        <div class="proof-title">
          <span class="proof-name">趋势假设</span>
          <el-tag size="small" effect="plain">{{ tfLabel }}</el-tag>
          <el-tag size="small" :type="directionType" effect="plain">{{ directionLabel }}</el-tag>
          <el-tag size="small" :type="statusType" effect="dark">{{ statusLabel }}</el-tag>
          <el-tag v-if="proof.evidence_strength" size="small" type="warning" effect="plain">
            证据强度 {{ strengthLabel }}
          </el-tag>
        </div>
        <div class="proof-sub">
          <span>成立 {{ hyp.established_at || '待首根已收盘K确认' }}</span>
          <span v-if="hyp.established_close !== null && hyp.established_close !== undefined">
            · 成立价 {{ hyp.established_close }}
          </span>
          <span v-if="hyp.falsified_at" class="falsified-at"> · 证伪于 {{ hyp.falsified_at }}</span>
          <span v-if="hyp.source === 'manual'" class="muted"> · 人工录入假设</span>
        </div>
        <div v-if="proof.as_of" class="proof-sub">
          数据截至：日K {{ proof.as_of.daily || '—' }} · 小时K {{ proof.as_of.hourly || '—' }}
        </div>
      </div>

      <el-alert
        v-if="proof.provisional_warning"
        type="warning"
        :closable="false"
        show-icon
        class="proof-alert"
      >
        <template #title>
          盘中预警（未收盘不证伪）：{{ proof.provisional_warning.detail }}
        </template>
      </el-alert>

      <div class="proof-grid">
        <div class="proof-item">
          <span>收盘</span><b>{{ levels.close ?? '—' }}</b>
        </div>
        <div class="proof-item">
          <span>20EMA</span><b>{{ levels.ema20 ?? '—' }}</b>
        </div>
        <div class="proof-item">
          <span>距20EMA</span>
          <b :class="distClass(levels.ema20_dist_pct)">{{ fmtPct(levels.ema20_dist_pct) }}</b>
        </div>
        <div class="proof-item">
          <span>5EMA / 10EMA</span><b>{{ levels.ema5 ?? '—' }} / {{ levels.ema10 ?? '—' }}</b>
        </div>
      </div>

      <div class="proof-section">
        <div class="section-title">检查清单</div>
        <div
          v-for="check in checks"
          :key="check.code"
          class="check-row"
          :class="{ triggered: check.triggered, hard: check.hard && check.triggered }"
        >
          <span class="check-mark">{{ check.triggered ? '●' : '○' }}</span>
          <div class="check-main">
            <div class="check-label">
              <span>{{ check.label }}</span>
              <el-tag size="small" :type="check.triggered ? 'danger' : 'info'" effect="plain">
                {{ check.triggered ? '已触发' : '未触发' }}
              </el-tag>
              <el-tag v-if="check.hard" size="small" type="danger" effect="dark">硬证伪</el-tag>
              <span v-if="check.bar_time" class="check-time">{{ check.bar_time }}</span>
            </div>
            <div class="check-detail">{{ check.detail }}</div>
            <div v-if="shadowBars(check).length" class="shadow-bars">
              <span v-for="bar in shadowBars(check)" :key="`${check.code}-${bar.time}`"
                    class="shadow-bar" :class="{ hit: bar.is_shadow }">
                {{ shortTime(bar.time) }} · 影线 {{ fmtRatio(bar.upper_ratio ?? bar.lower_ratio) }}
                · {{ bar.upper_atr ?? bar.lower_atr }}ATR
                <template v-if="bar.at_key_level"> · {{ bar.key_level || '关键位' }}</template>
              </span>
            </div>
          </div>
        </div>
      </div>

      <div v-if="(proof.auxiliary || []).length" class="proof-section">
        <div class="section-title">
          辅助周期证据
          <span class="muted">按周期绑定规则，不影响证伪状态</span>
        </div>
        <div v-for="aux in proof.auxiliary" :key="aux.code" class="aux-row">
          <el-tag size="small" :type="aux.triggered ? 'warning' : 'info'" effect="plain">
            {{ aux.triggered ? '出现' : '未出现' }}
          </el-tag>
          <span class="aux-label">{{ aux.label }}</span>
          <span class="aux-detail">{{ aux.detail }}</span>
        </div>
      </div>

      <div v-if="defenseLevels.length || resistanceLevels.length" class="proof-section">
        <div class="section-title">关键位距离</div>
        <div class="level-chips">
          <span v-for="item in defenseLevels" :key="`d-${item.key}-${item.value}`" class="level-chip defense">
            {{ item.label }} {{ item.value }}（{{ fmtPct(item.dist_pct) }}）
          </span>
          <span v-for="item in resistanceLevels" :key="`r-${item.key}-${item.value}`" class="level-chip resistance">
            {{ item.label }} {{ item.value }}（{{ fmtPct(item.dist_pct) }}）
          </span>
        </div>
      </div>

      <div class="proof-action" :class="`action-${proof.status || 'none'}`">
        <div class="action-head">
          动作建议：<b>{{ action.label || '—' }}</b>
          <el-tag v-if="action.close" size="small" type="danger" effect="plain">平仓</el-tag>
          <el-tag v-if="action.reverse" size="small" type="danger" effect="dark">反手</el-tag>
          <el-tag v-else-if="action.reverse_ready" size="small" type="warning" effect="plain">
            反手条件已满足
          </el-tag>
        </div>
        <ul v-if="(action.reason || []).length" class="action-reasons">
          <li v-for="(reason, idx) in action.reason" :key="idx">{{ reason }}</li>
        </ul>
        <div v-if="action.execution" class="action-exec">{{ action.execution }}</div>
        <div class="muted action-note">
          证伪规则只作用于假设周期；本面板不替代仓位管理与止损。
        </div>
      </div>
    </template>
    <div v-else class="empty-proof">
      <el-empty description="当前无趋势假设（日K与小时K均未形成明确趋势）" :image-size="64" />
      <div v-if="proof.summary" class="muted empty-summary">{{ proof.summary }}</div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'

const props = defineProps({
  proof: { type: Object, default: null },
})

const hyp = computed(() => props.proof?.hypothesis || null)
const action = computed(() => props.proof?.action || {})
const levels = computed(() => props.proof?.proof_levels || {})
const checks = computed(() => props.proof?.checks || [])
const defenseLevels = computed(() => levels.value.defense_levels || [])
const resistanceLevels = computed(() => levels.value.resistance_levels || [])

const TF_LABELS = { daily: '日K', hourly: '小时K' }
const DIR_LABELS = { long: '多头', short: '空头' }
const STATUS_META = {
  active: { label: '假设成立', type: 'success' },
  weakened: { label: '预警', type: 'warning' },
  falsified: { label: '已证伪', type: 'danger' },
  expired: { label: '已过期', type: 'info' },
  none: { label: '无假设', type: 'info' },
}
const STRENGTH_LABELS = { high: '高', medium: '中', low: '低' }

const tfLabel = computed(() => TF_LABELS[hyp.value?.timeframe] || hyp.value?.timeframe || '-')
const directionLabel = computed(() => DIR_LABELS[hyp.value?.direction] || hyp.value?.direction || '-')
const directionType = computed(() => (hyp.value?.direction === 'long' ? 'danger' : 'success'))
const statusMeta = computed(() => STATUS_META[hyp.value?.status] || STATUS_META.none)
const statusLabel = computed(() => statusMeta.value.label)
const statusType = computed(() => statusMeta.value.type)
const strengthLabel = computed(
  () => STRENGTH_LABELS[props.proof?.evidence_strength] || props.proof?.evidence_strength || '-',
)

function fmtPct(value) {
  if (value === null || value === undefined) return '—'
  const num = Number(value)
  return `${num >= 0 ? '+' : ''}${num.toFixed(2)}%`
}

function fmtRatio(value) {
  if (value === null || value === undefined) return '—'
  return `${Math.round(Number(value) * 100)}%`
}

function shortTime(value) {
  const text = String(value || '')
  return text.includes(' ') ? text.slice(5, 16) : text.slice(5)
}

function distClass(value) {
  if (value === null || value === undefined) return ''
  return Number(value) >= 0 ? 'up' : 'down'
}

function shadowBars(check) {
  if (!String(check?.code || '').includes('SHADOW')) return []
  return check.bars || []
}
</script>

<style scoped>
.proof-panel {
  font-size: 13px;
  color: #303133;
}
.proof-head {
  margin-bottom: 10px;
}
.proof-title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.proof-name {
  font-weight: 700;
  font-size: 14px;
}
.proof-sub {
  margin-top: 4px;
  font-size: 12px;
  color: #909399;
}
.falsified-at {
  color: #f56c6c;
  font-weight: 600;
}
.proof-alert {
  margin-bottom: 10px;
}
.proof-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 8px;
  margin-bottom: 12px;
}
.proof-item {
  display: flex;
  justify-content: space-between;
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 4px;
  padding: 6px 10px;
}
.proof-item span {
  color: #909399;
}
.proof-item b.up {
  color: #f56c6c;
}
.proof-item b.down {
  color: #67c23a;
}
.proof-section {
  margin-bottom: 12px;
}
.section-title {
  font-weight: 600;
  color: #303133;
  margin-bottom: 6px;
}
.section-title .muted {
  margin-left: 8px;
  font-weight: 400;
}
.check-row {
  display: flex;
  gap: 8px;
  padding: 6px 8px;
  border-radius: 4px;
  background: #fff;
  border: 1px solid #f0f2f5;
  margin-bottom: 6px;
}
.check-row.triggered {
  border-color: #fbc4c4;
  background: #fef0f0;
}
.check-row.hard {
  border-color: #f56c6c;
}
.check-mark {
  color: #c0c4cc;
  line-height: 20px;
}
.check-row.triggered .check-mark {
  color: #f56c6c;
}
.check-main {
  flex: 1;
  min-width: 0;
}
.check-label {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.check-time {
  font-size: 11px;
  color: #a8abb2;
}
.check-detail {
  margin-top: 2px;
  font-size: 12px;
  color: #606266;
  line-height: 1.5;
}
.shadow-bars {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
}
.shadow-bar {
  font-size: 11px;
  color: #909399;
  background: #f5f7fa;
  border-radius: 3px;
  padding: 2px 6px;
}
.shadow-bar.hit {
  color: #f56c6c;
  background: #fef0f0;
}
.aux-row {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 5px 8px;
  background: #fff;
  border: 1px solid #f0f2f5;
  border-radius: 4px;
  margin-bottom: 4px;
}
.aux-label {
  font-weight: 600;
}
.aux-detail {
  font-size: 12px;
  color: #909399;
}
.level-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.level-chip {
  font-size: 12px;
  padding: 3px 8px;
  border-radius: 10px;
  border: 1px solid #ebeef5;
  background: #fff;
}
.level-chip.defense {
  color: #67c23a;
  border-color: #c2e7b0;
}
.level-chip.resistance {
  color: #e6a23c;
  border-color: #f5dab1;
}
.proof-action {
  border: 1px solid #ebeef5;
  border-radius: 6px;
  padding: 10px 12px;
  background: #fafafa;
}
.proof-action.action-falsified {
  border-color: #fbc4c4;
  background: #fef0f0;
}
.action-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.action-head b {
  font-size: 15px;
}
.action-reasons {
  margin: 6px 0 0;
  padding-left: 18px;
  color: #606266;
  font-size: 12px;
  line-height: 1.7;
}
.action-exec {
  margin-top: 6px;
  font-size: 12px;
  color: #b88230;
}
.action-note {
  margin-top: 4px;
}
.empty-proof {
  padding: 8px 0;
  text-align: center;
}
.empty-summary {
  margin-top: -6px;
}
.muted {
  color: #a8abb2;
  font-size: 12px;
}
</style>

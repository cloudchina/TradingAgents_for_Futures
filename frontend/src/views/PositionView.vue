<template>
  <div class="position-view">
    <el-tabs v-model="activeTab" class="position-tabs">
      <el-tab-pane label="全品种快照" name="snapshot">
        <!-- 概览 -->
        <el-row :gutter="16" class="overview-row">
      <el-col :span="6">
        <el-card shadow="hover">
          <template #header><span>🎯 命中形态</span></template>
          <div class="metric-value">
            {{ stats.hit }}<span class="metric-unit">/ {{ stats.total }}</span>
          </div>
          <div class="metric-hint">1a/1b/1c、W底/M顶、箱体 · 跟踪中 {{ stats.tracked || 0 }}</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover">
          <template #header><span>🔴 偏多品种</span></template>
          <div class="metric-value up">{{ stats.bull }}</div>
          <div class="metric-hint">多头回踩关键均线 / W底 / 空头结构破坏</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover">
          <template #header><span>🟢 偏空品种</span></template>
          <div class="metric-value down">{{ stats.bear }}</div>
          <div class="metric-hint">空头反弹关键均线受阻 / M顶 / 多头结构破坏</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover">
          <template #header><span>⚪ 震荡品种</span></template>
          <div class="metric-value neutral">{{ stats.range }}</div>
          <div class="metric-hint">方向待突破确认</div>
        </el-card>
      </el-col>
    </el-row>

    <el-card class="main-card">
      <template #header>
        <div class="card-header">
          <div class="header-left">
            <span class="card-title">📈 趋势关键位置</span>
            <span class="update-time">
              数据更新：{{ snapshot.generated_at || '暂无数据' }}
              <template v-if="snapshot.generated_at">
                · 概率窗口 {{ snapshot.horizon }} 个交易日
              </template>
            </span>
          </div>
          <div class="header-actions">
            <el-input
              v-model="keyword"
              placeholder="搜索品种代码/名称"
              clearable
              style="width: 180px"
            >
              <template #prefix><el-icon><Search /></el-icon></template>
            </el-input>
            <el-select v-model="biasFilter" placeholder="方向" clearable style="width: 110px">
              <el-option label="偏多" value="偏多" />
              <el-option label="偏空" value="偏空" />
              <el-option label="中性" value="中性" />
            </el-select>
            <el-select v-model="qualityFilter" placeholder="质量" clearable style="width: 100px">
              <el-option label="强" value="强" />
              <el-option label="中" value="中" />
              <el-option label="弱" value="弱" />
            </el-select>
            <el-select v-model="proofFilter" placeholder="证伪状态" clearable style="width: 120px">
              <el-option label="已证伪" value="falsified" />
              <el-option label="预警" value="weakened" />
              <el-option label="成立" value="active" />
              <el-option label="无假设" value="none" />
            </el-select>
            <el-select v-model="minProb" placeholder="概率筛选" clearable style="width: 120px">
              <el-option label="概率 ≥ 50%" :value="50" />
              <el-option label="概率 ≥ 60%" :value="60" />
              <el-option label="概率 ≥ 70%" :value="70" />
              <el-option label="概率 ≥ 80%" :value="80" />
            </el-select>
            <el-switch
              v-model="onlyHit"
              active-text="仅看命中"
              inactive-text="全部"
              inline-prompt
              style="--el-switch-on-color: #409eff"
            />
            <el-button type="primary" :loading="refreshing" @click="handleRefresh">
              <el-icon><Refresh /></el-icon> 刷新判断
            </el-button>
          </div>
        </div>
      </template>

      <el-progress
        v-if="refreshing && task"
        :percentage="task.progress?.percent || 0"
        :stroke-width="8"
        striped
        striped-flow
        class="refresh-progress"
      >
        <span class="progress-text">{{ task.progress?.message }}</span>
      </el-progress>

      <el-alert v-if="!snapshot.generated_at" type="info" :closable="false" show-icon>
        <template #title>
          还没有判断结果。点击右上角「刷新判断」拉取全品种日K/60分钟K并计算关键位置，
          首次执行需要联网取数，用时较长，可在进度条中查看。
        </template>
      </el-alert>

      <el-alert
        v-else-if="failedList.length"
        type="warning"
        :closable="false"
        show-icon
        class="failed-alert"
      >
        <template #title>
          {{ failedList.length }} 个品种判断失败：{{ failedList.join('、') }}
        </template>
        <div class="failed-reasons">
          <div v-for="(reason, sym) in snapshot.failed" :key="sym">{{ sym }}：{{ reason }}</div>
        </div>
      </el-alert>

      <el-alert
        v-if="stats.falsified"
        type="error"
        :closable="false"
        show-icon
        class="failed-alert"
      >
        <template #title>
          已证伪 {{ stats.falsified }} 个品种：证伪只作用于假设周期，点击品种查看证据链与动作建议
        </template>
      </el-alert>

      <el-table
        v-loading="loading"
        :data="filteredItems"
        size="small"
        border
        highlight-current-row
        class="position-table"
        :row-class-name="rowClassName"
        @row-click="openDetail"
      >
        <el-table-column label="品种" width="150">
          <template #default="{ row }">
            <div class="symbol-cell">
              <span class="symbol">{{ row.symbol }}</span>
              <span class="name">{{ row.name }}</span>
            </div>
            <div class="contract">主力 {{ row.contract }}</div>
            <el-tag
              v-if="row.track"
              class="track-tag"
              size="small"
              effect="plain"
              :type="row.track.confirmed ? 'warning' : 'info'"
            >
              跟踪 {{ row.track.days_tracked }} 日<template v-if="row.track.confirmed"> · 确认 {{ row.track.confirmed }}</template>
            </el-tag>
          </template>
        </el-table-column>

        <el-table-column label="趋势（日K / 小时K）" width="150">
          <template #default="{ row }">
            <div class="trend-cell">
              <el-tag :type="trendType(row.daily_trend)" size="small" effect="plain">
                日 {{ row.daily_trend }}
              </el-tag>
              <el-tag :type="trendType(row.hourly_trend)" size="small" effect="plain">
                时 {{ row.hourly_trend }}
              </el-tag>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="证伪状态" width="122">
          <template #default="{ row }">
            <el-tooltip :content="proofTooltip(row)" placement="top">
              <div class="proof-tag-cell">
                <el-tag size="small" :type="proofMeta(row).type" effect="dark">
                  {{ proofMeta(row).label }}
                </el-tag>
                <span class="proof-tf">{{ proofMeta(row).tf }}</span>
              </div>
            </el-tooltip>
          </template>
        </el-table-column>

        <el-table-column label="符合条件" min-width="300">
          <template #default="{ row }">
            <div class="condition-cell">
              <div class="condition-title">
                <el-tag v-if="row.track" type="success" size="small" effect="dark">跟踪</el-tag>
                <el-tag v-else-if="row.hit" type="danger" size="small" effect="dark">命中</el-tag>
                {{ row.position_name }}
              </div>
              <div v-if="trackEntryText(row)" class="condition-desc track-entry">
                {{ trackEntryText(row) }}
              </div>
              <div class="condition-desc" :title="conditionTitle(row)">
                {{ row.summary }}
              </div>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="方向" width="90">
          <template #default="{ row }">
            <el-tag :type="biasType(row.bias)" size="small">{{ row.bias }}</el-tag>
          </template>
        </el-table-column>

        <el-table-column label="质量" width="70">
          <template #default="{ row }">
            <span v-if="row.quality" :class="['quality', `quality-${row.quality}`]">
              {{ row.quality }}
            </span>
            <span v-else class="muted">—</span>
            <span
              v-if="row.track && row.track.confirmed && row.track.quality_adjusted !== row.track.entry_quality"
              class="quality-up"
              title="跟踪确认后质量已上调"
            >↑</span>
          </template>
        </el-table-column>

        <el-table-column
          label="后续走势概率"
          width="230"
          sortable
          :sort-by="(row) => probPercentNum(row)"
        >
          <template #default="{ row }">
            <div v-if="row.probability?.samples" class="prob-cell">
              <div class="prob-main">
                <span :class="['prob-value', biasClass(row.bias)]">
                  {{ probPercentNum(row) }}%
                </span>
                <span class="prob-label">{{ probLabel(row) }}</span>
                <el-tag
                  v-if="!row.probability.reliable"
                  size="small"
                  type="info"
                  effect="plain"
                >样本少</el-tag>
              </div>
              <el-progress
                :percentage="probPercentNum(row)"
                :stroke-width="4"
                :show-text="false"
                :color="biasColor(row.bias)"
              />
              <div class="prob-foot" :title="probTooltip(row)">
                <span v-if="row.probability.adjust_pp" class="prob-boost">
                  +{{ Math.round(row.probability.adjust_pp * 100) }}pp
                </span>
                {{ row.probability.samples }} 次
                {{ row.probability.scope === 'pool' ? '（全品种）' : '（本品种）' }}
                · 均值 {{ signedPct(row.probability.avg_return) }}
              </div>
            </div>
            <span v-else class="muted">样本不足</span>
          </template>
        </el-table-column>

        <el-table-column label="收盘" width="90">
          <template #default="{ row }">
            <span class="close-value">{{ row.close }}</span>
          </template>
        </el-table-column>

        <el-table-column label="数据时间（日 / 时）" width="130">
          <template #default="{ row }">
            <div class="asof-cell">
              <span>{{ row.as_of_daily }}</span>
              <span :class="['asof-hourly', hourlyBehind(row) ? 'asof-behind' : '']">
                时 {{ hourlyLabel(row) }}
              </span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="操作" width="100" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click.stop="openDetail(row)">
              查看图形
            </el-button>
          </template>
        </el-table-column>

        <template #empty>
          <div class="empty-hint">
            {{ snapshot.generated_at ? '当前筛选条件下没有品种，可关闭「仅看命中」查看全部' : '暂无数据，请先刷新判断' }}
          </div>
        </template>
      </el-table>

      <div v-if="snapshot.generated_at" class="table-foot">
        共 {{ snapshot.items.length }} 个品种，命中形态 {{ stats.hit }} 个。
        概率来自历史回放：同一形态每次「首次出现」计一次样本，统计其后
        {{ snapshot.horizon }} 个交易日按判断方向运行的比例；
        本品种样本少于 8 次时自动改用全品种同形态样本。
        60 分钟K仅能取到近一年左右，历史较短，结果仅供参考。
      </div>
      </el-card>
      </el-tab-pane>

      <el-tab-pane label="我的盯盘" name="monitor" lazy>
        <PositionMonitor :symbols="snapshot.items" />
      </el-tab-pane>
    </el-tabs>

    <!-- 品种详情：形态说明 + 复盘图 -->
    <el-drawer
      v-model="drawerVisible"
      :title="drawerTitle"
      size="72%"
      destroy-on-close
      class="position-drawer"
    >
      <div v-loading="detailLoading" class="drawer-body">
        <template v-if="detail">
          <div class="detail-tags">
            <el-tag :type="trendType(detail.trend.daily_trend)" size="small">
              日K {{ detail.trend.daily_trend }}
            </el-tag>
            <el-tag :type="trendType(detail.trend.hourly_trend)" size="small">
              小时K {{ detail.trend.hourly_trend }}
            </el-tag>
            <el-tag :type="biasType(detail.position.bias)" size="small" effect="dark">
              {{ detail.position.bias }}
            </el-tag>
            <el-tag
              v-if="detail.track?.quality_adjusted || detail.position.quality"
              type="warning"
              size="small"
              effect="plain"
            >
              位置质量 {{ detail.track?.quality_adjusted || detail.position.quality }}
            </el-tag>
            <span class="detail-close">
              收盘 {{ detail.close.daily }} / {{ detail.close.hourly }}（日 / 时）
            </span>
            <span class="detail-close">
              数据截至 {{ detail.as_of.daily }} / {{ detail.as_of.hourly }}（日 / 时）
            </span>
          </div>

          <div class="panel">
            <div class="panel-title">趋势假设与证伪</div>
            <TrendProofPanel :proof="detail.proof" />
          </div>

          <el-row :gutter="16" class="detail-row">
            <el-col :span="10">
              <div class="panel">
                <div class="panel-title">
                  {{ detail.track ? '当前判断（跟踪中）' : '符合条件' }}
                </div>
                <div class="panel-strong">
                  {{ detail.position.name }}
                </div>
                <div v-if="detail.track && detail.track.entry_name !== detail.position.name"
                     class="muted track-current">
                  跟踪入场（{{ detail.track.entry_date }}）：{{ detail.track.entry_name }}
                </div>
                <ul class="reason-list">
                  <li v-for="(reason, idx) in detail.position.reasons" :key="idx">{{ reason }}</li>
                </ul>
              </div>
            </el-col>
            <el-col :span="14">
              <div class="panel">
                <div class="panel-title">
                  后续走势概率（{{ detail.probability.horizon }} 个交易日）
                </div>
                <template v-if="detail.probability.samples">
                  <div class="detail-prob">
                    <span :class="['detail-prob-value', biasClass(detail.position.bias)]">
                      {{ probPercentNum(detail, detail.position.bias) }}%
                    </span>
                    <div class="detail-prob-meta">
                      <div>{{ probLabel(detail, detail.position.bias) }}</div>
                      <div class="muted">
                        样本 {{ detail.probability.samples }} 次（{{ scopeText(detail.probability) }}）
                      </div>
                      <div class="muted">
                        平均收益 {{ signedPct(detail.probability.avg_return) }} ·
                        上涨占比 {{ pct(detail.probability.up_rate) }}
                      </div>
                    </div>
                  </div>
                  <el-alert
                    v-if="!detail.probability.reliable"
                    type="warning"
                    :closable="false"
                    show-icon
                    class="small-alert"
                  >
                    <template #title>样本少于 8 次，概率仅供参考</template>
                  </el-alert>
                </template>
                <div v-else class="muted">历史样本不足，暂无法给出概率</div>
              </div>
            </el-col>
          </el-row>

          <div v-if="detail.track" class="panel">
            <div class="panel-title">
              命中跟踪验证
              <span class="muted chart-hint">
                {{ detail.track.status === 'confirmed' ? '已获强化确认' : '观察中' }}
              </span>
            </div>
            <div class="track-grid">
              <div class="track-item">
                <span>入场日期</span><b>{{ detail.track.entry_date }}</b>
              </div>
              <div class="track-item">
                <span>入场收盘</span><b>{{ detail.track.entry_close }}</b>
              </div>
              <div class="track-item">
                <span>跟踪天数</span>
                <b>{{ detail.track.days_tracked }} / {{ detail.track.horizon }} 日</b>
              </div>
              <div class="track-item">
                <span>强化确认</span><b>{{ detail.track.confirmed }} 次</b>
              </div>
              <div class="track-item">
                <span>顺向最大</span>
                <b class="up">{{ signedPct((detail.track.max_favorable_pct || 0) / 100) }}</b>
              </div>
              <div class="track-item">
                <span>逆向最大</span>
                <b class="down">{{ signedPct((detail.track.max_adverse_pct || 0) / 100) }}</b>
              </div>
              <div class="track-item">
                <span>质量变化</span>
                <b>{{ detail.track.entry_quality || '—' }} → {{ detail.track.quality_adjusted || '—' }}</b>
              </div>
              <div class="track-item">
                <span>概率加成</span>
                <b>{{ detail.track.adjust_pp ? `+${Math.round(detail.track.adjust_pp * 100)} 个百分点` : '暂无' }}</b>
              </div>
            </div>
            <div class="muted track-note">
              入场后观察 {{ detail.track.horizon }} 个交易日：顺向每推进约 1 个 ATR 记一次强化确认（最多 3 次），
              质量与走势概率随确认上调；逆向超过约 1.2 个 ATR、方向反转或结构破坏时移除。
            </div>
          </div>

          <div class="panel chart-panel">
            <div class="panel-title">
              日K / 小时K 复盘图
              <span class="muted chart-hint">点击图片可放大查看</span>
            </div>
            <el-image
              :src="chartUrl"
              fit="contain"
              class="chart-img"
              :preview-src-list="[chartUrl]"
              :initial-index="0"
              hide-on-click-modal
            >
              <template #placeholder>
                <div class="chart-loading">
                  <el-icon class="is-loading"><Loading /></el-icon>
                  正在生成图表，首次打开需要几秒…
                </div>
              </template>
              <template #error>
                <div class="chart-loading">图表生成失败，请确认该品种行情数据是否完整</div>
              </template>
            </el-image>
          </div>

          <div class="panel">
            <div class="panel-title">关键价位</div>
            <div class="level-grid">
              <div v-for="(value, key) in levelEntries" :key="key" class="level-item">
                <span class="level-name">{{ levelLabel(key) }}</span>
                <span class="level-value">{{ value }}</span>
              </div>
              <div v-if="!Object.keys(levelEntries).length" class="muted">无</div>
            </div>
          </div>
        </template>
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import { positionApi } from '@/api'
import PositionMonitor from '@/components/PositionMonitor.vue'
import TrendProofPanel from '@/components/TrendProofPanel.vue'

const activeTab = ref('snapshot')
const snapshot = ref({
  generated_at: null,
  horizon: 5,
  stats: { total: 0, hit: 0, bull: 0, bear: 0, range: 0, falsified: 0, weakened: 0 },
  items: [],
  failed: {},
})
const loading = ref(false)
const refreshing = ref(false)
const task = ref(null)
const keyword = ref('')
const biasFilter = ref('')
const qualityFilter = ref('')
const proofFilter = ref('')
const minProb = ref(null)
const onlyHit = ref(true)

const drawerVisible = ref(false)
const detailLoading = ref(false)
const detail = ref(null)
const chartUrl = ref('')
const currentSymbol = ref('')

let pollTimer = null

const stats = computed(() => snapshot.value.stats || { total: 0, hit: 0, bull: 0, bear: 0, range: 0, falsified: 0 })
const failedList = computed(() => Object.keys(snapshot.value.failed || {}))

const filteredItems = computed(() => {
  const kw = keyword.value.trim().toUpperCase()
  const minProbValue = minProb.value > 0 ? minProb.value : 0
  // 选择「证伪状态」时忽略「仅看命中」，避免未命中但已证伪的品种被隐藏
  const onlyHitEnabled = onlyHit.value && !proofFilter.value
  return (snapshot.value.items || []).filter((row) => {
    if (onlyHitEnabled && !row.hit) return false
    if (biasFilter.value && row.bias !== biasFilter.value) return false
    if (qualityFilter.value && row.quality !== qualityFilter.value) return false
    if (proofFilter.value && (row.proof_status || 'none') !== proofFilter.value) return false
    if (minProbValue) {
      // 概率筛选针对列表里展示的「后续走势概率」；无样本的品种不满足阈值
      if (!row.probability?.samples) return false
      if (probPercentNum(row) < minProbValue) return false
    }
    if (kw && !`${row.symbol}${row.name}`.toUpperCase().includes(kw)) return false
    return true
  })
})

const drawerTitle = computed(() => {
  const row = detail.value
  if (!row) return currentSymbol.value
  return `${row.symbol} ${row.name}（${row.contract}） · ${row.position.name}`
})

const levelEntries = computed(() => {
  const levels = detail.value?.position?.levels || {}
  return Object.fromEntries(
    Object.entries(levels).filter(([, v]) => v !== null && v !== undefined && v !== '')
  )
})

// ---------- 展示辅助 ----------
const LEVEL_LABELS = {
  ema5_daily: '日5EMA', ema10_daily: '日10EMA', ema20_daily: '日20EMA',
  ema5_hourly: '小时5EMA', ema10_hourly: '小时10EMA', ema20_hourly: '小时20EMA',
  swing_high: '波段高点', swing_low: '波段低点',
  neckline: '颈线', neckline_2: '颈线2', w_neckline: 'W颈线', m_neckline: 'M颈线',
  box_high: '箱体上沿', box_low: '箱体下沿', box_mid: '箱体中轴',
  range_high: '区间上沿', range_low: '区间下沿',
  low1: '低点1', low2: '低点2', high1: '高点1', high2: '高点2',
  w_low1: 'W低点1', w_low2: 'W低点2', m_high1: 'M高点1', m_high2: 'M高点2',
  close_daily: '日收盘', close_hourly: '小时收盘', close: '当前收盘',
}

function levelLabel(key) {
  return LEVEL_LABELS[key] || key
}

function trendType(trend) {
  if (trend === '多头') return 'danger'
  if (trend === '空头') return 'success'
  return 'info'
}

function biasType(bias) {
  if (bias === '偏多') return 'danger'
  if (bias === '偏空') return 'success'
  return 'info'
}

function biasClass(bias) {
  if (bias === '偏多') return 'up'
  if (bias === '偏空') return 'down'
  return 'neutral'
}

function biasColor(bias) {
  if (bias === '偏多') return '#f56c6c'
  if (bias === '偏空') return '#67c23a'
  return '#909399'
}

function rowClassName({ row }) {
  if (row.proof_status === 'falsified') return 'hit-row falsified-row'
  return row.hit ? 'hit-row' : ''
}

const PROOF_META = {
  active: { label: '成立', type: 'success' },
  weakened: { label: '预警', type: 'warning' },
  falsified: { label: '已证伪', type: 'danger' },
  expired: { label: '已过期', type: 'info' },
  none: { label: '无假设', type: 'info' },
}
const PROOF_TF = { daily: '日K', hourly: '小时K' }
const PROOF_DIR = { long: '多', short: '空' }

function proofMeta(row) {
  const status = row.proof_status || 'none'
  const meta = PROOF_META[status] || PROOF_META.none
  const timeframe = row.proof_timeframe ? PROOF_TF[row.proof_timeframe] || row.proof_timeframe : ''
  const direction = row.proof_direction ? PROOF_DIR[row.proof_direction] || row.proof_direction : ''
  return {
    ...meta,
    tf: timeframe ? `${timeframe}${direction}` : '—',
  }
}

function proofTooltip(row) {
  const proof = row.proof || {}
  const hyp = proof.hypothesis || {}
  const action = proof.action || {}
  const lines = [row.proof_summary || '无趋势假设']
  if (hyp.established_at) lines.push(`成立：${hyp.established_at}${hyp.established_close != null ? ` @ ${hyp.established_close}` : ''}`)
  if (hyp.falsified_at) lines.push(`证伪：${hyp.falsified_at}`)
  if (proof.evidence_strength) lines.push(`证据强度：${proof.evidence_strength}`)
  if (action.label) lines.push(`动作建议：${action.label}${action.reverse_ready ? '（反手条件已满足）' : ''}`)
  return lines.join('\n')
}

function pct(value) {
  if (value === null || value === undefined) return '—'
  return `${(value * 100).toFixed(0)}%`
}

function signedPct(value) {
  if (value === null || value === undefined) return '—'
  const v = value * 100
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
}

function probPercentNum(row, bias = row.bias) {
  const p = row.probability || {}
  if (!p.samples) return 0
  // 跟踪确认后的概率已由后端合成在 final 字段
  if (p.final !== null && p.final !== undefined) return Math.round(p.final * 100)
  if (!p.directional) return Math.round((p.up_rate ?? 0) * 100)
  const raw = p.win_rate ?? (bias === '偏空' ? 1 - (p.up_rate ?? 0) : p.up_rate ?? 0)
  return Math.round(raw * 100)
}

function probLabel(row, bias = row.bias) {
  const p = row.probability || {}
  const dir = p.directional ? (bias === '偏空' ? '下跌' : '上涨') : '上涨'
  return `${dir}概率`
}

function conditionTitle(row) {
  if (row.track) {
    return `${row.track.summary}\n当前判断：${row.position_name}\n${(row.reasons || []).join('\n')}`
  }
  return (row.reasons || []).join('\n')
}

// 跟踪入场形态与当前判断不同时，单独展示入场条件，避免把旧形态误当最新判断
function trackEntryText(row) {
  const track = row.track
  if (!track || !track.entry_name || track.entry_name === row.position_name) return ''
  return `跟踪入场（${track.entry_date}）：${track.entry_name}`
}

// 小时K与日K同一天时只显示时间；跨日（夜盘）或滞后时保留日期便于核对
function hourlyLabel(row) {
  const value = String(row.as_of_hourly || '')
  if (!value) return '—'
  const date = value.slice(0, 10)
  const time = value.slice(11, 16)
  return date === String(row.as_of_daily || '').slice(0, 10) ? time : `${date.slice(5)} ${time}`
}

function hourlyBehind(row) {
  const daily = String(row.as_of_daily || '').slice(0, 10)
  const hourly = String(row.as_of_hourly || '').slice(0, 10)
  return Boolean(daily && hourly && hourly < daily)
}

function scopeText(p) {
  if (p.scope === 'self') return '本品种历史同形态'
  if (p.scope === 'pool') return '全品种同形态'
  return '样本不足'
}

function probTooltip(row) {
  const p = row.probability || {}
  if (!p.samples) return '历史样本不足'
  const adjust = p.adjust_pp
    ? `；跟踪确认加成 +${Math.round(p.adjust_pp * 100)} 个百分点（基准 ${pct(p.win_rate)}）`
    : ''
  return `${scopeText(p)} ${p.samples} 次样本：其后 ${p.horizon} 个交易日` +
    `${p.directional ? (row.bias === '偏空' ? '下跌' : '上涨') : '上涨'}占比 ${pct(p.up_rate)}，` +
    `按判断方向命中 ${pct(p.win_rate)}，平均收益 ${signedPct(p.avg_return)}${adjust}`
}

// ---------- 数据加载 ----------
async function loadSnapshot() {
  loading.value = true
  try {
    snapshot.value = await positionApi.getSnapshot()
  } catch (e) {
    console.error('获取趋势关键位置失败', e)
  } finally {
    loading.value = false
  }
}

async function handleRefresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const res = await positionApi.refresh({ fetch: true })
    task.value = res.task
    ElMessage.info(res.message)
    pollTask(res.task_id)
  } catch (e) {
    refreshing.value = false
  }
}

function pollTask(taskId) {
  clearTimeout(pollTimer)
  pollTimer = setTimeout(async () => {
    try {
      const res = await positionApi.getTask(taskId)
      task.value = res
      if (res.status === 'success') {
        refreshing.value = false
        await loadSnapshot()
        ElMessage.success('判断已更新')
        return
      }
      if (res.status === 'failed') {
        refreshing.value = false
        ElMessage.error(res.error || '刷新失败')
        return
      }
      pollTask(taskId)
    } catch (e) {
      refreshing.value = false
    }
  }, 1500)
}

async function openDetail(row) {
  currentSymbol.value = row.symbol
  drawerVisible.value = true
  detailLoading.value = true
  detail.value = null
  chartUrl.value = positionApi.chartUrl(row.symbol, row.as_of_hourly)
  try {
    detail.value = await positionApi.getDetail(row.symbol)
  } catch (e) {
    console.error('获取品种详情失败', e)
  } finally {
    detailLoading.value = false
  }
}

onMounted(loadSnapshot)
onBeforeUnmount(() => clearTimeout(pollTimer))
</script>

<style scoped>
.overview-row {
  margin-bottom: 16px;
}
.metric-value {
  font-size: 28px;
  font-weight: 700;
  color: #409eff;
}
.metric-value.up {
  color: #f56c6c;
}
.metric-value.down {
  color: #67c23a;
}
.metric-value.neutral {
  color: #909399;
}
.metric-unit {
  font-size: 14px;
  font-weight: 400;
  color: #909399;
  margin-left: 4px;
}
.metric-hint {
  margin-top: 4px;
  font-size: 12px;
  color: #909399;
}
.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.header-left {
  display: flex;
  align-items: baseline;
  gap: 12px;
}
.card-title {
  font-size: 16px;
  font-weight: 600;
}
.update-time {
  font-size: 12px;
  color: #909399;
}
.header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.refresh-progress {
  margin-bottom: 12px;
}
.progress-text {
  font-size: 12px;
  color: #606266;
}
.failed-alert {
  margin-bottom: 12px;
}
.failed-reasons {
  max-height: 150px;
  overflow: auto;
  font-size: 12px;
  line-height: 1.6;
}
.asof-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 12px;
}
.asof-hourly {
  color: #a8abb2;
}
.asof-behind {
  color: #f56c6c;
  font-weight: 600;
}
.position-table {
  cursor: pointer;
}
.position-table :deep(.hit-row) {
  background: #fdf6ec;
}
.position-table :deep(.falsified-row) {
  background: #fef0f0;
}
.position-tabs {
  margin-top: -8px;
}
.position-tabs :deep(.el-tabs__header) {
  margin-bottom: 12px;
}
.proof-tag-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
  align-items: flex-start;
}
.proof-tf {
  font-size: 11px;
  color: #909399;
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
.track-tag {
  margin-top: 4px;
}
.quality-up {
  color: #e6a23c;
  font-weight: 700;
  margin-left: 2px;
}
.prob-boost {
  color: #e6a23c;
  margin-right: 4px;
}
.trend-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  align-items: flex-start;
}
.condition-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.condition-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: #303133;
}
.condition-desc {
  font-size: 12px;
  color: #909399;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.track-entry {
  color: #b88230;
}
.quality {
  font-weight: 600;
}
.quality-强 {
  color: #f56c6c;
}
.quality-中 {
  color: #e6a23c;
}
.quality-弱 {
  color: #909399;
}
.prob-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.prob-main {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: nowrap;
}
.prob-value {
  font-size: 17px;
  font-weight: 700;
  line-height: 1.2;
}
.prob-value.up {
  color: #f56c6c;
}
.prob-value.down {
  color: #67c23a;
}
.prob-value.neutral {
  color: #909399;
}
.prob-label {
  font-size: 12px;
  color: #606266;
  white-space: nowrap;
}
.prob-foot {
  font-size: 11px;
  color: #a8abb2;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.close-value {
  font-weight: 600;
}
.muted {
  color: #a8abb2;
  font-size: 12px;
}
.empty-hint {
  padding: 24px 0;
  color: #909399;
}
.table-foot {
  margin-top: 10px;
  font-size: 12px;
  color: #909399;
  line-height: 1.6;
}
.drawer-body {
  min-height: 240px;
}
.detail-tags {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.detail-close {
  font-size: 12px;
  color: #909399;
}
.detail-row {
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
.panel-strong {
  font-size: 15px;
  font-weight: 700;
  color: #303133;
  margin-bottom: 8px;
}
.chart-hint {
  font-weight: 400;
  margin-left: 8px;
}
.reason-list {
  margin: 0;
  padding-left: 18px;
  color: #606266;
  font-size: 13px;
  line-height: 1.8;
}
.detail-prob {
  display: flex;
  align-items: center;
  gap: 16px;
}
.detail-prob-value {
  font-size: 34px;
  font-weight: 700;
}
.detail-prob-value.up {
  color: #f56c6c;
}
.detail-prob-value.down {
  color: #67c23a;
}
.detail-prob-value.neutral {
  color: #909399;
}
.detail-prob-meta {
  font-size: 13px;
  color: #606266;
  line-height: 1.7;
}
.small-alert {
  margin-top: 8px;
}
.chart-panel {
  padding: 12px 14px 16px;
}
.chart-img {
  width: 100%;
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 4px;
}
/* 完整展示整张复盘图（按宽度铺满、高度自适应），不压缩也不裁切；点击仍可看大图 */
.chart-img :deep(.el-image__inner) {
  display: block;
  width: 100%;
  height: auto;
}
.chart-loading {
  height: 320px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: #909399;
  font-size: 13px;
}
.track-current {
  margin-bottom: 6px;
}
.track-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: 8px;
}
.track-item {
  display: flex;
  justify-content: space-between;
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 4px;
  padding: 6px 10px;
  font-size: 12px;
}
.track-item span {
  color: #909399;
}
.track-item b {
  color: #303133;
}
.track-item b.up {
  color: #f56c6c;
}
.track-item b.down {
  color: #67c23a;
}
.track-note {
  margin-top: 8px;
  line-height: 1.6;
}
.level-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: 8px;
}.level-item {
  display: flex;
  justify-content: space-between;
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 4px;
  padding: 6px 10px;
  font-size: 12px;
}
.level-name {
  color: #909399;
}
.level-value {
  font-weight: 600;
  color: #303133;
}
</style>

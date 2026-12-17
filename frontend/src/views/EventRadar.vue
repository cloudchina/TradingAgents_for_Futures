<template>
  <div class="event-radar">
    <!-- 概览 -->
    <el-row :gutter="16" class="overview-row">
      <el-col :span="6">
        <el-card shadow="hover">
          <template #header><span>📰 新闻归档</span></template>
          <div class="metric-value">{{ statsData.articles || 0 }}</div>
          <div class="metric-hint">新闻联播 · 快讯 · 见闻 · GDELT</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover">
          <template #header><span>📌 事件节点</span></template>
          <div class="metric-value">{{ statsData.events || 0 }}</div>
          <div class="metric-hint">近 5 个交易日 · 强冲击冻结置顶</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover">
          <template #header><span>🧭 覆盖主题</span></template>
          <div class="metric-value">{{ topics.length }}</div>
          <div class="metric-hint">{{ topicNames || '暂无主题配置' }}</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover">
          <template #header><span>🕒 最近入库</span></template>
          <div class="metric-time" :title="lastHarvestedRaw">{{ lastHarvested }}</div>
          <div class="metric-hint">重复采集自动去重</div>
        </el-card>
      </el-col>
    </el-row>

    <el-card class="main-card">
      <template #header>
        <div class="card-header">
          <div class="header-left">
            <span class="card-title">📡 事件雷达</span>
            <span class="update-time">事件 → 品种传导 · 阶段与强度</span>
          </div>
          <div class="header-actions">
            <el-select
              v-model="topicFilter"
              placeholder="主题"
              clearable
              style="width: 156px"
              @change="loadAll"
            >
              <el-option v-for="t in topics" :key="t.id" :label="t.name" :value="t.id" />
            </el-select>
            <el-select
              v-model="symbolFilter"
              placeholder="品种"
              clearable
              filterable
              style="width: 136px"
              @change="loadAll"
            >
              <el-option
                v-for="v in varietyOptions"
                :key="v.symbol"
                :label="`${v.symbol} ${v.name}`"
                :value="v.symbol"
              />
            </el-select>
            <el-select v-model="stageFilter" placeholder="阶段" clearable style="width: 100px">
              <el-option label="升级" value="escalate" />
              <el-option label="缓和" value="ease" />
              <el-option label="中性" value="neutral" />
            </el-select>
            <el-input
              v-model="keyword"
              placeholder="关键词 / 事件"
              clearable
              style="width: 170px"
              @keyup.enter="loadAll"
            >
              <template #prefix><el-icon><Search /></el-icon></template>
            </el-input>
            <el-button type="primary" plain :loading="loading" @click="loadAll">
              <el-icon><Search /></el-icon> 查询
            </el-button>
            <el-button :loading="taskRunning" @click="handleRefresh">
              <el-icon><Refresh /></el-icon> 采集最新
            </el-button>
            <el-button :loading="taskRunning" @click="handleImpact">
              <el-icon><TrendCharts /></el-icon> 计算影响
            </el-button>
            <el-button :loading="taskRunning" @click="handleEnrich">
              <el-icon><MagicStick /></el-icon> 生成摘要
            </el-button>
          </div>
        </div>
      </template>

      <el-progress
        v-if="taskRunning && task"
        :percentage="task.progress?.percent || 0"
        :stroke-width="8"
        striped
        striped-flow
        class="refresh-progress"
      >
        <span class="progress-text">{{ task.progress?.message }}</span>
      </el-progress>

      <el-alert
        v-if="!taskRunning && !events.length && !loading"
        type="info"
        :closable="false"
        show-icon
        class="empty-alert"
      >
        <template #title>
          还没有事件数据。点击右上角「采集最新」拉取近 7 天新闻；首次建库可在 backend 目录执行
          <code>python run_news_collect.py --days 90</code>。
        </template>
      </el-alert>

      <!-- 强冲击冻结区：下方列表滚动时保持不动（类似 Excel 冻结首行） -->
      <div v-if="pinnedEvents.length" class="pinned-block">
        <div class="pinned-head">
          <span class="pinned-title">📌 强冲击冻结</span>
          <span class="pinned-hint">
            最近 5 个交易日内强度 ≥4（事件后波动 ≥3%）的事件，共 {{ pinnedEvents.length }} 条
          </span>
        </div>
        <el-table
          :data="pinnedEvents"
          size="small"
          border
          class="event-table pinned-table"
          @row-click="openDetail"
        >
          <el-table-column label="日期" width="104" prop="date" />
          <el-table-column label="主题" width="150">
            <template #default="{ row }">
              <el-tag size="small" effect="plain">{{ row.topic_name }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="强度" width="150">
            <template #default="{ row }">
              <div class="strength-cell" :title="row.pin_reason || ''">
                <span class="strength">
                  <i v-for="n in 5" :key="n" :class="['dot', { on: n <= row.strength }]" />
                </span>
                <span class="move-pct">{{ row.move_pct }}%</span>
                <span v-if="row.driver_symbol" class="driver-symbol">
                  {{ row.driver_symbol }}
                </span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="事件" min-width="330">
            <template #default="{ row }">
              <div class="event-title">{{ row.title }}</div>
              <div v-if="row.summary" class="event-summary">{{ row.summary }}</div>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="76" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" @click.stop="openDetail(row)">详情</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>

      <el-table
        v-loading="loading"
        :data="scrollEvents"
        size="small"
        border
        highlight-current-row
        max-height="520"
        class="event-table"
        @row-click="openDetail"
      >
        <el-table-column label="日期" width="104" prop="date" />

        <el-table-column label="主题" width="150">
          <template #default="{ row }">
            <el-tag size="small" effect="plain">{{ row.topic_name }}</el-tag>
          </template>
        </el-table-column>

        <el-table-column label="阶段" width="78">
          <template #default="{ row }">
            <el-tag size="small" :type="stageType(row.stage)">{{ row.stage_label }}</el-tag>
          </template>
        </el-table-column>

        <el-table-column
          label="强度"
          width="150"
          sortable
          :sort-by="(row) => row.move_pct || 0"
        >
          <template #default="{ row }">
            <div
              v-if="row.strength > 0"
              class="strength-cell"
              :title="`事件后 ${row.strength_days || 1} 个交易日最大波动 ${row.move_pct}%${row.driver_symbol ? '，由 ' + row.driver_symbol + ' ' + (row.driver_name || '') + ' 驱动' : ''}`"
            >
              <span class="strength">
                <i v-for="n in 5" :key="n" :class="['dot', { on: n <= row.strength }]" />
              </span>
              <span class="move-pct">{{ row.move_pct }}%</span>
              <span v-if="row.driver_symbol" class="driver-symbol">
                {{ row.driver_symbol }}
              </span>
            </div>
            <el-tooltip v-else content="事件后交易日不足或行情缺失，暂无法评估强度">
              <el-tag size="small" type="info" effect="plain">待观察</el-tag>
            </el-tooltip>
          </template>
        </el-table-column>

        <el-table-column label="事件" min-width="330">
          <template #default="{ row }">
            <div class="event-title">
              {{ row.title }}
            </div>
            <div v-if="row.summary" class="event-summary">{{ row.summary }}</div>
          </template>
        </el-table-column>

        <el-table-column label="涉及品种" min-width="190">
          <template #default="{ row }">
            <div class="variety-cell">
              <el-tag
                v-for="v in row.varieties.slice(0, 3)"
                :key="v.symbol"
                size="small"
                :type="directionType(v.direction)"
                effect="plain"
              >
                {{ v.symbol }}
              </el-tag>
              <span v-if="row.varieties.length > 3" class="muted">
                +{{ row.varieties.length - 3 }}
              </span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="报道" width="76">
          <template #default="{ row }">
            <span class="muted">{{ row.article_count }} 篇</span>
          </template>
        </el-table-column>

        <el-table-column label="原文" width="72">
          <template #default="{ row }">
            <a
              v-if="row.lead_url"
              :href="row.lead_url"
              target="_blank"
              rel="noopener"
              @click.stop
            >查看</a>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>

        <el-table-column label="操作" width="76" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click.stop="openDetail(row)">详情</el-button>
          </template>
        </el-table-column>

        <template #empty>
          <div class="empty-hint">当前筛选条件下没有事件，可调整时间窗、主题或阶段</div>
        </template>
      </el-table>

      <div v-if="events.length" class="table-foot">
        列表只展示最近 5 个交易日的事件，更早的事件不再保留。
        其中强度达到 4 档（事件后波动 ≥3%）的强冲击事件冻结在顶部：下方列表滚动时置顶区保持不动，
        置顶区按强度与波动幅度筛选（最多 10 条）并按日期倒序展示。
        强度取事件后 1 个交易日（海外事件考虑时差取 2 个）波动最大的映射品种，初始以主题配置首位
        为核心，其它品种波动更大时自动替换，强度列标签即实际驱动品种。
        阶段按事件文本中的升级 / 缓和词频判定；强度按事件后 1 个交易日（海外事件考虑时差取 2 个）
        核心品种的最大波动分档（≥5% 为最高，≥3% / ≥2% / ≥1% 依次递减）。
        影响起始交易日按发布时间判定：15:00 前（含开盘前与盘中）算当日，15:00 后顺延至下一交易日；
        其它品种的实际波动在详情中逐条展示，行情数据不足时显示「待观察」。
      </div>
    </el-card>

    <!-- 事件详情 -->
    <el-drawer
      v-model="drawerVisible"
      :title="drawerTitle"
      size="62%"
      destroy-on-close
    >
      <div v-if="currentEvent" class="drawer-body">
        <div class="detail-tags">
          <el-tag :type="stageType(currentEvent.stage)">{{ currentEvent.stage_label }}</el-tag>
          <el-tag effect="plain">{{ currentEvent.topic_name }}</el-tag>
          <el-tag effect="plain" :type="currentEvent.origin === 'overseas' ? 'warning' : 'info'">
            {{ currentEvent.origin === 'overseas' ? '海外事件' : '国内事件' }}
          </el-tag>
          <span class="strength-label">
            <template v-if="currentEvent.strength">
              强度 {{ currentEvent.strength }}/5 · 冲击 {{ currentEvent.strength_days || 1 }} 日
            </template>
            <template v-else>强度待观察</template>
          </span>
          <span class="muted">{{ currentEvent.article_count }} 篇报道</span>
          <span v-if="currentEvent.updated_at" class="muted">
            摘要更新 {{ currentEvent.updated_at }}
          </span>
        </div>

        <div class="panel">
          <div class="panel-title">事件摘要</div>
          <p v-if="currentEvent.summary" class="summary-text">{{ currentEvent.summary }}</p>
          <el-alert
            v-else
            type="info"
            :closable="false"
            show-icon
            title="暂无摘要。点击右上角「生成摘要」由 LLM 生成；模型不可用时不生成，也不影响其它功能。"
          />
          <ul v-if="currentEvent.key_points?.length" class="points">
            <li v-for="(point, index) in currentEvent.key_points" :key="index">{{ point }}</li>
          </ul>
        </div>

        <div class="panel">
          <div class="panel-title">
            品种传导
            <span class="muted panel-hint">方向为事件性质对应的常见反应，非交易建议</span>
          </div>
          <el-table :data="currentEvent.varieties" size="small" border max-height="320">
            <el-table-column label="品种" width="130">
              <template #default="{ row }">
                <b>{{ row.symbol }}</b>
                <span class="muted"> {{ row.name }}</span>
              </template>
            </el-table-column>
            <el-table-column label="方向" width="86">
              <template #default="{ row }">
                <el-tag size="small" :type="directionType(row.direction)">
                  {{ directionLabel(row.direction) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="滞后" width="76">
              <template #default="{ row }">
                <span class="muted">{{ row.lag_days }} 天</span>
              </template>
            </el-table-column>
            <el-table-column label="传导渠道" prop="channel" min-width="220" />
          </el-table>
        </div>

        <div class="panel">
          <div class="panel-title">
            实际走势（事件后 {{ currentEvent.impact_window || 5 }} 个交易日）
            <span class="muted panel-hint">
              <template v-if="currentEvent.move_pct">
                冲击 {{ currentEvent.strength_days || 1 }} 日最大波动 {{ currentEvent.move_pct }}%
                <template v-if="currentEvent.driver_symbol">
                  （{{ currentEvent.driver_symbol }} {{ currentEvent.driver_name }} 驱动）
                </template>
                · 发布 {{ (currentEvent.first_published_at || '').slice(5, 16) || '—' }}
                · 入场 {{ currentEvent.impact_date }}
              </template>
              <template v-else>行情数据不足，等待后续交易日</template>
            </span>
          </div>
          <el-table
            v-if="currentEvent.impacts.length"
            :data="currentEvent.impacts"
            size="small"
            border
            max-height="320"
          >
            <el-table-column label="品种" width="140">
              <template #default="{ row }">
                <b>{{ row.symbol }}</b>
                <span class="muted"> {{ row.name }}</span>
                <el-tag v-if="row.driver" size="small" type="warning" effect="plain">
                  驱动
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="首日" width="82">
              <template #default="{ row }">
                <span :class="signedClass(row.ret_1d)">{{ pct(row.ret_1d) }}</span>
              </template>
            </el-table-column>
            <el-table-column :label="`冲击${currentEvent.strength_days || 1}日`" width="96">
              <template #default="{ row }">{{ pct(row.reaction_move) }}</template>
            </el-table-column>
            <el-table-column label="最大单日" width="92">
              <template #default="{ row }">{{ pct(row.max_abs_ret) }}</template>
            </el-table-column>
            <el-table-column label="区间累计" width="92">
              <template #default="{ row }">
                <span :class="signedClass(row.cum_ret)">{{ pct(row.cum_ret) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="波动比" width="80">
              <template #default="{ row }">{{ ratio(row.vol_ratio) }}</template>
            </el-table-column>
            <el-table-column label="方向命中" width="96">
              <template #default="{ row }">
                <el-tag v-if="row.direction_hit === 1" size="small" type="success" effect="plain">
                  命中
                </el-tag>
                <el-tag v-else-if="row.direction_hit === 0" size="small" type="info" effect="plain">
                  未中
                </el-tag>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="86">
              <template #default="{ row }">
                <el-tag v-if="row.status === 'ok'" size="small" type="success" effect="plain">
                  完整
                </el-tag>
                <el-tag v-else size="small" type="info" effect="plain">待观察</el-tag>
              </template>
            </el-table-column>
          </el-table>
          <el-alert
            v-else
            type="info"
            :closable="false"
            show-icon
            title="该事件还没有行情影响数据，点击右上角「计算影响」生成。"
          />
        </div>

        <div class="panel">
          <div class="panel-title">
            同类事件统计
            <span class="muted panel-hint">近 365 天 · 按品种汇总</span>
          </div>
          <el-table v-loading="impactStatsLoading" :data="impactStats.slice(0, 8)" size="small" border>
            <el-table-column label="品种" width="122">
              <template #default="{ row }">
                <b>{{ row.symbol }}</b>
                <span class="muted"> {{ row.name }}</span>
              </template>
            </el-table-column>
            <el-table-column label="样本" width="72">
              <template #default="{ row }">{{ row.samples }}</template>
            </el-table-column>
            <el-table-column label="平均冲击波动" width="126">
              <template #default="{ row }">{{ row.avg_reaction }}%</template>
            </el-table-column>
            <el-table-column label="平均5日累计" width="112">
              <template #default="{ row }">
                <span :class="signedClass(row.avg_cum)">{{ row.avg_cum }}%</span>
              </template>
            </el-table-column>
            <el-table-column label="方向命中率" min-width="120">
              <template #default="{ row }">
                <span v-if="row.hit_rate !== null">
                  {{ (row.hit_rate * 100).toFixed(0) }}%（{{ row.judged }} 次）
                </span>
                <span v-else class="muted">双向/未判定</span>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="!impactStatsLoading && !impactStats.length" class="muted stats-empty">
            暂无同类事件统计，先点击「计算影响」
          </div>
        </div>

        <div class="panel">
          <div class="panel-title">相关报道（{{ currentEvent.articles.length }}）</div>
          <div v-for="a in currentEvent.articles" :key="a.url + a.title" class="article-row">
            <a :href="a.url" target="_blank" rel="noopener" class="article-title">
              {{ a.title }}
            </a>
            <div class="muted article-meta">{{ sourceLabel(a.source) }} · {{ a.published_at }}</div>
          </div>
          <div v-if="!currentEvent.articles.length" class="muted">暂无原文链接</div>
        </div>

        <div class="panel">
          <div class="panel-title">
            同主题时间线
            <span class="muted panel-hint">近 180 天，共 {{ timeline.length }} 个节点</span>
          </div>
          <el-timeline v-loading="timelineLoading">
            <el-timeline-item
              v-for="item in timeline"
              :key="item.id"
              :timestamp="item.date"
              :type="timelineType(item)"
              placement="top"
            >
              <div :class="['timeline-item', { active: item.id === currentEvent.id }]">
                <div class="timeline-title">{{ item.title }}</div>
                <div class="timeline-meta">
                  <el-tag size="small" :type="stageType(item.stage)" effect="plain">
                    {{ item.stage_label }}
                  </el-tag>
                  <span class="muted">{{ item.article_count }} 篇 · 强度 {{ item.strength }}</span>
                </div>
              </div>
            </el-timeline-item>
          </el-timeline>
          <div v-if="!timelineLoading && !timeline.length" class="muted">暂无同主题历史节点</div>
        </div>
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import { eventApi } from '@/api'

const days = ref(90)
const topicFilter = ref('')
const symbolFilter = ref('')
const stageFilter = ref('')
const keyword = ref('')
const loading = ref(false)

const events = ref([])
const topics = ref([])
const statsData = ref({ articles: 0, events: 0, by_source: {} })

const task = ref(null)
const taskRunning = ref(false)
let pollTimer = null

const drawerVisible = ref(false)
const currentEvent = ref(null)
const timeline = ref([])
const timelineLoading = ref(false)
const impactStats = ref([])
const impactStatsLoading = ref(false)

const topicNames = computed(() => topics.value.map((t) => t.name).join(' · '))

const varietyOptions = computed(() => {
  const map = new Map()
  topics.value.forEach((topic) => {
    (topic.varieties || []).forEach((v) => {
      if (!map.has(v.symbol)) map.set(v.symbol, { symbol: v.symbol, name: v.name || '' })
    })
  })
  return Array.from(map.values())
})

const lastHarvestedRaw = computed(() => {
  const values = Object.values(statsData.value.by_source || {})
    .map((item) => item.last)
    .filter(Boolean)
  return values.length ? values.sort().slice(-1)[0] : '—'
})

const lastHarvested = computed(() =>
  lastHarvestedRaw.value !== '—' ? lastHarvestedRaw.value.slice(5, 16) : '—'
)

const filteredEvents = computed(() =>
  events.value.filter((item) => !stageFilter.value || item.stage === stageFilter.value)
)
// 强冲击事件单独冻结在顶部，下方列表独立滚动
const pinnedEvents = computed(() => filteredEvents.value.filter((item) => item.pinned))
const scrollEvents = computed(() => filteredEvents.value.filter((item) => !item.pinned))

const drawerTitle = computed(() =>
  currentEvent.value
    ? `${currentEvent.value.topic_name} · ${currentEvent.value.date}`
    : '事件详情'
)

async function loadAll() {
  loading.value = true
  try {
    const params = { limit: 100 }
    if (topicFilter.value) params.topic = topicFilter.value
    if (symbolFilter.value) params.symbol = symbolFilter.value
    if (keyword.value.trim()) params.q = keyword.value.trim()
    const [listRes, statsRes, topicsRes] = await Promise.all([
      eventApi.list(params),
      eventApi.stats(),
      eventApi.topics(),
    ])
    events.value = listRes.events || []
    statsData.value = statsRes || {}
    topics.value = topicsRes.topics || []
  } finally {
    loading.value = false
  }
}

async function handleRefresh() {
  await runTask(() => eventApi.refresh({ days: 7 }), '采集')
}

async function handleEnrich() {
  await runTask(
    () => eventApi.enrich({ days: days.value, limit: 20 }),
    '摘要生成'
  )
}

async function handleImpact() {
  await runTask(
    () => eventApi.impact({ days: days.value, window: 5, refresh: false }),
    '影响计算'
  )
}

async function runTask(submit, label) {
  if (taskRunning.value) return
  try {
    const res = await submit()
    task.value = res.task
    taskRunning.value = true
    if (res.already_running) ElMessage.info(res.message)
    if (pollTimer) clearInterval(pollTimer)
    pollTimer = setInterval(() => pollTask(res.task_id, label), 1500)
  } catch (e) {
    taskRunning.value = false
  }
}

async function pollTask(taskId, label) {
  try {
    const current = await eventApi.getTask(taskId)
    task.value = current
    if (current.status === 'running' || current.status === 'pending') return

    clearInterval(pollTimer)
    pollTimer = null
    taskRunning.value = false
    await loadAll()

    if (current.status === 'failed') {
      ElMessage.error(current.error || `${label}失败`)
      return
    }
    const stats = current.stats || {}
    if (stats.error) {
      ElMessage.warning(`${label}完成，但部分失败：${stats.error}`)
    } else if (label === '摘要生成') {
      ElMessage.success(`摘要完成：成功 ${stats.updated || 0} 条，失败 ${stats.failed || 0} 条`)
    } else if (label === '影响计算') {
      ElMessage.success(
        `影响计算完成：事件 ${stats.events || 0} 个，品种 ${stats.varieties || 0} 个，` +
        `待观察 ${stats.incomplete || 0} 个`
      )
    } else {
      ElMessage.success(`${label}完成：新增 ${stats.inserted || 0} 条新闻`)
    }
  } catch (e) {
    // 单次轮询失败不中断，下次继续
  }
}

async function openDetail(row) {
  currentEvent.value = row
  drawerVisible.value = true
  timeline.value = []
  impactStats.value = []
  timelineLoading.value = true
  impactStatsLoading.value = true
  try {
    const [timelineRes, statsRes] = await Promise.all([
      eventApi.list({ topic: row.topic_id, days: 180, limit: 40, recent_only: false }),
      eventApi.impactStats({ topic: row.topic_id, days: 365 }),
    ])
    timeline.value = timelineRes.events || []
    impactStats.value = statsRes.items || []
  } finally {
    timelineLoading.value = false
    impactStatsLoading.value = false
  }
}

function pct(value) {
  if (value === null || value === undefined) return '—'
  return `${(value * 100).toFixed(2)}%`
}

function ratio(value) {
  if (value === null || value === undefined) return '—'
  return `${Number(value).toFixed(2)}x`
}

function signedClass(value) {
  if (value === null || value === undefined) return ''
  if (value > 0) return 'up'
  if (value < 0) return 'down'
  return ''
}

function stageType(stage) {
  if (stage === 'escalate') return 'danger'
  if (stage === 'ease') return 'success'
  return 'info'
}

function directionType(direction) {
  if (direction === 'long') return 'danger'
  if (direction === 'short') return 'success'
  return 'info'
}

function directionLabel(direction) {
  return { long: '利多', short: '利空', both: '双向' }[direction] || direction
}

function sourceLabel(source) {
  return {
    cctv: '新闻联播',
    wscn: '华尔街见闻',
    gdelt: 'GDELT',
    cls: '财联社',
    em: '东方财富',
    sina: '新浪财经',
  }[source] || source
}

function timelineType(item) {
  if (currentEvent.value && item.id === currentEvent.value.id) return 'primary'
  return stageType(item.stage)
}

onMounted(loadAll)

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
})
</script>

<style scoped>
.event-radar {
  padding: 0;
}
.overview-row {
  margin-bottom: 16px;
  display: flex;
  align-items: stretch;
}
.overview-row .el-col {
  display: flex;
}
.overview-row .el-card {
  width: 100%;
  display: flex;
  flex-direction: column;
}
.overview-row :deep(.el-card__body) {
  flex: 1;
  display: flex;
  flex-direction: column;
}
.metric-value {
  font-size: 26px;
  font-weight: 600;
  color: #303133;
  min-height: 36px;
  display: flex;
  align-items: center;
}
.metric-time {
  font-size: 18px;
  font-weight: 600;
  color: #303133;
  line-height: 1.4;
  white-space: nowrap;
  min-height: 36px;
  display: flex;
  align-items: center;
}
.metric-hint {
  margin-top: auto;
  padding-top: 6px;
  font-size: 12px;
  color: #909399;
  line-height: 1.5;
}
.card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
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
.empty-alert {
  margin-bottom: 12px;
}
.event-title {
  font-weight: 500;
  color: #303133;
  line-height: 1.45;
}
.pinned-block {
  margin-bottom: 12px;
  border: 1px solid #fbc4c4;
  border-radius: 6px;
  overflow: hidden;
}
.pinned-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 8px 12px;
  background: #fef0f0;
  border-bottom: 1px solid #fde2e2;
}
.pinned-title {
  font-size: 13px;
  font-weight: 600;
  color: #f56c6c;
}
.pinned-hint {
  font-size: 12px;
  color: #909399;
}
.driver-tag {
  margin-left: 4px;
}
.driver-symbol {
  margin-left: 4px;
  padding: 0 4px;
  font-size: 11px;
  color: #b88230;
  background: #fdf6ec;
  border-radius: 3px;
}
.event-summary {
  margin-top: 4px;
  font-size: 12px;
  color: #909399;
  line-height: 1.5;
}
.strength {
  display: inline-flex;
  gap: 3px;
}
.strength-cell {
  display: flex;
  align-items: center;
  gap: 6px;
}
.move-pct {
  font-size: 12px;
  color: #909399;
}
.up {
  color: #f56c6c;
}
.down {
  color: #67c23a;
}
.dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #e4e7ed;
  display: inline-block;
}
.dot.on {
  background: #e6a23c;
}
.variety-cell {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}
.muted {
  color: #909399;
}
.table-foot {
  margin-top: 12px;
  font-size: 12px;
  color: #909399;
  line-height: 1.6;
}
.empty-hint {
  padding: 24px 0;
  color: #909399;
}
.drawer-body {
  padding: 0 4px 24px;
}
.detail-tags {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 18px;
}
.strength-label {
  font-size: 13px;
  color: #e6a23c;
}
.panel {
  margin-bottom: 20px;
}
.panel-title {
  font-weight: 600;
  color: #303133;
  margin-bottom: 10px;
}
.panel-hint {
  margin-left: 8px;
  font-size: 12px;
  font-weight: 400;
}
.summary-text {
  margin: 0;
  line-height: 1.75;
  color: #303133;
}
.points {
  margin: 10px 0 0;
  padding-left: 18px;
  color: #606266;
  line-height: 1.8;
}
.article-row {
  padding: 8px 0;
  border-bottom: 1px dashed #ebeef5;
}
.article-row:last-child {
  border-bottom: none;
}
.article-title {
  color: #303133;
  text-decoration: none;
  line-height: 1.5;
}
.article-title:hover {
  color: #409eff;
}
.article-meta {
  margin-top: 3px;
  font-size: 12px;
}
.timeline-item {
  padding: 2px 0;
}
.timeline-item.active .timeline-title {
  color: #409eff;
  font-weight: 600;
}
.timeline-title {
  line-height: 1.5;
  color: #303133;
}
.timeline-meta {
  margin-top: 4px;
  display: flex;
  align-items: center;
  gap: 8px;
}
.stats-empty {
  margin-top: 8px;
  font-size: 12px;
}
</style>

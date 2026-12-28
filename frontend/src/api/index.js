import axios from 'axios'
import { ElMessage } from 'element-plus'

const api = axios.create({
  baseURL: '/api',
  timeout: 120000,
  headers: {
    'Content-Type': 'application/json',
  },
})

// 请求拦截器
api.interceptors.request.use(
  (config) => config,
  (error) => Promise.reject(error)
)

// 响应拦截器
api.interceptors.response.use(
  (response) => response.data,
  (error) => {
    const message = error.response?.data?.detail || error.message || '请求失败'
    ElMessage.error(message)
    return Promise.reject(error)
  }
)

// ====== 系统 API ======
// 🔧 清理(P2)：移除无调用封装 getCommodities / health
export const systemApi = {
  getStatus: () => api.get('/system/status'),
}

// ====== 数据管理 API ======
// 🔧 清理(P2)：移除无调用封装 getDominantContracts（主力合约信息已含于 /data/commodities 行内）
export const dataApi = {
  getStatus: () => api.get('/data/status'),
  // 各模块最新数据日期（轻量接口，供页面展示数据截止日）
  getFreshness: () => api.get('/data/freshness'),
  getCommodities: () => api.get('/data/commodities'),
  refreshDominantContracts: () => api.post('/data/dominant-contracts/refresh'),
  getVarieties: (moduleKey) => api.get(`/data/varieties/${moduleKey}`),
  checkCommodity: (commodity) => api.get(`/data/commodity/${commodity}`),
  // 🔧 修复(C1)：数据更新已任务化——提交后立即返回 task_id，通过 getDataTask 轮询
  updateData: (moduleKey, params = {}) =>
    api.post(`/data/update/${moduleKey}`, null, { params }),
  listDataTasks: () => api.get('/data/tasks'),
  getDataTask: (taskId) => api.get(`/data/tasks/${taskId}`),
  // 【三评 G】全品种批量更新：按品种并发 + 断点续传 + 失败重试（同样是任务化）
  bulkUpdate: (params = {}) => api.post('/data/bulk-update', null, { params }),
  // 失败重试：按（模块 × 品种）失败明细回放，不动已成功的模块
  retryBulkUpdate: (taskId, params = {}) =>
    api.post(`/data/bulk-update/retry/${taskId}`, null, { params }),
}

// ====== LLM 配置 API（运行时热更新，保存后无需重启） ======
export const llmApi = {
  getConfig: () => api.get('/llm/config'),
  saveConfig: (data) => api.put('/llm/config', data),
  test: (data) => api.post('/llm/test', data),
  listModels: (data) => api.post('/llm/models', data),
  reset: () => api.post('/llm/reset'),
}

// ====== 分析 API ======
// 🔧 清理(P2)：移除无调用封装 getProgress / getResult（结果页统一走 status + cache/list）
export const analysisApi = {
  submit: (data) => api.post('/analysis/submit', data),
  getStatus: () => api.get('/analysis/status'),
  listCache: () => api.get('/analysis/cache/list'),
  loadCache: (commodity, date) => api.post(`/analysis/cache/load/${commodity}/${date}`),
  deleteCache: (commodity, date) => api.delete(`/analysis/cache/${commodity}/${date}`),
  generateWordReport: (params) =>
    api.post('/analysis/word-report', null, {
      params,
      responseType: 'blob',
    }),
}

// ====== 记忆体系 API（阶段0/2/4/5） ======
export const memoryApi = {
  health: () => api.get('/memory/health'),
  init: () => api.post('/memory/init'),
  // 数据可用性（阶段0）
  getAvailability: () => api.get('/memory/availability'),
  refreshAvailability: () => api.post('/memory/availability/refresh'),
  // 复盘回填 / 巩固 / 统计（阶段4）
  backfill: (symbols) =>
    api.post('/memory/backfill', null, { params: symbols ? { symbols } : {} }),
  consolidate: (symbol) =>
    api.post('/memory/consolidate', null, { params: symbol ? { symbol } : {} }),
  getStats: (symbol) => api.get('/memory/stats', { params: symbol ? { symbol } : {} }),
  // 品种记忆详情（阶段2+5）
  getSymbol: (symbol) => api.get(`/memory/symbols/${symbol}`),
  getRelations: () => api.get('/memory/relations'),
  refreshRelations: (symbols) =>
    api.post('/memory/relations/refresh', null, { params: symbols ? { symbols } : {} }),
  // 人工记忆
  addNote: (data) => api.post('/memory/note', data),
  listNotes: (symbol) => api.get('/memory/notes', { params: symbol ? { symbol } : {} }),
  deleteNote: (id) => api.delete(`/memory/notes/${id}`),
  // 终态轨迹价格审计复核（分页队列、完整历史与人工决策）
  listPositionTrackAuditReviews: (params = {}) =>
    api.get('/memory/position-track-audits/reviews', { params }),
  getPositionTrackAuditReviewHistory: (auditEventId) =>
    api.get(`/memory/position-track-audits/reviews/${auditEventId}/history`),
  reviewPositionTrackAudit: (auditEventId, data) =>
    api.post(`/memory/position-track-audits/reviews/${auditEventId}`, data),
  // 语义记忆人工覆盖（决策3）
  reviewSemantic: (id, action, reviewer = 'human') =>
    api.post(`/memory/semantics/${id}/review`, { action, reviewer }),
}

// ====== 定时分析 API ======
// 🔧 清理(P2)：移除无调用封装 getStatus（后端亦无 /scheduled/status 路由）
export const scheduledApi = {
  getConfig: () => api.get('/scheduled/config'),
  start: (config) => api.post('/scheduled/start', config),
  stop: () => api.post('/scheduled/stop'),
}

// ====== 趋势关键位置 API ======
// 判断 + 历史回测耗时较长，刷新走后台任务，前端轮询进度
export const positionApi = {
  getSnapshot: () => api.get('/position/snapshot'),
  refresh: (params = {}) => api.post('/position/refresh', null, { params }),
  getTask: (taskId) => api.get(`/position/tasks/${taskId}`),
  getDetail: (symbol) => api.get(`/position/detail/${symbol}`),
  // 图片走 <img src>，此处只负责拼地址
  chartUrl: (symbol, version = '') =>
    `/api/position/chart/${symbol}${version ? `?v=${encodeURIComponent(version)}` : ''}`,
}

// ====== 人工定向盯盘 API（趋势证伪监督） ======
export const positionMonitorApi = {
  list: () => api.get('/position/monitors'),
  precheck: (data) => api.post('/position/monitors/precheck', data),
  create: (data) => api.post('/position/monitors', data),
  get: (id) => api.get(`/position/monitors/${id}`),
  update: (id, data) => api.put(`/position/monitors/${id}`, data),
  remove: (id) => api.delete(`/position/monitors/${id}`),
  evaluate: (id, params = {}) => api.post(`/position/monitors/${id}/evaluate`, null, { params }),
  ack: (id) => api.post(`/position/monitors/${id}/ack`),
  listAlerts: (params = {}) => api.get('/position/monitor-alerts', { params }),
  readAlerts: (data = {}) => api.post('/position/monitor-alerts/read', data),
}

// ====== 事件雷达 API ======
// 采集与摘要生成都是后台任务，前端轮询 getTask
export const eventApi = {
  list: (params = {}) => api.get('/events', { params }),
  topics: () => api.get('/events/topics'),
  articles: (params = {}) => api.get('/events/articles', { params }),
  stats: () => api.get('/events/stats'),
  refresh: (params = {}) => api.post('/events/refresh', null, { params }),
  enrich: (params = {}) => api.post('/events/enrich', null, { params }),
  impact: (params = {}) => api.post('/events/impact', null, { params }),
  impactStats: (params = {}) => api.get('/events/impact/stats', { params }),
  checkIntraday: (params = {}) => api.post('/events/intraday/check', null, { params }),
  listAlerts: (params = {}) => api.get('/events/alerts', { params }),
  readAlerts: (data = {}) => api.post('/events/alerts/read', data),
  getTask: (taskId) => api.get(`/events/tasks/${taskId}`),
}

export default api

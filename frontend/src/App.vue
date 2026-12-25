<template>
  <el-container class="app-container">
    <el-header class="app-header">
      <div class="header-left">
        <el-icon class="logo-icon"><TrendCharts /></el-icon>
        <h1 class="app-title">商品期货 Trading Agents 系统</h1>
        <el-tag size="small" type="info">AI驱动决策</el-tag>
      </div>
      <div class="header-right">
        <SystemStatus />
      </div>
    </el-header>
    <el-container class="app-body">
      <el-aside width="220px" class="app-aside">
        <el-menu
          :default-active="activeMenu"
          router
          class="sidebar-menu"
        >
          <el-menu-item index="/data">
            <el-icon><DataAnalysis /></el-icon>
            <span>数据管理</span>
          </el-menu-item>
          <el-menu-item index="/update">
            <el-icon><Refresh /></el-icon>
            <span>数据更新</span>
          </el-menu-item>
          <el-menu-item index="/analysis">
            <el-icon><Setting /></el-icon>
            <span>分析配置</span>
          </el-menu-item>
          <el-menu-item index="/results">
            <el-icon><Document /></el-icon>
            <span>分析结果</span>
          </el-menu-item>
          <el-menu-item index="/position">
            <el-badge
              :value="monitorUnread"
              :hidden="!monitorUnread"
              :max="9"
              class="menu-badge"
            >
              <el-icon><Aim /></el-icon>
            </el-badge>
            <span>趋势关键位置</span>
          </el-menu-item>
          <el-menu-item index="/events">
            <el-badge
              :value="unreadAlerts"
              :hidden="!unreadAlerts"
              :max="9"
              class="menu-badge"
            >
              <el-icon><Bell /></el-icon>
            </el-badge>
            <span>事件雷达</span>
          </el-menu-item>
          <el-menu-item index="/llm">
            <el-icon><Cpu /></el-icon>
            <span>LLM 配置</span>
          </el-menu-item>
          <el-menu-item index="/memory">
            <el-icon><Collection /></el-icon>
            <span>记忆体系</span>
          </el-menu-item>
        </el-menu>
      </el-aside>
      <el-main class="app-main">
        <router-view v-slot="{ Component }">
          <transition name="fade" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </el-main>
    </el-container>
  </el-container>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElNotification } from 'element-plus'
import SystemStatus from '@/components/SystemStatus.vue'
import { eventApi, positionMonitorApi } from '@/api'

const route = useRoute()
const router = useRouter()
const activeMenu = computed(() => route.path)

const unreadAlerts = ref(0)
const shownAlerts = new Set()
const monitorUnread = ref(0)
const shownMonitorAlerts = new Set()
let alertTimer = null

async function pollAlerts() {
  try {
    const res = await eventApi.listAlerts({ unread: 1, limit: 10 })
    unreadAlerts.value = res.unread || 0
    const fresh = (res.alerts || []).filter((item) => !shownAlerts.has(item.id))
    fresh.slice(0, 3).forEach((alert) => {
      shownAlerts.add(alert.id)
      const instance = ElNotification({
        title: `事件冲击 ${alert.move_pct}%`,
        message: `${alert.symbol} ${alert.symbol_name}：${alert.title}`,
        type: 'warning',
        duration: 0,
        onClick: () => {
          instance.close()
          router.push('/events')
        },
        onClose: async () => {
          try {
            await eventApi.readAlerts({ ids: [alert.id] })
            unreadAlerts.value = Math.max(0, unreadAlerts.value - 1)
          } catch (e) {
            // 标记已读失败不影响下次轮询
          }
        },
      })
    })
  } catch (e) {
    // 轮询失败忽略，下次继续
  }
}

// 人工盯盘提醒：证伪/预警/数据异常先由后端持久化，前端只负责弹窗与角标
async function pollMonitorAlerts() {
  try {
    const res = await positionMonitorApi.listAlerts({ unread: 1, limit: 10 })
    monitorUnread.value = res.unread || 0
    const fresh = (res.alerts || []).filter((item) => !shownMonitorAlerts.has(item.id))
    fresh.slice(0, 3).forEach((alert) => {
      shownMonitorAlerts.add(alert.id)
      const isFalsified = ['falsified', 'falsified_late'].includes(alert.level)
      const instance = ElNotification({
        title: isFalsified ? '盯盘证伪提醒' : '盯盘提醒',
        message: alert.title,
        type: isFalsified ? 'error' : 'warning',
        duration: 0,
        onClick: () => {
          instance.close()
          router.push('/position')
        },
        onClose: async () => {
          try {
            await positionMonitorApi.readAlerts({ ids: [alert.id] })
            monitorUnread.value = Math.max(0, monitorUnread.value - 1)
          } catch (e) {
            // 标记已读失败不影响下次轮询
          }
        },
      })
    })
  } catch (e) {
    // 轮询失败忽略，下次继续
  }
}

onMounted(() => {
  pollAlerts()
  pollMonitorAlerts()
  alertTimer = setInterval(() => {
    pollAlerts()
    pollMonitorAlerts()
  }, 60000)
})

onBeforeUnmount(() => {
  if (alertTimer) clearInterval(alertTimer)
})
</script>

<style scoped>
.app-container {
  height: 100vh;
  overflow: hidden;
}
.app-body {
  min-height: 0;
  overflow: hidden;
}
.app-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
  color: #fff;
  padding: 0 24px;
  height: 60px;
}
.header-left {
  display: flex;
  align-items: center;
  gap: 12px;
}
.logo-icon {
  font-size: 24px;
  color: #409eff;
}
.app-title {
  font-size: 18px;
  margin: 0;
  font-weight: 600;
}
.app-aside {
  background: #f5f7fa;
  border-right: 1px solid #e4e7ed;
  overflow-y: auto;
}
.menu-badge {
  display: inline-flex;
  align-items: center;
  margin-right: 5px;
}
.menu-badge :deep(.el-icon) {
  margin-right: 0;
}
.sidebar-menu {
  border-right: none;
  min-height: 100%;
}
.app-main {
  background: #f0f2f5;
  padding: 20px;
  overflow-y: auto;
}
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.2s ease;
}
.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}
</style>

import { lazy, useEffect } from 'react'
import { Navigate, Outlet, Route, Routes, useLocation } from 'react-router-dom'
import { Spin } from 'antd'
import { useAuthStore } from '../stores/authStore'

const HealthPage = lazy(() => import('../pages/HealthPage').then(m => ({ default: m.HealthPage })))
const LoginPage = lazy(() => import('../pages/LoginPage').then(m => ({ default: m.LoginPage })))
const RuntimePage = lazy(() => import('../pages/RuntimePage').then(m => ({ default: m.RuntimePage })))
const NotFoundPage = lazy(() => import('../pages/NotFoundPage').then(m => ({ default: m.NotFoundPage })))
const RankingPage = lazy(() => import('../pages/dashboard/RankingPage').then(m => ({ default: m.RankingPage })))
const StockDetailPage = lazy(() => import('../pages/dashboard/StockDetailPage').then(m => ({ default: m.StockDetailPage })))
const ModelMetricsPage = lazy(() => import('../pages/dashboard/ModelMetricsPage').then(m => ({ default: m.ModelMetricsPage })))
const ModelSearchPage = lazy(() => import('../pages/dashboard/ModelSearchPage').then(m => ({ default: m.ModelSearchPage })))
const BacktestPage = lazy(() => import('../pages/dashboard/BacktestPage').then(m => ({ default: m.BacktestPage })))
const NewsPage = lazy(() => import('../pages/dashboard/NewsPage').then(m => ({ default: m.NewsPage })))
const SettingsPage = lazy(() => import('../pages/dashboard/SettingsPage').then(m => ({ default: m.SettingsPage })))
const SystemMonitorPage = lazy(() => import('../pages/monitor/SystemMonitorPage').then(m => ({ default: m.SystemMonitorPage })))
const PaperTradingPage = lazy(() => import('../pages/paper/PaperTradingPage').then(m => ({ default: m.PaperTradingPage })))
const AgentPage = lazy(() => import('../pages/agent/AgentPage').then(m => ({ default: m.AgentPage })))
const FactorLibraryPage = lazy(() => import('../pages/factors/FactorLibraryPage').then(m => ({ default: m.FactorLibraryPage })))
const StrategiesPage = lazy(() => import('../pages/strategies/StrategiesPage').then(m => ({ default: m.StrategiesPage })))

function RequireAuth() {
  const status = useAuthStore((state) => state.status)
  const bootstrap = useAuthStore((state) => state.bootstrap)
  const location = useLocation()

  useEffect(() => {
    if (status === 'unknown') void bootstrap()
  }, [status, bootstrap])

  if (status === 'unknown') {
    return <div style={{ display: 'grid', placeItems: 'center', minHeight: '60vh' }}><Spin size="large" /></div>
  }
  if (status === 'anonymous') {
    return <Navigate to="/login" replace state={{ from: location.pathname }} />
  }
  return <Outlet />
}

export function AppRoutes() {
  return <Routes>
    <Route path="/login" element={<LoginPage />} />
    <Route element={<RequireAuth />}>
      <Route path="/" element={<Navigate to="/dashboard" replace />} />
      <Route path="/dashboard" element={<RankingPage />} />
      <Route path="/stocks" element={<StockDetailPage />} />
      <Route path="/stocks/:stockCode" element={<StockDetailPage />} />
      <Route path="/factors" element={<FactorLibraryPage />} />
      <Route path="/models/metrics" element={<ModelMetricsPage />} />
      <Route path="/models/search" element={<ModelSearchPage />} />
      <Route path="/backtests" element={<BacktestPage />} />
      <Route path="/news" element={<NewsPage />} />
      <Route path="/settings" element={<SettingsPage />} />
      <Route path="/strategies" element={<StrategiesPage />} />
      <Route path="/paper-trading" element={<Navigate to="/strategies" replace />} />
      <Route path="/paper-account" element={<PaperTradingPage />} />
      <Route path="/agent" element={<AgentPage />} />
      <Route path="/monitor" element={<SystemMonitorPage />} />
      <Route path="/platform" element={<HealthPage />} />
      <Route path="/runtime" element={<RuntimePage />} />
    </Route>
    <Route path="/health" element={<Navigate to="/platform" replace />} />
    <Route path="*" element={<NotFoundPage />} />
  </Routes>
}

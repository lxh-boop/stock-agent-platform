import { Suspense } from 'react'
import { App as AntApp, ConfigProvider, theme } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { BrowserRouter } from 'react-router-dom'
import { ErrorBoundary } from './components/common/ErrorBoundary'
import { PageLoading } from './components/common/PageLoading'
import { useRecoveredTask } from './hooks/useRecoveredTask'
import { useTaskEvents } from './hooks/useTaskEvents'
import { AppLayout } from './layouts/AppLayout'
import { useDisplayStore } from './stores/displayStore'
import { AppRoutes } from './routes/router'

function RuntimeBridge() {
  useRecoveredTask()
  useTaskEvents()
  return null
}

export default function App() {
  const { fontSize, comfortable } = useDisplayStore()
  return (
    <ConfigProvider locale={zhCN} theme={{ algorithm: theme.defaultAlgorithm, token: { colorPrimary: '#2464d8', borderRadius: 6, fontSize, controlHeight: comfortable ? 32 : 28, padding: comfortable ? 16 : 12, paddingLG: comfortable ? 20 : 12, marginLG: comfortable ? 20 : 12 }, components: { Card: { headerFontSize: 13, headerHeight: 38, bodyPadding: comfortable ? 20 : 12 }, Table: { cellPaddingBlock: comfortable ? 12 : 8, cellPaddingBlockMD: comfortable ? 12 : 8, cellPaddingBlockSM: comfortable ? 10 : 7 }, Statistic: { contentFontSize: 19, titleFontSize: 11 }, Typography: { fontSizeHeading2: 17, fontSizeHeading3: 15 }, Form: { itemMarginBottom: comfortable ? 20 : 12 } } }}>
      <AntApp>
        <BrowserRouter>
          <RuntimeBridge />
          <ErrorBoundary>
            <AppLayout>
              <Suspense fallback={<PageLoading />}><AppRoutes /></Suspense>
            </AppLayout>
          </ErrorBoundary>
        </BrowserRouter>
      </AntApp>
    </ConfigProvider>
  )
}

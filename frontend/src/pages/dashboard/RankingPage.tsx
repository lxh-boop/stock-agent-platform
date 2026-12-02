import { useEffect, useState } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Card, Col, Row, Space, Statistic, Tag, Typography } from 'antd'
import { useNavigate } from 'react-router-dom'
import { dashboardApi } from '../../api/dashboardApi'
import { ModelStatusCards } from '../../components/dashboard/ModelStatusCards'
import { RankingScoreChart } from '../../components/dashboard/RankingScoreChart'
import { RankingTable } from '../../components/dashboard/RankingTable'
import { EmptyState } from '../../components/common/EmptyState'
import { PageHeader } from '../../components/common/PageHeader'
import { useAuthStore } from '../../stores/authStore'
import type { FreshnessItem } from '../../types/dashboard'

const dateStatus: Record<string, [string, string]> = {
  ready: ['已更新', 'success'], stale: ['数据滞后', 'warning'],
  ahead: ['晚于参考日', 'processing'], missing: ['暂无数据', 'default'],
}

function MarketDates({ items }: { items: FreshnessItem[] }) {
  const dates = items.filter(item => item.kind === 'trade_date')
  const files = items.filter(item => item.kind !== 'trade_date')
  return <>
    {dates.length > 0 && <Typography.Text type="secondary">应到交易日 {dates[0].expected_date}</Typography.Text>}
    <div className="freshness-list">{dates.map(item => {
      const [status, color] = item.key === 'raw_data' && item.status === 'missing'
        ? ['日行情表未发布', 'default'] : dateStatus[item.status] ?? ['状态未知', 'default']
      return <div key={item.key}><div><Typography.Text>{item.label}</Typography.Text><Tag color={color}>{status}</Tag></div>
        <Typography.Text>{item.trade_date ?? '—'}</Typography.Text></div>
    })}</div>
    {files.length > 0 && <details><summary>缓存文件状态</summary><div className="freshness-list">{files.map(item =>
      <div key={item.key}><div><Typography.Text>{item.label}</Typography.Text><Tag>{item.status === 'ready' ? '存在' : '缺失'}</Tag></div>
        {item.updated_at && <Typography.Text type="secondary">文件修改于 {new Date(item.updated_at).toLocaleString()}</Typography.Text>}
      </div>)}</div></details>}
  </>
}

export function RankingPage() {
  const owner = useAuthStore(state => state.user?.user_id)
  return owner ? <AccountRanking key={owner} owner={owner}/> : null
}

function AccountRanking({ owner }: { owner: string }) {
  const navigate = useNavigate()
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const summary = useQuery({ queryKey: ['web','dashboard',owner,'summary'], queryFn: dashboardApi.summary })
  const rankings = useQuery({ queryKey: ['web','dashboard',owner,'rankings','table',page,pageSize],
    queryFn: () => dashboardApi.rankingTable((page - 1) * pageSize, pageSize), placeholderData: keepPreviousData })
  const overview = useQuery({ queryKey: ['web','dashboard',owner,'rankings','overview'], queryFn: dashboardApi.rankingOverview })
  const freshness = useQuery({ queryKey: ['web','dashboard',owner,'freshness'], queryFn: dashboardApi.dataFreshness })
  const total = rankings.data?.total
  useEffect(() => {
    if (total !== undefined && !rankings.isPlaceholderData) setPage(current => Math.min(current, Math.max(1, Math.ceil(total / pageSize))))
  }, [total, pageSize, rankings.isPlaceholderData])
  const top15 = overview.data?.top15_statistics
  const target = overview.data?.target_validation
  const liftText = (value?: number) => typeof value === 'number' ? `${value >= 0 ? '+' : ''}${(value * 100).toFixed(2)} 个百分点` : '—'
  const percentage = (value?: number) => Number(((value ?? 0) * 100).toFixed(2))
  return <Space direction="vertical" size="large" style={{width:'100%'}}>
    <PageHeader title="首页 / 预测排名" description="展示主动截面排序模型的下一交易日 Top15；排名由两个已注册模型的当日截面百分位秩等权融合得到。排序分不是个股上涨概率。" />
    {summary.data ? <ModelStatusCards summary={summary.data}/> : <Typography.Text type="secondary">{summary.error ? '暂时无法读取概览' : '正在读取概览…'}</Typography.Text>}
    <div className="dashboard-columns"><div className="dashboard-primary">
    <Card title={total === undefined ? '最新预测排名' : `最新预测排名 · ${total} 条`}>
      {rankings.error && !rankings.data ? <EmptyState title="排名加载失败" description={String(rankings.error)} /> :
        <RankingTable records={rankings.isPlaceholderData ? [] : rankings.data?.records ?? []}
          loading={rankings.isLoading || rankings.isPlaceholderData} onSelect={code => navigate(`/stocks/${code}`)}
          pagination={{ current: page, pageSize, total, showSizeChanger: true, onChange: (next, size) => {
            setPage(size === pageSize ? next : 1)
            setPageSize(size)
          }}}/>}
    </Card>
    <Card loading={overview.isLoading} title="历史每日排名前5名 / 前10名 / 前15名上涨统计">
      {typeof top15?.daily_average_up_rate === 'number' ? <>
        <Row gutter={[10, 10]}>
          <Col xs={12} lg={12}><Statistic title="前5名下一交易日上涨概率" value={Number(top15.top5_daily_average_up_rate ?? 0) * 100} precision={2} suffix="%" /></Col>
          <Col xs={12} lg={12}><Statistic title="前10名下一交易日上涨概率" value={Number(top15.top10_daily_average_up_rate ?? 0) * 100} precision={2} suffix="%" /></Col>
          <Col xs={12} lg={12}><Statistic title="前15名下一交易日上涨概率" value={top15.daily_average_up_rate * 100} precision={2} suffix="%" /></Col>
          <Col xs={12} lg={12}><Statistic title="完整交易日" value={top15.complete_days ?? top15.observation_days ?? 0} /></Col>
        </Row>
        <Typography.Text type="secondary">
          统计区间 {top15.start_date || '—'} 至 {top15.end_date || '—'}，前15名共有 {Number(top15.observation_count ?? 0).toLocaleString()} 个有效样本、{Number(top15.rise_count ?? 0).toLocaleString()} 次实际上涨。每天分别截取当日模型排名第1–5名、第1–10名和第1–15名，计算各组股票下一交易日的实际上涨比例，再对所有完整交易日取平均。
        </Typography.Text>
      </> : <Typography.Text type="secondary">{overview.error ? '暂时无法读取历史排名统计' : '完整历史样本不足，暂不发布每日前5 / 前10 / 前15名统计。'}</Typography.Text>}
    </Card>
    {overview.data ? <RankingScoreChart records={overview.data.points}/> :
      <Card title="前50名融合排序分（百分制）" loading={overview.isLoading}>暂时无法读取排序分</Card>}
    </div><aside className="dashboard-secondary">
    <Card title="数据新鲜度">
      {freshness.error ? <Typography.Text type="warning">暂时无法核实数据日期</Typography.Text>
        : freshness.isLoading ? <Typography.Text type="secondary">正在读取数据日期…</Typography.Text>
        : <MarketDates items={freshness.data ?? []}/>}
    </Card>
    <Card loading={overview.isLoading} title="独立留出集验证">
      {typeof target?.universe_next_day_up_probability === 'number' ? <>
        <Row gutter={[10, 10]}>
          <Col xs={12} lg={12}><Statistic title="同期股票池上涨基准" value={percentage(target.universe_next_day_up_probability)} precision={2} suffix="%" /></Col>
          <Col xs={12} lg={12}><Statistic title={`Top5（${liftText(target.top5_lift_vs_universe)}）`} value={percentage(target.top5_next_day_up_probability)} precision={2} suffix="%" /></Col>
          <Col xs={12} lg={12}><Statistic title={`Top10（${liftText(target.top10_lift_vs_universe)}）`} value={percentage(target.top10_next_day_up_probability)} precision={2} suffix="%" /></Col>
          <Col xs={12} lg={12}><Statistic title={`Top15（${liftText(target.top15_lift_vs_universe)}）`} value={percentage(target.top15_next_day_up_probability)} precision={2} suffix="%" /></Col>
        </Row>
        <Typography.Text type="secondary">
          训练数据截止 {target.train_end_date || '—'}；测试区间 {target.test_start_date || '—'} 至 {target.test_end_date || '—'}，共 {target.valid_test_days ?? 0} 个未参与训练的交易日。
        </Typography.Text>
        <div style={{marginTop: 8}}><Tag color={target.target_met ? 'success' : 'warning'}>{target.target_met ? '达到 55% 目标' : 'Top15 尚未达到 55%，当前使用用户指定的最佳可用模型'}</Tag></div>
      </> : <Typography.Text type="secondary">{overview.error ? '暂时无法读取验证结果' : '暂无目标模式未见数据验证结果。'}</Typography.Text>}
    </Card>
    </aside></div>
  </Space>
}

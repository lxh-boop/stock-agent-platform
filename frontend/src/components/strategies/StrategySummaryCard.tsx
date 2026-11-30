import { Button, Space, Tag, Typography } from 'antd'
import type { StrategyEquityPoint, StrategyWorkspaceItem } from '../../types/strategies'
import { benchmarkLabels, strategyFactorLabel, strategyIsRunning, strategyNumber, strategyPercent } from '../../utils/strategies'
import { formatTaskTime } from '../../utils/taskTime'

const statuses: Record<StrategyWorkspaceItem['status'], { label: string; color: string }> = {
  draft: { label: '待回测', color: 'default' }, queued: { label: '排队中', color: 'processing' },
  running: { label: '回测中', color: 'processing' }, cancelling: { label: '正在取消', color: 'warning' },
  succeeded: { label: '回测完成', color: 'success' }, failed: { label: '回测失败', color: 'error' },
  cancelled: { label: '已取消', color: 'default' }, timed_out: { label: '已超时', color: 'error' },
  interrupted: { label: '已中断', color: 'warning' },
}

export function StrategyStatus({ status }: { status: StrategyWorkspaceItem['status'] }) {
  const item = statuses[status]
  return <Tag color={item.color}>{item.label}</Tag>
}

export function StrategySparkline({ rows }: { rows: StrategyEquityPoint[] }) {
  const valid = rows.map(row => row.nav).filter((value): value is number => typeof value === 'number' && Number.isFinite(value))
  if (rows.length < 2 || valid.length < 2) return <div className="strategy-card-chart strategy-chart-empty">暂无真实回测曲线</div>
  const low = Math.min(...valid), high = Math.max(...valid), span = high - low || 1
  let connected = false
  const path = rows.map((row, index) => {
    if (typeof row.nav !== 'number' || !Number.isFinite(row.nav)) { connected = false; return '' }
    const point = `${connected ? 'L' : 'M'}${8 + index / (rows.length - 1) * 584},${82 - (row.nav - low) / span * 70}`
    connected = true
    return point
  }).join(' ')
  return <div className="strategy-card-chart"><svg viewBox="0 0 600 92" role="img" aria-label="策略历史净值">
    <path d={path} fill="none" stroke="currentColor" strokeWidth="2.5" />
  </svg><div className="strategy-chart-dates"><span>{rows[0].date}</span><span>{rows.at(-1)?.date}</span></div></div>
}

export function StrategySummaryCard({ strategy, busy, onOpen, onRerun, onDelete }: {
  strategy: StrategyWorkspaceItem; busy: boolean; onOpen: () => void; onRerun: () => void; onDelete: () => void
}) {
  const running = strategyIsRunning(strategy)
  const report = strategy.latest_report
  const metrics = report?.metrics
  const oldVersion = report && strategy.latest_run_version !== strategy.version
  return <article className="strategy-summary-card">
    <div className="strategy-row-identity">
      <Button type="link" className="strategy-card-title" onClick={onOpen}>{strategy.spec.name}</Button>
      <div><StrategyStatus status={strategy.status} /></div>
      <Typography.Text type="secondary" className="strategy-row-version">{report ? `报告 v${strategy.latest_run_version ?? '—'}${oldVersion ? ' · 当前配置待回测' : ''}` : '尚无已完成的回测报告'}</Typography.Text>
      {strategy.error && <Typography.Paragraph type="danger" ellipsis={{ rows: 2, tooltip: true }}>{strategy.error}</Typography.Paragraph>}
    </div>
    <div className="strategy-row-factors"><Space wrap size={[2, 4]}>{strategy.spec.factors.map((factor, index) => <Tag key={factor.field}>{strategyFactorLabel(strategy.spec, index)}</Tag>)}</Space>
      <div className="strategy-row-version">{strategy.spec.rebalance_days ? `每 ${strategy.spec.rebalance_days} 日调仓` : '条件触发调仓'} · {benchmarkLabels[strategy.spec.benchmark ?? 'pool']}</div>
    </div>
    {[['年化收益', strategyPercent(metrics?.annual_return)], ['最大回撤', strategyPercent(metrics?.max_drawdown)],
      ['夏普比率', strategyNumber(metrics?.sharpe)], ['卖出笔胜率', strategyPercent(metrics?.sell_win_rate)]].map(([label, value]) =>
      <div className="strategy-row-metric" key={label}><span>{label}</span><strong>{value}</strong></div>)}
    <StrategySparkline rows={report?.equity ?? []} />
    <div className="strategy-row-actions"><Typography.Text type="secondary">{formatTaskTime(strategy.updated_at)}</Typography.Text>
      <Space wrap size={4}><Button size="small" aria-label="详情" onClick={onOpen}>详情</Button><Button size="small" onClick={onRerun} loading={busy} disabled={running}>{strategy.status === 'failed' || strategy.status === 'timed_out' ? '重试回测' : '重新回测'}</Button>
        <Button size="small" aria-label="删除" danger onClick={onDelete} disabled={running || busy}>删除</Button></Space>
    </div>
  </article>
}

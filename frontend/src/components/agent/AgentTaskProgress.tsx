import { Button, Space, Tag, Typography } from 'antd'
import type { TaskEvent, TaskRecord } from '../../types/task'
import { TERMINAL_TASK_STATUSES } from '../../types/task'
import { agentNodes } from '../../utils/agentNodes'

const states: Record<string, { text: string; color: string }> = {
  running: { text: '执行中', color: 'processing' }, succeeded: { text: '已完成', color: 'success' },
  failed: { text: '失败', color: 'error' }, waiting: { text: '等待确认', color: 'warning' },
  completed: { text: '已返回', color: 'default' }, interrupted: { text: '已中断', color: 'warning' },
}

export function AgentTaskProgress({ task, events, cancelling, onCancel }: {
  task: TaskRecord | null; events: TaskEvent[]; cancelling: boolean; onCancel: () => void
}) {
  if (!task) return null
  const terminal = TERMINAL_TASK_STATUSES.has(task.status)
  const nodes = agentNodes(task, events)
  return <section className="agent-task-panel" data-testid="agent-task-panel" aria-label="Agent 执行节点">
    <Space style={{ justifyContent: 'space-between' }}>
      <Typography.Text strong>执行节点</Typography.Text>
      {!terminal ? <Button size="small" danger loading={cancelling} onClick={onCancel}>取消任务</Button> : null}
    </Space>
    <ol className="agent-node-list" aria-live="polite" aria-relevant="additions text">
      {nodes.map((node, index) => {
        const state = states[node.status] ?? states.completed
        return <li key={node.id} className={`agent-node agent-node--${node.status}`} data-node-status={node.status}>
          <span className="agent-node-dot" aria-hidden="true">{index + 1}</span>
          <div className="agent-node-content">
            <Space wrap>
              <Typography.Text strong>{node.kind === 'model' ? '模型分析' : node.label}</Typography.Text>
              <Tag color={state.color}>{state.text}</Tag>
              {node.durationMs !== undefined ? <Typography.Text type="secondary">{(node.durationMs / 1000).toFixed(1)} 秒</Typography.Text> : null}
            </Space>
            {node.message ? <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>{node.message}</Typography.Paragraph> : null}
          </div>
        </li>
      })}
    </ol>
    {!nodes.length ? <Typography.Text type="secondary">{task.status === 'queued' ? '任务已排队，等待执行' : terminal ? task.message : '正在准备执行，节点开始后会自动显示'}</Typography.Text> : null}
    {terminal && task.status !== 'succeeded' ? <Typography.Text type="danger">{task.message}</Typography.Text> : null}
  </section>
}

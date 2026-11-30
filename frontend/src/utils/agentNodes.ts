import type { TaskEvent, TaskRecord } from '../types/task'

export interface AgentNode {
  id: string
  label: string
  kind: string
  status: string
  message: string
  durationMs?: number
}

export function agentNodes(task: TaskRecord, events: TaskEvent[]): AgentNode[] {
  const nodes = new Map<string, AgentNode>()
  const seen = new Set<number>()
  const ordered = [...(task.node_events ?? []), ...events].sort((a, b) => a.sequence - b.sequence)
  for (const event of ordered) {
    if (event.task_id !== task.task_id || event.event_type !== 'node' || seen.has(event.sequence)) continue
    seen.add(event.sequence)
    const data = event.data
    if (typeof data.node_id !== 'string' || typeof data.status !== 'string') continue
    nodes.set(data.node_id, {
      id: data.node_id, label: String(data.label ?? '执行节点'), kind: String(data.kind ?? 'tool'),
      status: data.status, message: String(data.message ?? ''),
      durationMs: typeof data.duration_ms === 'number' ? data.duration_ms : undefined,
    })
  }
  return [...nodes.values()].map((node) => node.status === 'running' &&
    ['failed', 'cancelled', 'timed_out', 'interrupted', 'succeeded'].includes(task.status)
    ? { ...node, status: 'interrupted', message: '任务已结束，此节点未收到完成反馈' } : node)
}

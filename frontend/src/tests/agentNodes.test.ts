import { describe, expect, it } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { agentNodes } from '../utils/agentNodes'
import { AgentTaskProgress } from '../components/agent/AgentTaskProgress'
import type { TaskEvent, TaskRecord } from '../types/task'

const task = { task_id: 'task-one', status: 'running', message: '运行中' } as TaskRecord
function node(sequence: number, id: string, status: string): TaskEvent {
  return { sequence, task_id: task.task_id, event_type: 'node', created_at: '',
    data: { node_id: id, kind: 'model', label: '模型分析', status, duration_ms: status === 'running' ? null : 1250 } }
}

describe('Agent execution nodes', () => {
  it('updates each completed node while the next one is still running', () => {
    const events = [node(1, 'one', 'running'), node(2, 'one', 'succeeded'), node(3, 'two', 'running')]
    expect(agentNodes(task, events).map(n => n.status)).toEqual(['succeeded', 'running'])
    const html = renderToStaticMarkup(createElement(AgentTaskProgress, { task, events, cancelling: false, onCancel: () => {} }))
    expect(html).toContain('执行节点')
    expect(html).toContain('已完成')
    expect(html).toContain('执行中')
    expect(html).not.toContain('progressbar')
    expect(html).not.toContain('ant-progress')
  })
  it('recovers snapshots, deduplicates replays and ignores other tasks', () => {
    const snapshot = [node(1, 'one', 'running'), node(2, 'one', 'succeeded')]
    const foreign = { ...node(9, 'foreign', 'failed'), task_id: 'other-task' }
    expect(agentNodes({ ...task, node_events: snapshot }, [snapshot[1], foreign])).toHaveLength(1)
    expect(agentNodes({ ...task, node_events: snapshot }, [snapshot[0]])[0].status).toBe('succeeded')
  })
  it('does not invent success for a node that ended without a completion event', () => {
    expect(agentNodes({ ...task, status: 'failed' }, [node(1, 'one', 'running')])[0].status).toBe('interrupted')
    expect(agentNodes(task, [node(1, 'one', 'waiting')])[0].status).toBe('waiting')
  })
})

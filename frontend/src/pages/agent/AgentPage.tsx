import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Alert, Button, Drawer, Tabs, Tag, Typography, message } from 'antd'
import { useLocation, useNavigate } from 'react-router-dom'
import { agentApi, agentRunRequest } from '../../api/agentApi'
import { errorMessage } from '../../api/errors'
import { acknowledgeTask, cancelTask, getTask, listTasks, submitTask } from '../../api/taskApi'
import { AgentRunPanel } from '../../components/agent/AgentRunPanel'
import { AgentTaskProgress } from '../../components/agent/AgentTaskProgress'
import { ChatComposer, type StrategyDraft } from '../../components/agent/ChatComposer'
import { AgentResearchTasks } from '../../components/agent/AgentResearchTasks'
import { ChatMessageList } from '../../components/agent/ChatMessageList'
import { ConversationList } from '../../components/agent/ConversationList'
import { PendingActionPanel } from '../../components/agent/PendingActionPanel'
import { StrategyProposalPanel } from '../../components/agent/StrategyProposalPanel'
import { EmptyState } from '../../components/common/EmptyState'
import { PageLoading } from '../../components/common/PageLoading'
import { useAgentTaskEvents } from '../../hooks/useAgentTaskEvents'
import { isUnavailableAgentTask, useAgentTaskLookup } from '../../hooks/useAgentTaskLookup'
import { useCurrentUserId } from '../../hooks/useCurrentUserId'
import { useAgentTaskStore } from '../../stores/agentTaskStore'
import { useAuthStore } from '../../stores/authStore'
import { TERMINAL_TASK_STATUSES, type TaskRecord, type TaskEvent } from '../../types/task'

function randomId(prefix: string): string {
  return `${prefix}_${Date.now()}_${Math.random().toString(16).slice(2)}`
}

const FINALIZE_RETRY_DELAYS_MS = [0, 1500, 4000, 8000]

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

export function AgentPage() {
  useAgentTaskEvents()
  const queryClient = useQueryClient()
  const userId = useCurrentUserId()
  const location = useLocation(), navigate = useNavigate()
  const [strategyDraft, setStrategyDraft] = useState<StrategyDraft | null>(null)
  const [controlTab, setControlTab] = useState('nodes')

  const [sessionsOpen, setSessionsOpen] = useState(() => window.matchMedia('(min-width: 851px)').matches)
  const [detailsOpen, setDetailsOpen] = useState(() => window.matchMedia('(min-width: 1051px)').matches)
  const [focusMode, setFocusMode] = useState(false)
  const [comfortable, setComfortable] = useState(false)
  const [fontSize, setFontSize] = useState(13)
  const [runOpen, setRunOpen] = useState(false)

  const [conversationId, setConversationId] = useState('')
  const conversationRef = useRef(conversationId)
  conversationRef.current = conversationId
  const [messageLimit, setMessageLimit] = useState(30)
  const [selectedRunId, setSelectedRunId] = useState('')
  const autoCreateRef = useRef(false)
  const finalizingRef = useRef('')
  const [lastExecution, setLastExecution] = useState<{ task: TaskRecord; events: TaskEvent[] } | null>(null)

  useEffect(() => {
    setConversationId('')
    setSelectedRunId('')
    setMessageLimit(30)
    autoCreateRef.current = false
    setStrategyDraft(null)
    setLastExecution(null)
  }, [userId])

  useEffect(() => {
    const state = location.state as { strategyDraft?: StrategyDraft } | null
    const draft = state?.strategyDraft
    if (!draft) return
    if (typeof draft.text === 'string' && draft.text.trim() && draft.text.length <= 20_000 && typeof draft.prefillId === 'string') {
      setStrategyDraft(draft)
    }
    const { strategyDraft: consumed, ...rest } = state!
    void consumed
    navigate(location.pathname + location.search, { replace: true, state: rest })
  }, [location.pathname, location.search, location.state, navigate])

  const sessions = useQuery({
    queryKey: ['web', 'agent', 'sessions', userId],
    queryFn: () => agentApi.sessions(userId),
    enabled: Boolean(userId),
    refetchInterval: 10_000,
  })

  const createSession = useMutation({
    mutationFn: () => agentApi.createSession(userId),
    onSuccess: async (session) => {
      if (useAuthStore.getState().user?.user_id !== userId) return
      setConversationId(session.conversation_id)
      await queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'sessions', userId] })
    },
    onError: (error) => message.error(errorMessage(error)),
  })

  useEffect(() => {
    if (sessions.isLoading || createSession.isPending) return
    const records = sessions.data?.records ?? []
    if (conversationId && records.some((item) => item.conversation_id === conversationId)) return
    if (records.length) {
      setConversationId(records[0].conversation_id)
      return
    }
    if (!autoCreateRef.current) {
      autoCreateRef.current = true
      createSession.mutate()
    }
  }, [conversationId, createSession, sessions.data, sessions.isLoading])

  const renameSession = useMutation({
    mutationFn: ({ id, title }: { id: string; title: string }) => agentApi.renameSession(userId, id, title),
    onSuccess: async () => queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'sessions', userId] }),
    onError: (error) => message.error(errorMessage(error)),
  })
  const deleteSession = useMutation({
    mutationFn: (id: string) => agentApi.deleteSession(userId, id),
    onSuccess: async (_, deletedId) => {
      if (conversationId === deletedId) setConversationId('')
      await queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'sessions', userId] })
    },
    onError: (error) => message.error(errorMessage(error)),
  })

  const messages = useQuery({
    queryKey: ['web', 'agent', 'messages', userId, conversationId, messageLimit],
    queryFn: () => agentApi.messages(userId, conversationId, messageLimit),
    enabled: Boolean(conversationId),
    refetchInterval: 5_000,
  })
  const pending = useQuery({
    queryKey: ['web', 'agent', 'pending', userId, conversationId],
    queryFn: () => agentApi.pendingActions(userId, conversationId),
    enabled: Boolean(conversationId),
    refetchInterval: 8_000,
  })
  const strategyProposal = useQuery({
    queryKey: ['web', 'agent', 'strategy-proposal', userId, conversationId],
    queryFn: () => agentApi.strategyProposal(userId, conversationId),
    enabled: Boolean(conversationId),
    refetchInterval: 15_000,
  })

  const storedTaskId = useAgentTaskStore((state) => state.taskId)
  const storedTaskConversation = useAgentTaskStore((state) => state.conversationId)
  const agentTask = useAgentTaskStore((state) => state.task)
  const events = useAgentTaskStore((state) => state.events)
  const setRecovery = useAgentTaskStore((state) => state.setRecovery)
  const setTask = useAgentTaskStore((state) => state.setTask)
  const clearTask = useAgentTaskStore((state) => state.clear)
  const activeTaskId = storedTaskConversation === conversationId ? storedTaskId : ''

  const taskQuery = useQuery({
    queryKey: ['agent-task', userId, activeTaskId],
    queryFn: () => getTask(activeTaskId),
    enabled: Boolean(activeTaskId),
    retry: (count, error) => !isUnavailableAgentTask(error) && count < 2,
    refetchInterval: (query) => {
      const status = query.state.data?.status
      return status && TERMINAL_TASK_STATUSES.has(status) ? false : 1_500
    },
  })
  useAgentTaskLookup(activeTaskId, conversationId, userId, taskQuery.data, taskQuery.error)

  // Self-heal: a persisted task whose conversation no longer exists cannot be
  // finalized or selected again, so it would lock every conversation's composer.
  useEffect(() => {
    if (!storedTaskId || !storedTaskConversation || !sessions.isSuccess) return
    const exists = (sessions.data?.records ?? []).some(
      (item) => item.conversation_id === storedTaskConversation,
    )
    if (!exists) clearTask()
  }, [clearTask, sessions.data, sessions.isSuccess, storedTaskConversation, storedTaskId])

  const recovery = useQuery({
    queryKey: ['agent-task-recovery', userId, conversationId],
    queryFn: async () => (await Promise.all(['agent.run', 'agent.resume'].map(task_type => listTasks({
      owner_id: userId, session_id: conversationId, task_type,
      unacknowledged_only: true, limit: 5,
    })))).flat().sort((a, b) => b.created_at.localeCompare(a.created_at)),
    enabled: Boolean(conversationId) && !storedTaskId,
    refetchInterval: 4_000,
  })
  useEffect(() => {
    const latest = recovery.data?.[0]
    if (latest && latest.owner_id === userId && latest.session_id === conversationId && !storedTaskId) {
      setRecovery(latest.task_id, conversationId)
      setTask(latest)
    }
  }, [conversationId, recovery.data, setRecovery, setTask, storedTaskId, userId])

  const cancel = useMutation({
    mutationFn: (taskId: string) => cancelTask(taskId),
    onSuccess: task => {
      if (useAuthStore.getState().user?.user_id === userId && task.owner_id === userId
        && useAgentTaskStore.getState().taskId === task.task_id) setTask(task)
    },
    onError: (error) => { if (useAuthStore.getState().user?.user_id === userId) message.error(errorMessage(error)) },
  })

  const submit = useMutation({
    mutationFn: async (question: string) => {
      if (!conversationId) throw new Error('请先创建会话')
      const messageId = randomId('msg_react')
      await agentApi.createMessage(userId, conversationId, question, messageId)
      const task = await submitTask(agentRunRequest(userId, conversationId, question, messageId))
      return task
    },
    onSuccess: async (task) => {
      if (useAuthStore.getState().user?.user_id !== userId || task.owner_id !== userId || task.session_id !== conversationId) return
      setRecovery(task.task_id, conversationId)
      setTask(task)
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'messages', userId, conversationId] }),
        queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'sessions', userId] }),
      ])
    },
    onError: (error) => message.error(errorMessage(error)),
  })

  useEffect(() => {
    const task = agentTask
    if (!task || task.owner_id !== userId || task.session_id !== conversationId || !TERMINAL_TASK_STATUSES.has(task.status)) return
    if (finalizingRef.current === task.task_id) return
    finalizingRef.current = task.task_id

    void (async () => {
      try {
        let assistantMessage: Awaited<ReturnType<typeof agentApi.finalizeTask>> | null = null
        let lastError: unknown = null
        for (const delayMs of FINALIZE_RETRY_DELAYS_MS) {
          if (delayMs > 0) await sleep(delayMs)
          if (useAuthStore.getState().user?.user_id !== userId) return
          try {
            assistantMessage = await agentApi.finalizeTask(userId, conversationId, task.task_id)
            break
          } catch (error) {
            lastError = error
          }
        }
        if (!assistantMessage) throw lastError ?? new Error('finalize_task_failed')

        if (useAuthStore.getState().user?.user_id !== userId) return
        if (assistantMessage.run_id && conversationRef.current === conversationId) setSelectedRunId(assistantMessage.run_id)
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'messages', userId, conversationId] }),
          queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'sessions', userId] }),
          queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'pending', userId, conversationId] }),
          queryClient.invalidateQueries({ queryKey: ['web', 'agent', 'strategy-proposal', userId, conversationId] }),
          queryClient.invalidateQueries({ queryKey: ['agent-research', userId, conversationId] }),
        ])
        await acknowledgeTask(task.task_id)
        if (useAuthStore.getState().user?.user_id === userId && useAgentTaskStore.getState().taskId === task.task_id) {
          setLastExecution({ task, events: useAgentTaskStore.getState().events })
          clearTask()
        }
      } catch (error) {
        if (finalizingRef.current === task.task_id) finalizingRef.current = ''
        if (useAuthStore.getState().user?.user_id === userId) message.error(`Agent 结果保存失败，已自动重试：${errorMessage(error)}`)
      }
    })()
  }, [agentTask, clearTask, conversationId, queryClient, userId])

  useEffect(() => {
    if (selectedRunId) return
    const last = [...(messages.data?.records ?? [])].reverse().find((item) => item.run_id)
    if (last?.run_id) setSelectedRunId(last.run_id)
  }, [messages.data, selectedRunId])

  const currentSession = useMemo(
    () => (sessions.data?.records ?? []).find((item) => item.conversation_id === conversationId),
    [conversationId, sessions.data],
  )
  const anotherConversationTask = Boolean(storedTaskId && storedTaskConversation && storedTaskConversation !== conversationId)
  const taskActive = Boolean(activeTaskId && (!agentTask || !TERMINAL_TASK_STATUSES.has(agentTask.status)))

  if (sessions.isLoading) return <PageLoading />
  if (sessions.error) {
    return <EmptyState title="AI Agent 会话加载失败" description={errorMessage(sessions.error)} />
  }

  return <div className={`agent-page${focusMode ? ' agent-page--focus' : ''}${comfortable ? ' agent-page--comfortable' : ''}${sessionsOpen ? ' agent-page--sessions' : ''}${detailsOpen ? ' agent-page--details' : ''}`} style={{ '--agent-font': `${fontSize}px` } as CSSProperties} data-testid="agent-page">
    {anotherConversationTask && <div className="agent-other-task">其他会话有任务正在运行，切回该会话可查看节点。</div>}
    <div className="agent-workspace">
      <aside className="agent-session-pane" aria-label="会话列表">
          <ConversationList
            sessions={sessions.data?.records ?? []}
            activeId={conversationId}
            loading={sessions.isLoading}
            onSelect={(id) => {
              setConversationId(id)
              if (window.matchMedia('(max-width: 850px)').matches) setSessionsOpen(false)
              setSelectedRunId('')
              setMessageLimit(30)
            }}
            onCreate={() => createSession.mutate()}
            onRename={(id, title) => renameSession.mutate({ id, title })}
            onDelete={(id) => deleteSession.mutate(id)}
          />
      </aside>
      <section className="agent-chat-card">
        <header className="agent-chat-heading">
          <Button size="small" aria-expanded={sessionsOpen} onClick={() => setSessionsOpen(!sessionsOpen)}>会话</Button>
          <Typography.Text strong ellipsis>{currentSession?.title || 'AI Agent 对话'}</Typography.Text>
          <Tag>{messages.data?.total ?? 0} 条</Tag>
          <div className="agent-reading-controls">
            <select aria-label="正文字号" value={fontSize} onChange={e => setFontSize(Number(e.target.value))}>
              {[12, 13, 14, 15].map(size => <option key={size} value={size}>{size}px</option>)}
            </select>
            <Button size="small" onClick={() => setComfortable(!comfortable)}>{comfortable ? '舒适' : '紧凑'}</Button>
            <Button size="small" aria-pressed={focusMode} onClick={() => setFocusMode(!focusMode)}>{focusMode ? '退出专注' : '专注阅读'}</Button>
            <Button size="small" aria-expanded={detailsOpen && !focusMode} onClick={() => { setFocusMode(false); setDetailsOpen(!detailsOpen) }}>节点 / 详情</Button>
          </div>
        </header>
        {(messages.data?.records.length ?? 0) >= messageLimit && messageLimit < 100 && <Button type="text" size="small" onClick={() => setMessageLimit(value => Math.min(100, value + 20))}>加载更早消息</Button>}
        <ChatMessageList messages={messages.data?.records ?? []} selectedRunId={selectedRunId} onSelectRun={id => { setSelectedRunId(id); setRunOpen(true) }} />
          <div
            className="agent-composer"
            data-task-active={String(taskActive)}
          >
            <ChatComposer
              key={userId}
              strategyDraft={strategyDraft}
              disabled={!conversationId || taskActive}
              loading={submit.isPending}
              onSubmit={(value) => submit.mutateAsync(value).then(() => undefined)}
            />
          </div>

        {(pending.data?.total ?? 0) > 0 && <Button size="small" type="link" onClick={() => { setFocusMode(false); setDetailsOpen(true); setControlTab('pending') }}>有 {pending.data?.total} 项操作需要确认</Button>}
      </section>
      <aside className="agent-detail-pane" aria-label="执行与详情">
        <Tabs size="small" activeKey={controlTab} onChange={setControlTab} items={[
          { key: 'nodes', label: '执行节点', children: <>
          <AgentTaskProgress
            task={agentTask?.owner_id === userId && agentTask.session_id === conversationId ? agentTask : lastExecution?.task.owner_id === userId && lastExecution.task.session_id === conversationId ? lastExecution.task : null}
            events={agentTask?.owner_id === userId && agentTask.session_id === conversationId ? events : lastExecution?.events ?? []}
            cancelling={cancel.isPending}
            onCancel={() => agentTask && cancel.mutate(agentTask.task_id)}
          />

            <Button size="small" onClick={() => setRunOpen(true)}>查看运行详情与来源</Button>
          </> },
          { key: 'pending', label: `审批 (${pending.data?.total ?? 0})`,
            children: <>{pending.error && <Alert type="error" message={errorMessage(pending.error)} action={<Button onClick={() => void pending.refetch()}>重试读取</Button>} />}<PendingActionPanel
              userId={userId}
              conversationId={conversationId}
              actions={pending.data?.records ?? []}
              onTask={task => {
                if (useAuthStore.getState().user?.user_id !== userId || task.session_id !== conversationId) return
                setRecovery(task.task_id, conversationId)
                setTask(task)
                setControlTab('nodes')
              }}
            /></>,
          },
          { key: 'proposal', label: '草稿', children: <StrategyProposalPanel data={strategyProposal.data} /> },
          { key: 'research', label: '研究', forceRender: true, children: <AgentResearchTasks key={`${userId}:${conversationId}`} userId={userId} conversationId={conversationId} /> },
        ]} />
      </aside>
    </div>
    <Drawer title="运行详情与证据来源" open={runOpen} onClose={() => setRunOpen(false)} size="large">
      <AgentRunPanel userId={userId} runId={selectedRunId} />
    </Drawer>
  </div>
}

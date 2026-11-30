import { useEffect } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Alert, Button, Card, Descriptions, Modal, Space, Tag, Typography, message } from 'antd'
import { submitTask } from '../../api/taskApi'
import { useCurrentUserId } from '../../hooks/useCurrentUserId'
import { useSessionStore } from '../../stores/sessionStore'
import { useTaskStore } from '../../stores/taskStore'
import { useAuthStore } from '../../stores/authStore'
import type { PublicSettings } from '../../types/settings'
import { TERMINAL_TASK_STATUSES } from '../../types/task'
import { TaskProgress } from '../tasks/TaskProgress'

function statusColor(status: string): string {
  if (status === 'success') return 'success'
  if (status === 'running') return 'processing'
  if (status === 'failed') return 'error'
  if (status === 'partial_success') return 'warning'
  return 'default'
}

export function SchedulerStatusPanel({ settings }: { settings: PublicSettings }) {
  const scheduler = settings.scheduler
  const ownerId = useCurrentUserId()
  const sessionId = useSessionStore((state) => state.sessionId)
  const activeTask = useTaskStore((state) => state.task)
  const setTask = useTaskStore((state) => state.setTask)
  const clearTask = useTaskStore((state) => state.clear)
  const queryClient = useQueryClient()
  const isCurrentOwner = () => {
    const auth = useAuthStore.getState()
    return auth.status === 'authed' && auth.user?.user_id === ownerId
  }

  const mutation = useMutation({
    mutationFn: async () => {
      clearTask()
      return submitTask({
        task_type: 'paper-profile.scheduler-manual',
        kwargs: {
          all_users: false,
          force: true,
          dry_run: false,
          output_dir: 'outputs',
        },
        owner_id: ownerId,
        session_id: sessionId,
        metadata: { surface: 'react-stage6-7', page: 'settings' },
        timeout_seconds: 997200,
        max_retries: 0,
      })
    },
    onSuccess: async (task) => {
      if (!isCurrentOwner() || task.owner_id !== ownerId) return
      setTask(task)
      message.success('我的日更任务已提交，可在任务中心查看')
      await queryClient.invalidateQueries({ queryKey: ['web', 'settings'] })
    },
    onError: (error) => {
      if (isCurrentOwner()) message.error(`任务提交失败：${String(error)}`)
    },
  })

  useEffect(() => {
    if (activeTask && TERMINAL_TASK_STATUSES.has(activeTask.status)) {
      void queryClient.invalidateQueries({ queryKey: ['web', 'settings'] })
      void queryClient.invalidateQueries({ queryKey: ['web', 'dashboard'] })
    }
  }, [activeTask, queryClient])

  const taskBusy = Boolean(activeTask && !TERMINAL_TASK_STATUSES.has(activeTask.status))

  if (settings.market_data?.mode === 'shared') {
    return <Card title="共享数据状态">
      <Descriptions column={1} size="small">
        <Descriptions.Item label="数据来源">平台现有数据库（所有用户共用）</Descriptions.Item>
        <Descriptions.Item label="当前信号日">{scheduler.latest_signal_date || '无数据'}</Descriptions.Item>
        <Descriptions.Item label="个人自动下载">已关闭</Descriptions.Item>
      </Descriptions>
      <Alert type={scheduler.stale ? 'warning' : 'info'} showIcon
        message={scheduler.stale ? '共享排名尚未更新到最近交易日' : '无需配置个人数据源'}
        description="数据由管理员统一维护。当前使用已有数据，不创建个人行情副本；个人策略、报告和模拟盘保持独立。" />
    </Card>
  }

  return (
    <Card title="我的自动更新运行状态">
      <Descriptions column={1} size="small">
        <Descriptions.Item label="计划状态">
          <Tag color={scheduler.enabled ? 'success' : 'default'}>
            {scheduler.enabled ? '已启用' : '未启用'}
          </Tag>
        </Descriptions.Item>
        <Descriptions.Item label="调度器进程">
          <Tag color={scheduler.runtime_running && scheduler.job_registered ? 'success' : 'warning'}>
            {scheduler.runtime_running && scheduler.job_registered ? '运行中' : '未注册'}
          </Tag>
        </Descriptions.Item>
        <Descriptions.Item label="计划时间">
          {String(scheduler.hour).padStart(2, '0')}:{String(scheduler.minute).padStart(2, '0')}（{scheduler.timezone || 'Asia/Shanghai'}）
        </Descriptions.Item>
        <Descriptions.Item label="下次运行">{scheduler.next_run_time || '—'}</Descriptions.Item>
        <Descriptions.Item label="上次开始">{scheduler.last_started_at || '—'}</Descriptions.Item>
        <Descriptions.Item label="上次完成">{scheduler.last_finished_at || '—'}</Descriptions.Item>
        <Descriptions.Item label="上次状态">
          <Tag color={statusColor(scheduler.last_status)}>{scheduler.last_status || 'unknown'}</Tag>
        </Descriptions.Item>
        <Descriptions.Item label="当前步骤">{scheduler.current_step || '—'}</Descriptions.Item>
        {scheduler.last_failed_step ? (
          <Descriptions.Item label="失败步骤"><Typography.Text type="danger">{scheduler.last_failed_step}</Typography.Text></Descriptions.Item>
        ) : null}
        <Descriptions.Item label="应有信号日">{scheduler.expected_signal_date || '—'}</Descriptions.Item>
        <Descriptions.Item label="当前信号日">
          <Tag color={scheduler.stale ? 'error' : 'success'}>{scheduler.latest_signal_date || '无数据'}</Tag>
        </Descriptions.Item>
      </Descriptions>

      {scheduler.stale ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginTop: 12 }}
          message="排名数据落后于最近交易日"
          description="启用补跑后，API 重启或错过计划时间会自动补跑；也可以立即运行。"
        />
      ) : null}
      {scheduler.last_error ? (
        <Alert
          type="error"
          showIcon
          style={{ marginTop: 12 }}
          message={scheduler.last_failed_step ? `上次失败：${scheduler.last_failed_step}` : '上次错误'}
          description={
            <Typography.Paragraph copyable style={{ whiteSpace: 'pre-wrap', marginBottom: 0 }}>
              {scheduler.last_error_type ? `${scheduler.last_error_type}: ` : ''}{scheduler.last_error}
            </Typography.Paragraph>
          }
        />
      ) : null}

      <Space direction="vertical" style={{ width: '100%', marginTop: 16 }}>
        <Button
          type="primary"
          loading={mutation.isPending}
          disabled={taskBusy}
          onClick={() => Modal.confirm({
            title: '确认立即执行我的日更？',
            content: '将使用你保存的 Tushare Token 下载行情和新闻，更新你的排名、推荐与模拟盘；不会更新其他用户。',
            okText: '确认运行',
            onOk: () => mutation.mutate(),
          })}
        >
          立即运行我的日更
        </Button>
        <Typography.Text type="secondary">
          自动任务由 FastAPI 常驻调度器执行，不依赖浏览器页面；使用你自己的数据源，只更新你的数据和模拟盘。
        </Typography.Text>
        {activeTask?.task_type === 'paper-profile.scheduler-manual' ? <TaskProgress task={activeTask} /> : null}
      </Space>
    </Card>
  )
}

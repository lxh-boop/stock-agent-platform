import { useState } from 'react'
import { Button, Descriptions, Drawer, List, Space, Tag, Typography } from 'antd'
import type { NewsEventRecord } from '../../types/news'
import { formatValue } from '../common/ValueText'

export function NewsEventTable({ records }: { records: NewsEventRecord[] }) {
  const [selected, setSelected] = useState<NewsEventRecord | null>(null)
  return <>
    <List className="compact-news-list" dataSource={records} pagination={{ pageSize: 20, showSizeChanger: true }}
      locale={{ emptyText: '暂无新闻事件' }} renderItem={item => <List.Item>
        <div className="compact-news-item">
          <Space wrap size={8} className="compact-news-meta"><Tag>{String(item.source || '新闻事件')}</Tag>
            <span>{String(item.publish_time || item.date || '—')}</span><span>{item.code} {item.name}</span></Space>
          <Button type="link" className="compact-news-title" onClick={() => setSelected(item)}>{String(item.title || '未命名事件')}</Button>
          {Boolean(item.summary || item.snippet) && <Typography.Paragraph type="secondary" ellipsis={{ rows: 2 }}>{String(item.summary || item.snippet)}</Typography.Paragraph>}
          <Button size="small" type="link" onClick={() => setSelected(item)}>查看详情</Button>
        </div>
      </List.Item>} />
    <Drawer title="新闻事件详情" open={Boolean(selected)} onClose={() => setSelected(null)} size="large">
      {selected && <><Typography.Title level={4}>{String(selected.title || '新闻事件')}</Typography.Title>
        <Descriptions column={1} size="small" items={Object.entries(selected).filter(([key]) => !['title', 'url'].includes(key)).map(([key, value]) => ({ key, label: key, children: formatValue(value) }))} />
        {selected.url && /^https?:\/\//i.test(String(selected.url)) && <Typography.Link href={String(selected.url)} target="_blank" rel="noreferrer">查看原文 ↗</Typography.Link>}
      </>}
    </Drawer>
  </>
}

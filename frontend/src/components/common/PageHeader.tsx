import { Button, Typography } from 'antd'
import { useDisplayStore } from '../../stores/displayStore'

export function PageHeader({ title, description }: { title: string; description: string }) {
  const { fontSize, comfortable, autoNavigation, setFontSize, toggleDensity, toggleNavigation } = useDisplayStore()
  return <div className="page-heading">
    <div className="page-heading-copy"><Typography.Title level={2}>{title}</Typography.Title>
      {description && <details className="page-description"><summary>说明</summary><Typography.Paragraph type="secondary">{description}</Typography.Paragraph></details>}
    </div>
    <div className="page-display-controls">
      <select aria-label="正文字号" value={fontSize} onChange={e => setFontSize(Number(e.target.value))}>
        {[12, 13, 14, 15].map(size => <option key={size} value={size}>{size}px</option>)}
      </select>
      <Button size="small" aria-pressed={comfortable} onClick={toggleDensity}>{comfortable ? '舒适' : '紧凑'}</Button>
      <Button size="small" aria-pressed={autoNavigation} onClick={toggleNavigation}>自动收缩：{autoNavigation ? '开' : '关'}</Button>
    </div>
  </div>
}

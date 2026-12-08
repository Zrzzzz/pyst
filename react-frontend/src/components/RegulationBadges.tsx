/**
 * 榜单中的监管状态标签
 */
import React from 'react'
import type { RegulationContext, RegulationDay } from '@/utils/regulation'
import { regulationStatus, formatYmd, EVENT_TYPE_LABEL } from '@/utils/regulation'
import './RegulationBadges.scss'

interface Props {
  ctx?: RegulationContext | null
  sim?: RegulationDay[] | null
}

export const RegulationBadges: React.FC<Props> = ({ ctx, sim }) => {
  const st = regulationStatus(ctx)
  if (!st || !ctx) return null
  const badges: { text: string; cls: string; title: string }[] = []
  const recentTitle = ctx.events
    .slice(0, 6)
    .map((e) => `${formatYmd(e.date)} ${EVENT_TYPE_LABEL[e.type] || e.type}${e.dir < 0 ? '(跌)' : ''} ${e.value ?? ''}`)
    .join('\n')

  if (st.severe) {
    const last = ctx.severe_recent[ctx.severe_recent.length - 1]
    badges.push({ text: '已严重异动', cls: 'severe', title: `${formatYmd(last.date)} ${EVENT_TYPE_LABEL[last.type] || last.type}\n${recentTitle}` })
  }
  if (st.countUp > 0) {
    badges.push({
      text: st.need ? `异动 ${st.countUp}/${st.need}` : `异动 ${st.countUp}`,
      cls: st.nextSevere ? 'severe-outline' : 'abnormal',
      title: `最近10个交易日同正向异常波动 ${st.countUp} 次${st.need ? `，达到 ${st.need} 次即严重异常波动` : ''}\n${recentTitle}`
    })
  }
  if (!st.severe && sim && sim[0]?.severe) {
    badges.push({ text: 'T+1触发严重', cls: 'warn', title: sim[0].severeReasons.join('；') })
  }
  if (st.suspended) {
    badges.push({ text: '停牌', cls: 'muted', title: `已 ${ctx.suspended_days} 个交易日无成交` })
  }
  if (badges.length === 0) return null
  return (
    <span className="reg-badges">
      {badges.map((b) => (
        <span key={b.text} className={`reg-badge ${b.cls}`} title={b.title}>
          {b.text}
        </span>
      ))}
    </span>
  )
}

export default RegulationBadges

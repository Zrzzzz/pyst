/**
 * 已监管股票 + 监管对涨幅的影响
 */
import React, { useEffect, useMemo, useState } from 'react'
import { Card, Table, Radio, Space, Tag, Alert, Spin } from '@arco-design/web-react'
import type { TableColumnProps } from '@arco-design/web-react'
import { getRegulatedStocks, getRegulationImpact } from '@/utils/api'
import type { RegulatedStock, ImpactGroup, ImpactResponse } from '@/utils/api'
import { EVENT_TYPE_LABEL, formatYmd } from '@/utils/regulation'
import './RegulationView.scss'

const STATUS_META: Record<RegulatedStock['status'], { text: string; color: string }> = {
  severe: { text: '严重异常波动', color: 'red' },
  next_severe: { text: '再同向异动即严重', color: 'orangered' },
  abnormal: { text: '异常波动', color: 'orange' }
}

const fmt = (v: number | null | undefined, suffix = '%') =>
  v === null || v === undefined ? '-' : `${v > 0 ? '+' : ''}${v.toFixed(2)}${suffix}`

const rate = (v: number | null | undefined) => (v === null || v === undefined ? '-' : `${v.toFixed(1)}%`)

const cls = (v: number | null | undefined) => (!v ? '' : v > 0 ? 'positive' : 'negative')

const eventText = (e: RegulatedStock['latest_event']) =>
  `${EVENT_TYPE_LABEL[e.type] || e.type}${e.dir < 0 ? '(跌)' : '(涨)'}`

/** 根据统计结果生成结论 */
const buildConclusions = (groups: ImpactGroup[]) => {
  const g = Object.fromEntries(groups.map((x) => [x.key, x]))
  const out: string[] = []
  const sev = g.SEV_UP
  const nearSev = g.NEAR_SEV10_UP
  if (sev && sev.n > 0 && nearSev && nearSev.n > 0) {
    out.push(
      `严重异常波动(涨)后次日：上涨率 ${sev.t1_up_rate}%、跌停率 ${sev.t1_limit_down_rate}%、T+5 中位 ${fmt(sev.t5_median)}；` +
        `同样强势但未触发的对照组：上涨率 ${nearSev.t1_up_rate}%、跌停率 ${nearSev.t1_limit_down_rate}%、T+5 中位 ${fmt(nearSev.t5_median)}（严重异动样本仅 ${sev.n} 个）。`
    )
  }
  const a1 = g.ABN3_UP_1
  const near = g.NEAR_ABN3_UP
  if (a1 && near && a1.n > 0 && near.n > 0) {
    out.push(
      `3日异常波动(涨)第1次后次日：涨停率 ${a1.t1_limit_up_rate}%、均值 ${fmt(a1.t1_mean)}；` +
        `接近阈值未触发的对照组：涨停率 ${near.t1_limit_up_rate}%、均值 ${fmt(near.t1_mean)}。` +
        ((a1.t1_mean ?? 0) >= (near.t1_mean ?? 0)
          ? '首次异常波动只是信息披露，触发后短线并未转弱。'
          : '触发异常波动后短线表现弱于对照组。')
    )
  }
  const last = g.ABN3_UP_LAST
  if (last && last.n > 0) {
    const weaker = a1 && (last.t1_limit_up_rate ?? 0) < (a1.t1_limit_up_rate ?? 0)
    out.push(
      `「再同向异动即严重」的股票次日：上涨率 ${last.t1_up_rate}%、涨停率 ${last.t1_limit_up_rate}%` +
        (weaker
          ? `，低于第1次异动（${a1?.t1_limit_up_rate}%），临近严重异常波动时上涨受到压制。`
          : `，第1次异动为 ${a1?.t1_limit_up_rate ?? '-'}%。`)
    )
  }
  return out
}

export const RegulationView: React.FC = () => {
  const [days, setDays] = useState(10)
  const [status, setStatus] = useState<'all' | RegulatedStock['status']>('all')
  const [direction, setDirection] = useState<'all' | 'up' | 'down'>('up')
  const [loaded, setLoaded] = useState<{ days: number; stocks: RegulatedStock[]; asOf: string | null } | null>(null)
  const [impact, setImpact] = useState<ImpactResponse | null>(null)
  const loading = loaded?.days !== days
  const stocks = useMemo(() => loaded?.stocks ?? [], [loaded])
  const asOf = loaded?.asOf ?? null

  useEffect(() => {
    let cancelled = false
    getRegulatedStocks(days)
      .then((res) => {
        if (!cancelled) {
          setLoaded({ days, stocks: res.code === 0 ? res.data.stocks || [] : [], asOf: res.data?.as_of ?? null })
        }
      })
      .catch((err) => {
        console.error('获取监管股票失败:', err)
        if (!cancelled) setLoaded({ days, stocks: [], asOf: null })
      })
    return () => {
      cancelled = true
    }
  }, [days])

  useEffect(() => {
    getRegulationImpact()
      .then((res) => res.code === 0 && setImpact(res.data))
      .catch((err) => console.error('获取监管影响失败:', err))
  }, [])

  const filtered = useMemo(
    () =>
      stocks.filter((s) => {
        if (status !== 'all' && s.status !== status) return false
        if (direction === 'up' && !s.events.some((e) => e.dir > 0)) return false
        if (direction === 'down' && !s.events.some((e) => e.dir < 0)) return false
        return true
      }),
    [stocks, status, direction]
  )

  const counts = useMemo(() => {
    const c = { severe: 0, next_severe: 0, abnormal: 0 }
    stocks.forEach((s) => (c[s.status] += 1))
    return c
  }, [stocks])

  const columns: TableColumnProps<RegulatedStock>[] = [
    { title: '代码', dataIndex: 'ts_code', width: 110, render: (v) => <span className="mono">{v}</span> },
    { title: '名称', dataIndex: 'name', width: 110 },
    { title: '板块', dataIndex: 'market', width: 80 },
    {
      title: '状态',
      dataIndex: 'status',
      width: 150,
      render: (v: RegulatedStock['status']) => <Tag color={STATUS_META[v].color}>{STATUS_META[v].text}</Tag>
    },
    {
      title: '最近事件',
      dataIndex: 'latest_event',
      render: (_, s) => (
        <span>
          {formatYmd(s.latest_event.date)} {eventText(s.latest_event)}
          {s.latest_event.value !== null && s.latest_event.value !== undefined && (
            <span className={cls(s.latest_event.value)}> {fmt(s.latest_event.value)}</span>
          )}
        </span>
      )
    },
    {
      title: '10日同向异动',
      width: 120,
      render: (_, s) => (
        <span>
          涨 {s.abn3_count_up}
          {s.sev_cnt_required ? `/${s.sev_cnt_required}` : ''}
          {s.abn3_count_down > 0 && <span className="muted"> · 跌 {s.abn3_count_down}</span>}
        </span>
      )
    },
    {
      title: '公告后涨跌',
      dataIndex: 'change_since_event',
      width: 110,
      sorter: (a, b) => (a.change_since_event ?? 0) - (b.change_since_event ?? 0),
      render: (v) => <span className={cls(v)}>{fmt(v)}</span>
    },
    { title: '现价', dataIndex: 'last_close', width: 80, render: (v) => (v ? v.toFixed(2) : '-') }
  ]

  const impactColumns: TableColumnProps<ImpactGroup>[] = [
    { title: '分组', dataIndex: 'label', width: 240 },
    { title: '样本', dataIndex: 'n', width: 70 },
    { title: '次日均值', dataIndex: 't1_mean', render: (v) => <span className={cls(v)}>{fmt(v)}</span> },
    { title: '次日中位', dataIndex: 't1_median', render: (v) => <span className={cls(v)}>{fmt(v)}</span> },
    { title: '次日上涨率', dataIndex: 't1_up_rate', render: (v) => rate(v) },
    { title: '次日涨停率', dataIndex: 't1_limit_up_rate', render: (v) => rate(v) },
    { title: '次日跌停率', dataIndex: 't1_limit_down_rate', render: (v) => rate(v) },
    { title: 'T+3中位', dataIndex: 't3_median', render: (v) => <span className={cls(v)}>{fmt(v)}</span> },
    { title: 'T+5中位', dataIndex: 't5_median', render: (v) => <span className={cls(v)}>{fmt(v)}</span> },
    { title: '次日停牌', dataIndex: 'suspend_rate', render: (v) => rate(v) }
  ]

  const conclusions = impact ? buildConclusions(impact.groups) : []

  return (
    <div className="regulation-view">
      <Alert
        type="info"
        title="规则说明（已用交易所公布数据回测校验）"
        content={
          <ul className="rule-list">
            <li>异常波动：连续≤3个交易日收盘价涨跌幅偏离值累计达到 ±20%（主板）/ ±30%（创业板、科创板），触发后自次一交易日重新计算</li>
            <li>严重异常波动：10日内同向异常波动达 4 次（主板）/ 3 次（创业板、科创板）；≤10日偏离累计 +100% / −50%；≤30日偏离累计 +200% / −70%</li>
            <li>偏离值 = 股票区间涨幅（逐日连乘，含除权）− 对应指数涨幅；沪主板用上证A指，深主板深证A指，创业板创业板综，科创板科创50</li>
          </ul>
        }
        closable={false}
        style={{ marginBottom: '1.5rem' }}
      />

      <Card
        title={
          <Space>
            <span>📉 监管对涨幅的影响</span>
            {impact?.start && (
              <Tag>
                {formatYmd(impact.start)} ~ {formatYmd(impact.end)}
              </Tag>
            )}
          </Space>
        }
        style={{ marginBottom: '1.5rem' }}
      >
        {impact ? (
          <>
            {conclusions.length > 0 && (
              <ul className="conclusions">
                {conclusions.map((c) => (
                  <li key={c}>{c}</li>
                ))}
              </ul>
            )}
            <Table
              rowKey="key"
              columns={impactColumns}
              data={impact.groups}
              pagination={false}
              size="small"
              scroll={{ x: 1000 }}
            />
            <div className="footnote">
              以公告日收盘价为基准；涨停 / 跌停按板块涨跌幅限制判断；样本期受本地日线数据长度限制，严重异常波动样本较少，仅供参考。
            </div>
          </>
        ) : (
          <Spin />
        )}
      </Card>

      <Card
        title={
          <Space wrap>
            <span>🚨 已监管股票</span>
            {asOf && <Tag>截至 {formatYmd(asOf)}</Tag>}
            <Tag color="red">严重 {counts.severe}</Tag>
            <Tag color="orangered">再异动即严重 {counts.next_severe}</Tag>
            <Tag color="orange">异常波动 {counts.abnormal}</Tag>
          </Space>
        }
        extra={
          <Space wrap>
            <Radio.Group type="button" size="small" value={days} onChange={setDays}>
              <Radio value={5}>近5日</Radio>
              <Radio value={10}>近10日</Radio>
              <Radio value={20}>近20日</Radio>
            </Radio.Group>
            <Radio.Group type="button" size="small" value={direction} onChange={setDirection}>
              <Radio value="up">涨</Radio>
              <Radio value="down">跌</Radio>
              <Radio value="all">全部</Radio>
            </Radio.Group>
            <Radio.Group type="button" size="small" value={status} onChange={setStatus}>
              <Radio value="all">全部</Radio>
              <Radio value="severe">严重</Radio>
              <Radio value="next_severe">再异动即严重</Radio>
              <Radio value="abnormal">异常波动</Radio>
            </Radio.Group>
          </Space>
        }
      >
        <Table
          rowKey="ts_code"
          loading={loading}
          columns={columns}
          data={filtered}
          size="small"
          scroll={{ x: 900 }}
          pagination={{ pageSize: 30, sizeCanChange: false }}
          expandedRowRender={(s) => (
            <div className="event-history">
              {s.events.map((e) => (
                <div key={`${e.date}-${e.type}-${e.dir}`} className="event-line">
                  <span className="mono">{formatYmd(e.date)}</span>
                  <Tag size="small" color={e.type === 'ABN3' ? 'orange' : 'red'}>
                    {EVENT_TYPE_LABEL[e.type] || e.type}
                    {e.dir < 0 ? '(跌)' : '(涨)'}
                  </Tag>
                  {e.value !== null && e.value !== undefined && <span className={cls(e.value)}>{fmt(e.value)}</span>}
                  {e.start && (
                    <span className="muted">
                      期间 {formatYmd(e.start)} ~ {formatYmd(e.end)}
                    </span>
                  )}
                  {e.reason && <span className="muted">{e.reason}</span>}
                </div>
              ))}
            </div>
          )}
        />
      </Card>
    </div>
  )
}

export default RegulationView

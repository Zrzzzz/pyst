/**
 * 交易所监管规则模拟（与后端 regulation.py 保持一致，已用交易所公布数据回测校验）
 *
 * 偏离值 = (∏ 每日 收盘/前收 − 1)×100 − (指数期末收盘/期初前收 − 1)×100
 * 异常波动：连续 ≤3 个交易日偏离值累计达到 ±阈值（主板 20%，创业板/科创板 30%），触发后次日重新计算
 * 严重异常波动：
 *   - ≤10 个交易日累计 ≥ +100% / ≤ −50%
 *   - ≤30 个交易日累计 ≥ +200% / ≤ −70%
 *   - 10 个交易日内同向异常波动达到 N 次（主板 4 次，创业板/科创板 3 次）
 *   - 触发后重新计算：上交所仅重置被触发的指标，深交所 10 日/30 日一起重置
 * T+n 期间假设对应指数不涨不跌。
 */

export interface RegulationRule {
  board: string
  exchange: string
  abn3: number
  sev_cnt: number | null
  limit: number
  joint_severe_reset: boolean
  index_code: string
  sev10_up: number
  sev10_down: number
  sev30_up: number
  sev30_down: number
}

export interface RegulationEvent {
  date: string
  type: 'ABN3' | 'SEV_CNT' | 'SEV10' | 'SEV30'
  dir: number
  value?: number | null
  start?: string | null
  end?: string | null
  reason?: string
}

export interface RegulationContext {
  rule: RegulationRule
  as_of: string
  history: { date: string; r: number; ir: number; close: number }[]
  reset_abn3: number
  reset_sev10: number
  reset_sev30: number
  suspended_days: number
  abn3_recent: { date: string; dir: number; ago: number }[]
  abn3_count_up: number
  abn3_count_down: number
  severe_recent: { date: string; type: string; dir: number }[]
  events: RegulationEvent[]
}

export interface RegulationDay {
  day: number
  dailyPct: number
  close: number
  /** 当日是否触发 3 日异常波动 */
  abn3: boolean
  abn3Dev: number
  /** 当日收盘后，最近 10 个交易日内同向（正向）异常波动次数 */
  countUp: number
  countRequired: number | null
  /** 当日是否触发严重异常波动 */
  severe: boolean
  severeReasons: string[]
  /** 当前 10 日 / 30 日窗口最大偏离值 */
  dev10: number
  dev30: number
  /** 当日最多还能涨多少（相对前一日收盘）而不触发 3 日异常波动 */
  capAbn3Pct: number
  /** 当日最多还能涨多少而不触发任何严重异常波动（含同向次数规则） */
  capSeverePct: number
  capSeverePrice: number
}

const EPS = 0.01
export const EVENT_TYPE_LABEL: Record<string, string> = {
  ABN3: '异常波动',
  SEV_CNT: '严重异动·同向次数',
  SEV10: '严重异动·10日',
  SEV30: '严重异动·30日'
}

const windowDev = (rs: number[], irs: number[], j: number, n: number) => {
  let sp = 1
  let ip = 1
  for (let k = j; k <= n; k++) {
    sp *= rs[k]
    ip *= irs[k]
  }
  return (sp - 1) * 100 - (ip - 1) * 100
}

/**
 * 当日收盘价比值 x 的上限：使所有窗口 [j, n] 的偏离值都 < threshold
 * 返回对应的当日涨幅上限（%）
 */
const capPct = (rs: number[], irs: number[], n: number, from: number, threshold: number) => {
  let minX = Infinity
  for (let j = from; j <= n; j++) {
    let p = 1
    for (let k = j; k < n; k++) p *= rs[k]
    let ip = 1
    for (let k = j; k <= n; k++) ip *= irs[k]
    const x = (1 + threshold / 100 + (ip - 1)) / p
    minX = Math.min(minX, x)
  }
  return (minX - 1) * 100
}

/**
 * 按 T+1..T+N 的每日涨幅（%）模拟监管规则
 * indexPcts：对应指数每日涨幅（%），默认 0（指数不涨不跌）
 */
export const simulateRegulation = (
  ctx: RegulationContext | null | undefined,
  dailyPcts: number[],
  indexPcts: number[] = []
): RegulationDay[] | null => {
  if (!ctx || !ctx.history || ctx.history.length === 0) return null
  const rule = ctx.rule
  const rs = ctx.history.map((h) => h.r)
  const irs = ctx.history.map((h) => h.ir)
  let close = ctx.history[ctx.history.length - 1].close
  let reset3 = ctx.reset_abn3
  let reset10 = ctx.reset_sev10
  let reset30 = ctx.reset_sev30
  // 异常波动事件位置：以最后一个市场交易日为 0，T+k 为 k
  let abnEvents = ctx.abn3_recent.map((e) => ({ pos: -e.ago, dir: e.dir }))
  const result: RegulationDay[] = []

  dailyPcts.forEach((pct, idx) => {
    const k = idx + 1
    const n = rs.length
    const countBefore = abnEvents.filter((e) => e.dir === 1 && e.pos >= k - 9 && e.pos <= k).length

    // ---- 先算当日上限（基于之前的路径） ----
    rs.push(1)
    irs.push(1 + (indexPcts[idx] ?? 0) / 100)
    const from3 = Math.max(reset3, n - 2)
    const from10 = Math.max(reset10, n - 9)
    const from30 = Math.max(reset30, n - 29)
    const capAbn3 = capPct(rs, irs, n, from3, rule.abn3 - EPS)
    let capSevere = Math.min(
      capPct(rs, irs, n, from10, rule.sev10_up - EPS),
      capPct(rs, irs, n, from30, rule.sev30_up - EPS)
    )
    if (rule.sev_cnt && countBefore + 1 >= rule.sev_cnt) {
      capSevere = Math.min(capSevere, capAbn3)
    }

    // ---- 再按实际假设涨幅走一天 ----
    const r = 1 + pct / 100
    rs[n] = r
    close = parseFloat((close * r).toFixed(2))

    let abnHit: number | null = null
    for (let j = from3; j <= n; j++) {
      const dev = windowDev(rs, irs, j, n)
      if (Math.abs(dev) >= rule.abn3 - EPS && (abnHit === null || Math.abs(dev) > Math.abs(abnHit))) abnHit = dev
    }
    const severeReasons: string[] = []
    let clearDir = 0
    if (abnHit !== null) {
      const dir = abnHit > 0 ? 1 : -1
      abnEvents.push({ pos: k, dir })
      reset3 = n + 1
      const same = abnEvents.filter((e) => e.dir === dir && e.pos >= k - 9 && e.pos <= k).length
      if (rule.sev_cnt && same >= rule.sev_cnt) {
        severeReasons.push(`10日内${same}次同${dir > 0 ? '正' : '负'}向异常波动`)
        clearDir = dir
      }
    }
    // 当日展示的同向次数包含当日（触发严重后，之后的交易日重新计数）
    const countUp = abnEvents.filter((e) => e.dir === 1 && e.pos >= k - 9 && e.pos <= k).length
    if (clearDir) abnEvents = abnEvents.filter((e) => e.dir !== clearDir)

    // 返回 [最大正向偏离, 触发值(无触发为 null)]
    const scan = (from: number, up: number, down: number): [number, number | null] => {
      let maxDev = 0
      let hit: number | null = null
      for (let j = from; j <= n; j++) {
        const dev = windowDev(rs, irs, j, n)
        if (dev > maxDev) maxDev = dev
        if ((dev >= up - EPS || dev <= down + EPS) && (hit === null || Math.abs(dev) > Math.abs(hit))) hit = dev
      }
      return [maxDev, hit]
    }
    const [dev10, hit10] = scan(from10, rule.sev10_up, rule.sev10_down)
    const [dev30, hit30] = scan(from30, rule.sev30_up, rule.sev30_down)
    const sev10 = hit10 !== null
    const sev30 = hit30 !== null
    if (hit10 !== null) severeReasons.push(`10日偏离${hit10.toFixed(2)}%`)
    if (hit30 !== null) severeReasons.push(`30日偏离${hit30.toFixed(2)}%`)
    if (sev10 || sev30) {
      if (rule.joint_severe_reset) {
        reset10 = n + 1
        reset30 = n + 1
      } else {
        if (sev10) reset10 = n + 1
        if (sev30) reset30 = n + 1
      }
    }

    const prevClose = close / r
    result.push({
      day: k,
      dailyPct: pct,
      close,
      abn3: abnHit !== null,
      abn3Dev: abnHit ?? 0,
      countUp,
      countRequired: rule.sev_cnt,
      severe: severeReasons.length > 0,
      severeReasons,
      dev10,
      dev30,
      capAbn3Pct: capAbn3,
      capSeverePct: capSevere,
      capSeverePrice: parseFloat((prevClose * (1 + capSevere / 100)).toFixed(2))
    })
  })
  return result
}

/** 榜单上展示的当前监管状态 */
export const regulationStatus = (ctx: RegulationContext | null | undefined) => {
  if (!ctx) return null
  const need = ctx.rule.sev_cnt
  const severe = ctx.severe_recent.length > 0
  const up = ctx.abn3_count_up
  return {
    severe,
    countUp: up,
    countDown: ctx.abn3_count_down,
    need,
    nextSevere: !!need && up >= need - 1,
    suspended: ctx.suspended_days > 0
  }
}

export const formatYmd = (d?: string | null) => (d && d.length === 8 ? `${d.slice(4, 6)}-${d.slice(6)}` : d || '-')

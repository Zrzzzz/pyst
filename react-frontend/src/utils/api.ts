/**
 * API 请求工具
 */
import axios, { AxiosError } from 'axios'
import type { RegulationContext, RegulationDay, RegulationEvent } from './regulation'

// ============ 类型定义 ============

export interface ApiResponse<T = any> {
  code: number
  message: string
  data: T
  count?: Record<string, number>
  from_cache?: boolean
}

export interface PriceData {
  trade_date: string
  open: number
  high: number
  low: number
  close: number
  pre_close: number
}

export interface StockData {
  // 基础信息
  ts_code: string
  name: string
  market: string

  // 涨幅数据
  price_change_pct: number
  index_change_pct: number
  deviation: number

  // 价格数据
  start_price: number
  end_price: number
  low_price: number
  low_date: string
  start_date: string
  end_date: string

  // 涨停相关
  limit_up: number
  threshold?: number
  remaining_limit_ups?: number

  // 详细数据
  stock_prices: PriceData[]
  index_prices: PriceData[]

  // 其他字段
  price_change_low_pct?: number
  index_change_low_pct?: number
  deviation_low?: number
  deviation_date_range?: string

  // 索引（前端添加）
  index?: number

  // T+n 计算相关
  baseDays?: number // 基础天数（10 或 30）
  extraPercent?: number[] // T+1 到 T+5 的涨幅百分比
  tPlusData?: Record<number, any> // T+1 到 T+5 的计算数据

  // 交易所监管
  regulation?: RegulationContext | null // 后端提供的监管上下文
  regulationSim?: RegulationDay[] | null // 按 extraPercent 模拟的 T+1~T+5 监管结果

  [key: string]: any
}

export interface ChangelogItem {
  version: string
  date: string
  changes: string[]
}

export interface BothStocksResponse {
  stocks_10: StockData[]
  stocks_30: StockData[]
}

export interface RegulatedStock {
  ts_code: string
  name: string
  market: string | null
  exchange: string
  status: 'severe' | 'next_severe' | 'abnormal'
  latest_event: RegulationEvent
  events: RegulationEvent[]
  abn3_count_up: number
  abn3_count_down: number
  sev_cnt_required: number | null
  remaining_to_severe: number | null
  last_close: number | null
  last_date: string | null
  change_since_event: number | null
  regulation: RegulationContext | null
}

export interface RegulatedStocksResponse {
  as_of: string | null
  days: number
  stocks: RegulatedStock[]
}

export interface ImpactGroup {
  key: string
  label: string
  n: number
  suspend_rate: number | null
  t1_mean: number | null
  t1_median: number | null
  t1_up_rate: number | null
  t1_limit_up_rate: number | null
  t1_limit_down_rate: number | null
  t3_mean: number | null
  t3_median: number | null
  n3: number
  t5_mean: number | null
  t5_median: number | null
  n5: number
}

export interface ImpactResponse {
  groups: ImpactGroup[]
  start: string | null
  end: string | null
}

// ============ API 实例 ============

const api = axios.create({
  baseURL: '/api',
  timeout: 30000
})

// 响应拦截器
api.interceptors.response.use(
  (response) => response,
  (error: AxiosError) => {
    console.error('API 请求错误:', error.message)
    return Promise.reject(error)
  }
)

/**
 * 获取双榜数据（10日和30日偏离值榜）
 */
export const getBothStocks = async (): Promise<ApiResponse<BothStocksResponse>> => {
  try {
    const { data } = await api.get<ApiResponse<BothStocksResponse>>('/stocks/both')
    return data
  } catch (error) {
    console.error('获取双榜数据失败:', error)
    throw error
  }
}

/**
 * 获取更新日志
 */
export const getChangelog = async (): Promise<ApiResponse<ChangelogItem[]>> => {
  try {
    const { data } = await api.get<ApiResponse<ChangelogItem[]>>('/changelog')
    return data
  } catch (error) {
    console.error('获取更新日志失败:', error)
    throw error
  }
}

/**
 * 获取最近 N 个交易日被交易所公布异常波动 / 严重异常波动的股票
 */
export const getRegulatedStocks = async (days = 10): Promise<ApiResponse<RegulatedStocksResponse>> => {
  const { data } = await api.get<ApiResponse<RegulatedStocksResponse>>('/regulation/stocks', { params: { days } })
  return data
}

/**
 * 获取监管对后续涨幅的影响统计
 */
export const getRegulationImpact = async (): Promise<ApiResponse<ImpactResponse>> => {
  const { data } = await api.get<ApiResponse<ImpactResponse>>('/regulation/impact')
  return data
}

export default api

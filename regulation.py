"""
交易所监管（异常波动 / 严重异常波动）模块

数据来源：
- 上交所「交易公开信息」：query.sse.com.cn（主板 + 科创板），需浏览器 TLS 指纹（curl_cffi）
- 深交所「竞价交易公开信息」：www.szse.cn/api/report/ShowReport

只保留与监管规则相关的事件：
- ABN3     连续 3 个交易日内收盘价格涨跌幅偏离值累计达到阈值（异常波动）
- SEV_CNT  连续 10 个交易日内 N 次出现同向异常波动（严重异常波动）
- SEV10    连续 10 个交易日内收盘价格涨跌幅偏离值累计达到 +100% / -50%（严重异常波动）
- SEV30    连续 30 个交易日内收盘价格涨跌幅偏离值累计达到 +200% / -70%（严重异常波动）
"""
import json
import re
import time
from datetime import datetime

import requests
from curl_cffi import requests as cffi_requests
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

import logger_config  # noqa: F401  必须在导入 logger 之前
from loguru import logger
from database import get_session, close_session, RegulatoryEvent, RegulatorySyncLog, TradeCal

EVENT_TYPE_NAMES = {
    'ABN3': '异常波动',
    'SEV_CNT': '严重异常波动(同向次数)',
    'SEV10': '严重异常波动(10日)',
    'SEV30': '严重异常波动(30日)',
}
SEVERE_TYPES = ('SEV_CNT', 'SEV10', 'SEV30')

# ============ 交易所披露原因代码映射 ============
# 上交所主板（queryAllTradeOpenDate.do）
SSE_MAIN_CODES = {
    '1': ('ABN3', 1), '2': ('ABN3', -1),      # 非 ST 3日累计偏离 ±20%
    '3': ('ABN3', 1), '4': ('ABN3', -1),      # ST/*ST 3日累计偏离
    'Z3': ('SEV_CNT', 1), 'Z4': ('SEV_CNT', -1),
    'Z5': ('SEV10', 1), 'Z6': ('SEV10', -1),
    'Z7': ('SEV30', 1), 'Z8': ('SEV30', -1),
}
# 上交所科创板（queryKCBTradeInfo.do）
SSE_STAR_CODES = {
    '5': ('ABN3', 1), '6': ('ABN3', -1),      # 3日累计偏离 ±30%
    '7': ('SEV_CNT', 1), '8': ('SEV_CNT', -1),
    '9': ('SEV10', 1), '10': ('SEV10', -1),
    '11': ('SEV30', 1), '12': ('SEV30', -1),
}

SSE_BASE = 'https://query.sse.com.cn/marketdata/tradedata/'
SZSE_API = 'https://www.szse.cn/api/report'
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'


def _to_float(v):
    try:
        return float(str(v).replace(',', '').replace('%', ''))
    except (TypeError, ValueError):
        return None


def _ymd(s):
    """'2026-11-27' / '20261127' → '20261127'"""
    if not s:
        return None
    s = str(s).strip().replace('-', '')
    return s[:8] if len(s) >= 8 else None


# ============ 上交所 ============

def _sse_get(endpoint, trade_date):
    r = cffi_requests.get(
        SSE_BASE + endpoint,
        params={'jsonCallBack': 'cb', 'tradeDate': trade_date},
        headers={'Referer': 'https://www.sse.com.cn/'},
        impersonate='chrome',
        timeout=20,
    )
    r.raise_for_status()
    t = r.text
    return json.loads(t[t.find('(') + 1:t.rfind(')')])


def fetch_sse_events(trade_date):
    """
    抓取上交所某交易日的监管事件。
    返回 (events, ok)。ok=False 表示当日数据尚未发布或请求失败（不记同步日志，下次重试）
    """
    events = []
    ok = True
    for endpoint, mapping in (('queryAllTradeOpenDate.do', SSE_MAIN_CODES),
                              ('queryKCBTradeInfo.do', SSE_STAR_CODES)):
        try:
            data = _sse_get(endpoint, trade_date)
        except Exception as e:
            logger.warning(f"上交所 {endpoint} {trade_date} 请求失败: {e}")
            ok = False
            continue

        rows = (data.get('pageHelp') or {}).get('data') or []
        returned_date = data.get('tradeDate') or (rows[0].get('tradeDate') if rows else None)
        if not rows or (returned_date and returned_date != trade_date):
            # 主板每个交易日都会有单日上榜数据，空说明还没发布
            if endpoint == 'queryAllTradeOpenDate.do':
                ok = False
            continue

        for row in rows:
            ref = str(row.get('refType'))
            if ref not in mapping or row.get('secType', 'A') != 'A':
                continue
            event_type, direction = mapping[ref]
            value = _to_float(row.get('secValue', row.get('secIndct')))
            start = row.get('abnormalStart') or row.get('unnormalStart') or row.get('unnormalStartDate')
            end = row.get('abnormalEnd') or row.get('unnormalEnd') or row.get('unnormalEndDate')
            events.append({
                'ts_code': f"{row['secCode']}.SH",
                'name': row.get('secAbbr'),
                'exchange': 'SSE',
                'ann_date': trade_date,
                'event_type': event_type,
                'direction': direction,
                'value': value,
                'period_start': _ymd(start),
                'period_end': _ymd(end),
                'source_code': ('STAR-' if 'KCB' in endpoint else '') + ref,
                'reason': EVENT_TYPE_NAMES[event_type],
            })
    return events, ok


# ============ 深交所 ============

def _szse_session():
    s = requests.Session()
    s.headers.update({'User-Agent': UA, 'Referer': 'https://www.szse.cn/disclosure/deal/public/index.html'})
    return s


def _szse_classify(zbdm, plyy):
    """根据深交所 ZBDM 代码 + 披露原因文本归类"""
    direction = -1 if ('跌幅' in plyy or '负向' in plyy) else 1
    if '次' in plyy and '同向' in plyy or '同正向' in plyy or '同负向' in plyy:
        return 'SEV_CNT', direction
    if '严重异常' in plyy:
        return 'SEV', direction          # 10 日 / 30 日需要看异常期间长度
    if zbdm == '1001' or plyy.startswith('异常期间'):
        return 'ABN3', direction
    return None, None


def fetch_szse_events(start_date, end_date, count_trading_days=None):
    """
    抓取深交所 [start_date, end_date] 的监管事件（日期 YYYYMMDD）。
    返回 (events, dates_with_data)
    """
    s = _szse_session()
    params = {
        'SHOWTYPE': 'JSON', 'CATALOGID': '1842_xxpl', 'TABKEY': 'tab1',
        'txtStart': f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}",
        'txtEnd': f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:]}",
    }
    rows = []
    page, page_count = 1, 1
    while page <= page_count:
        r = s.get(f"{SZSE_API}/ShowReport/data", params={**params, 'PAGENO': page}, timeout=20)
        r.raise_for_status()
        tab = r.json()[0]
        page_count = int(tab['metadata'].get('pagecount') or 1)
        rows.extend(tab.get('data') or [])
        page += 1
        time.sleep(0.15)

    dates_with_data = {_ymd(r['dqrq']) for r in rows}
    events = []
    for row in rows:
        code = row.get('zqdm', '')
        if not code.startswith(('00', '30')):   # 只要 A 股（主板 00x、创业板 30x）
            continue
        plyy = re.sub(r'<[^>]+>', '', row.get('plyy', ''))
        m = re.search(r"ZBDM=(\w+)", row.get('bz', ''))
        zbdm = m.group(1) if m else ''
        event_type, direction = _szse_classify(zbdm, plyy)
        if not event_type:
            continue

        value_m = re.search(r'(-?[\d.]+)%', plyy)
        value = float(value_m.group(1)) if value_m else None
        period_start = period_end = None

        if event_type in ('SEV', 'SEV_CNT'):
            # 严重异常波动：查明细拿异常期间，用期间长度区分 10 日 / 30 日
            pm = re.search(r"a-param='([^']+)'", row.get('bz', ''))
            if pm:
                try:
                    detail = s.get(f"{SZSE_API}{pm.group(1)}", timeout=20).json()
                    ycqj = detail[0]['data'][0].get('ycqj', '')
                    parts = re.findall(r'\d{4}-\d{2}-\d{2}', ycqj)
                    if len(parts) == 2:
                        period_start, period_end = _ymd(parts[0]), _ymd(parts[1])
                    time.sleep(0.15)
                except Exception as e:
                    logger.warning(f"深交所严重异常明细获取失败 {code}: {e}")
            if event_type == 'SEV':
                days = count_trading_days(period_start, period_end) if (count_trading_days and period_start) else None
                event_type = 'SEV30' if (days and days > 10) or (value is not None and abs(value) >= 150) else 'SEV10'

        events.append({
            'ts_code': f"{code}.SZ",
            'name': row.get('zqjc'),
            'exchange': 'SZSE',
            'ann_date': _ymd(row['dqrq']),
            'event_type': event_type,
            'direction': direction,
            'value': value,
            'period_start': period_start,
            'period_end': period_end,
            'source_code': zbdm,
            'reason': plyy[:200],
        })
    return events, dates_with_data


# ============ 同步入库 ============

def _upsert_events(session, events):
    if not events:
        return
    for i in range(0, len(events), 300):
        stmt = sqlite_insert(RegulatoryEvent).values(events[i:i + 300])
        stmt = stmt.on_conflict_do_update(
            index_elements=['ts_code', 'ann_date', 'event_type', 'direction'],
            set_={k: getattr(stmt.excluded, k) for k in
                  ('name', 'value', 'period_start', 'period_end', 'source_code', 'reason')},
        )
        session.execute(stmt)


def _mark_synced(session, exchange, dates, counts):
    for d in dates:
        stmt = sqlite_insert(RegulatorySyncLog).values(
            exchange=exchange, trade_date=d, event_count=counts.get(d, 0), created_at=datetime.now())
        stmt = stmt.on_conflict_do_update(index_elements=['exchange', 'trade_date'],
                                          set_={'event_count': stmt.excluded.event_count})
        session.execute(stmt)


def sync_regulatory_events(lookback_days=60, end_date=None):
    """
    同步最近 lookback_days 个交易日的交易所监管事件（已同步过的交易日跳过）。
    end_date 默认今天；当天数据未发布时不会记同步日志，下次自动重试。
    """
    session = get_session()
    try:
        end_date = end_date or datetime.now().strftime('%Y%m%d')
        days = [r[0] for r in session.query(TradeCal.cal_date).filter(
            TradeCal.exchange == 'SSE', TradeCal.is_open == '1', TradeCal.cal_date <= end_date
        ).order_by(TradeCal.cal_date.desc()).limit(lookback_days).all()]
        days.sort()
        if not days:
            logger.warning("交易日历为空，跳过监管事件同步")
            return

        def count_trading_days(start, end):
            return session.query(TradeCal).filter(
                TradeCal.exchange == 'SSE', TradeCal.is_open == '1',
                TradeCal.cal_date >= start, TradeCal.cal_date <= end).count()

        # ---- 上交所：逐日 ----
        synced = {r[0] for r in session.query(RegulatorySyncLog.trade_date).filter(
            RegulatorySyncLog.exchange == 'SSE', RegulatorySyncLog.trade_date.in_(days)).all()}
        missing = [d for d in days if d not in synced]
        logger.info(f"上交所监管事件：需同步 {len(missing)} 个交易日")
        for d in missing:
            events, ok = fetch_sse_events(d)
            _upsert_events(session, events)
            if ok:
                _mark_synced(session, 'SSE', [d], {d: len(events)})
            session.commit()
            time.sleep(0.3)

        # ---- 深交所：按区间分页 ----
        synced = {r[0] for r in session.query(RegulatorySyncLog.trade_date).filter(
            RegulatorySyncLog.exchange == 'SZSE', RegulatorySyncLog.trade_date.in_(days)).all()}
        missing = [d for d in days if d not in synced]
        logger.info(f"深交所监管事件：需同步 {len(missing)} 个交易日")
        if missing:
            try:
                events, dates_with_data = fetch_szse_events(missing[0], missing[-1], count_trading_days)
                _upsert_events(session, events)
                counts = {}
                for e in events:
                    counts[e['ann_date']] = counts.get(e['ann_date'], 0) + 1
                _mark_synced(session, 'SZSE', [d for d in missing if d in dates_with_data], counts)
                session.commit()
            except Exception as e:
                session.rollback()
                logger.error(f"深交所监管事件同步失败: {e}")

        total = session.query(RegulatoryEvent).count()
        logger.info(f"监管事件同步完成，库中共 {total} 条")
    except Exception as e:
        session.rollback()
        logger.error(f"监管事件同步失败: {e}")
    finally:
        close_session(session)


# ============ 监管规则（已用 2026-08~12 交易所公布数据回测校验） ============
#
# 偏离值 = (∏ 区间内每日 收盘价/前收价 − 1)×100 − (指数期末收盘/指数期初前收 − 1)×100
#   · 股票用逐日连乘，自动处理除权除息
# 异常波动（ABN3）：连续 ≤3 个交易日偏离值累计达到 ±阈值
#   · 触发后自次一交易日重新计算；停牌复牌后自复牌日重新计算
# 严重异常波动：
#   · SEV10：≤10 个交易日累计 ≥ +100% 或 ≤ −50%
#   · SEV30：≤30 个交易日累计 ≥ +200% 或 ≤ −70%
#   · 触发后重新计算：上交所仅重置被触发的指标；深交所 10 日 / 30 日一起重置
#   · SEV_CNT：最近 10 个交易日内同向异常波动次数达到 N 次
BOARD_RULES = {
    '主板': {'abn3': 20, 'sev_cnt': 4, 'limit': 10},
    '创业板': {'abn3': 30, 'sev_cnt': 3, 'limit': 20},
    '科创板': {'abn3': 30, 'sev_cnt': 3, 'limit': 20},
    '北交所': {'abn3': 40, 'sev_cnt': None, 'limit': 30},   # 北交所未校验
}
SEV_RULES = {'SEV10': (10, 100, -50), 'SEV30': (30, 200, -70)}
EPS = 0.01   # 交易所按两位小数比较，留一点容差


def regulation_index_code(ts_code, market):
    """监管偏离值对应的指数（沪市主板为上证A指 000002.SH）"""
    if market == '主板':
        return '399107.SZ' if ts_code.endswith('.SZ') else '000002.SH'
    return {'创业板': '399102.SZ', '科创板': '000688.SH', '北交所': '899050.BJ'}.get(market, '000002.SH')


def stock_rule(ts_code, market):
    rule = dict(BOARD_RULES.get(market, BOARD_RULES['主板']))
    rule.update({
        'board': market,
        'exchange': 'SZSE' if ts_code.endswith('.SZ') else ('BSE' if ts_code.endswith('.BJ') else 'SSE'),
        'joint_severe_reset': ts_code.endswith('.SZ'),
        'index_code': regulation_index_code(ts_code, market),
        'sev10_up': 100, 'sev10_down': -50, 'sev30_up': 200, 'sev30_down': -70,
    })
    return rule


def _window_dev(rs, irs, j, n):
    """rs/irs: 每日收盘/前收比值序列；返回 [j, n] 区间偏离值(%)"""
    sp = ip = 1.0
    for k in range(j, n + 1):
        sp *= rs[k]
        ip *= irs[k]
    return (sp - 1) * 100 - (ip - 1) * 100


def run_rules(days, rule, official=None):
    """
    在一只股票的历史日线上回放监管规则。

    days: [{'date', 'r', 'ir', 'resumed'}]，按时间顺序，只含该股实际交易日；
          resumed=True 表示该日是停牌后复牌首日
    official: {date: {'ABN3': {1/-1}, 'SEV10': {...}, ...}}，已同步日期以官方为准
              （official 中出现的日期视为「已同步」，不在其中的日期用算法结果）

    返回 (triggers, state)
      triggers: [{'date', 'type', 'dir', 'value', 'start'}]
      state: {'reset_abn3', 'reset_sev10', 'reset_sev30'} —— 下一交易日窗口最早可用下标
    """
    official = official or {}
    rs = [d['r'] for d in days]
    irs = [d['ir'] for d in days]
    reset = {'ABN3': 0, 'SEV10': 0, 'SEV30': 0}
    triggers = []
    for n, day in enumerate(days):
        if day.get('resumed'):
            reset = {k: max(v, n) for k, v in reset.items()}
        synced = day['date'] in official
        off = official.get(day['date'], {})

        # 3 日异常波动
        hit = None
        for j in range(max(reset['ABN3'], n - 2), n + 1):
            dev = _window_dev(rs, irs, j, n)
            if dev >= rule['abn3'] - EPS or dev <= -rule['abn3'] + EPS:
                if hit is None or abs(dev) > abs(hit[0]):
                    hit = (dev, j)
        dirs = off.get('ABN3', set()) if synced else ({1 if hit[0] > 0 else -1} if hit else set())
        for dr in dirs:
            value = hit[0] if hit else None
            start = days[hit[1]]['date'] if hit else None
            triggers.append({'date': day['date'], 'type': 'ABN3', 'dir': dr, 'value': value, 'start': start})
        if dirs:
            reset['ABN3'] = n + 1

        # 10 日 / 30 日严重异常波动
        fired = []
        for typ, (win, up, down) in SEV_RULES.items():
            hit = None
            for j in range(max(reset[typ], n - win + 1), n + 1):
                dev = _window_dev(rs, irs, j, n)
                if dev >= up - EPS or dev <= down + EPS:
                    if hit is None or abs(dev) > abs(hit[0]):
                        hit = (dev, j)
            dirs = off.get(typ, set()) if synced else ({1 if hit[0] > 0 else -1} if hit else set())
            for dr in dirs:
                triggers.append({'date': day['date'], 'type': typ, 'dir': dr,
                                 'value': hit[0] if hit else None,
                                 'start': days[hit[1]]['date'] if hit else None})
            if dirs:
                fired.append(typ)
        if fired:
            if rule['joint_severe_reset']:
                reset['SEV10'] = reset['SEV30'] = n + 1
            else:
                for typ in fired:
                    reset[typ] = n + 1
    state = {'reset_abn3': reset['ABN3'], 'reset_sev10': reset['SEV10'], 'reset_sev30': reset['SEV30']}
    return triggers, state


def _load_series(session, ts_codes, start_date, end_date):
    """读取日线，返回 ({ts_code: [(date, close, pre_close, pct_chg)]}, {index_code: {date: (close, pre_close)}})"""
    from database import StockDailyData, IndexDailyData
    stocks = {}
    q = session.query(StockDailyData.ts_code, StockDailyData.trade_date, StockDailyData.close,
                      StockDailyData.pre_close, StockDailyData.pct_chg).filter(
        StockDailyData.trade_date >= start_date, StockDailyData.trade_date <= end_date)
    if ts_codes is not None:
        q = q.filter(StockDailyData.ts_code.in_(list(ts_codes)))
    for c, d, close, pre, pct in q.all():
        if close and pre:
            stocks.setdefault(c, []).append((d, float(close), float(pre), pct))
    for v in stocks.values():
        v.sort()
    indices = {}
    for c, d, close, pre in session.query(IndexDailyData.ts_code, IndexDailyData.trade_date,
                                          IndexDailyData.close, IndexDailyData.pre_close).filter(
            IndexDailyData.trade_date >= start_date, IndexDailyData.trade_date <= end_date).all():
        if close and pre:
            indices.setdefault(c, {})[d] = (float(close), float(pre))
    return stocks, indices


def _official_map(session, ts_codes, start_date):
    """{ts_code: {date: {type: {dir}}}}，并把已同步但无事件的日期也放进去（表示「当日无事件」）"""
    q = session.query(RegulatoryEvent).filter(RegulatoryEvent.ann_date >= start_date)
    if ts_codes is not None:
        q = q.filter(RegulatoryEvent.ts_code.in_(list(ts_codes)))
    events = q.all()
    synced = {}
    for ex, d in session.query(RegulatorySyncLog.exchange, RegulatorySyncLog.trade_date).filter(
            RegulatorySyncLog.trade_date >= start_date).all():
        synced.setdefault(ex, set()).add(d)
    out = {}
    for e in events:
        out.setdefault(e.ts_code, {}).setdefault(e.ann_date, {}).setdefault(e.event_type, set()).add(e.direction)
    return out, synced, events


def _build_days(series, idx_series, exchange_dates):
    pos = {d: k for k, d in enumerate(exchange_dates)}
    days = []
    prev = None
    for d, close, pre, _ in series:
        if d not in idx_series or d not in pos:
            continue
        ic, ip = idx_series[d]
        days.append({'date': d, 'r': close / pre, 'ir': ic / ip, 'close': close,
                     'resumed': prev is not None and pos[d] - pos[prev] > 1})
        prev = d
    return days


def build_regulation_context(stocks_meta, lookback=45):
    """
    为榜单股票生成监管上下文，供前端做 T+n 监管模拟。

    stocks_meta: [{'ts_code', 'market', 'name'}]
    返回 {ts_code: context}
    """
    from database import StockDailyData
    session = get_session()
    try:
        exchange_dates = [r[0] for r in session.query(StockDailyData.trade_date).group_by(
            StockDailyData.trade_date).order_by(StockDailyData.trade_date.desc()).limit(lookback).all()]
        exchange_dates.sort()
        if not exchange_dates:
            return {}
        start, end = exchange_dates[0], exchange_dates[-1]
        codes = [s['ts_code'] for s in stocks_meta]
        series, indices = _load_series(session, codes, start, end)
        official, synced, events = _official_map(session, codes, start)
        events_by_code = {}
        for e in events:
            events_by_code.setdefault(e.ts_code, []).append(e)

        result = {}
        for s in stocks_meta:
            code = s['ts_code']
            rule = stock_rule(code, s.get('market'))
            days = _build_days(series.get(code, []), indices.get(rule['index_code'], {}), exchange_dates)
            if not days:
                continue
            ex_synced = synced.get(rule['exchange'], set())
            off = {d: official.get(code, {}).get(d, {}) for d in ex_synced}
            triggers, state = run_rules(days, rule, off)

            # 最近 10 个交易所交易日（含最后一天）内的同向异常波动
            last_pos = len(exchange_dates) - 1
            pos = {d: k for k, d in enumerate(exchange_dates)}
            abn3_recent = [{'date': t['date'], 'dir': t['dir'], 'ago': last_pos - pos[t['date']]}
                           for t in triggers if t['type'] == 'ABN3' and last_pos - pos[t['date']] <= 9]
            severe_recent = [t for t in triggers if t['type'] in ('SEV10', 'SEV30')
                             and last_pos - pos[t['date']] <= 9]
            cnt_up = sum(1 for t in abn3_recent if t['dir'] == 1)
            cnt_down = sum(1 for t in abn3_recent if t['dir'] == -1)

            ev_list = sorted(events_by_code.get(code, []), key=lambda e: e.ann_date, reverse=True)
            severe_official = [e for e in ev_list if e.event_type in SEVERE_TYPES and last_pos - pos.get(e.ann_date, -99) <= 9]

            tail = days[-30:]
            offset = len(days) - len(tail)
            result[code] = {
                'rule': rule,
                'as_of': end,
                # 历史日序列（只保留最后 30 天，足够 30 日窗口），r/ir 为收盘/前收比值
                'history': [{'date': d['date'], 'r': round(d['r'], 6), 'ir': round(d['ir'], 6),
                             'close': d['close']} for d in tail],
                'reset_abn3': max(0, state['reset_abn3'] - offset),
                'reset_sev10': max(0, state['reset_sev10'] - offset),
                'reset_sev30': max(0, state['reset_sev30'] - offset),
                # 最后一个交易日是否已是停牌中（最后交易日 < 全市场最后交易日）
                'suspended_days': last_pos - pos.get(days[-1]['date'], last_pos),
                'abn3_recent': abn3_recent,
                'abn3_count_up': cnt_up,
                'abn3_count_down': cnt_down,
                'severe_recent': [{'date': t['date'], 'type': t['type'], 'dir': t['dir']} for t in severe_recent]
                + [{'date': e.ann_date, 'type': e.event_type, 'dir': e.direction} for e in severe_official
                   if e.event_type == 'SEV_CNT'],
                'events': [{'date': e.ann_date, 'type': e.event_type, 'dir': e.direction, 'value': e.value,
                            'start': e.period_start, 'end': e.period_end, 'reason': e.reason}
                           for e in ev_list[:12]],
            }
        return result
    finally:
        close_session(session)


# ============ 监管对后续涨幅的影响（事件研究） ============

IMPACT_GROUPS = [
    ('ABN3_UP_1', '异常波动(涨)·10日内第1次'),
    ('ABN3_UP_2', '异常波动(涨)·10日内第2次'),
    ('ABN3_UP_3P', '异常波动(涨)·10日内第3次及以上'),
    ('ABN3_UP_LAST', '异常波动(涨)·再同向异动即严重'),
    ('NEAR_ABN3_UP', '对照：3日偏离接近阈值但未触发'),
    ('SEV_UP', '严重异常波动(涨)'),
    ('NEAR_SEV10_UP', '对照：10日偏离 85%~100% 未触发'),
    ('ABN3_DOWN', '异常波动(跌)'),
    ('SEV_DOWN', '严重异常波动(跌)'),
]


def _summ(values):
    if not values:
        return None, None
    v = sorted(values)
    mean = sum(v) / len(v)
    mid = v[len(v) // 2] if len(v) % 2 else (v[len(v) // 2 - 1] + v[len(v) // 2]) / 2
    return round(mean, 2), round(mid, 2)


def compute_regulation_impact():
    """
    用库内全部日线 + 交易所官方事件，统计触发监管后 T+1/T+3/T+5 的表现，
    并与「接近阈值但未触发」的对照组比较。
    """
    from database import StockBasic, StockDailyData
    session = get_session()
    try:
        exchange_dates = sorted(r[0] for r in session.query(StockDailyData.trade_date).distinct().all())
        if len(exchange_dates) < 15:
            return {'groups': [], 'start': None, 'end': None}
        pos = {d: k for k, d in enumerate(exchange_dates)}
        start, end = exchange_dates[0], exchange_dates[-1]
        meta = {b.ts_code: b for b in session.query(StockBasic).all()}
        series, indices = _load_series(session, None, start, end)
        official, synced, _ = _official_map(session, None, start)
        warm = exchange_dates[min(10, len(exchange_dates) - 1)]

        samples = {g: [] for g, _ in IMPACT_GROUPS}
        for code, ser in series.items():
            b = meta.get(code)
            if not b or b.market not in BOARD_RULES or b.market == '北交所':
                continue
            if b.list_date and b.list_date > start:   # 次新股前几日无涨跌幅限制，跳过
                continue
            rule = stock_rule(code, b.market)
            days = _build_days(ser, indices.get(rule['index_code'], {}), exchange_dates)
            if len(days) < 12:
                continue
            ex_synced = synced.get(rule['exchange'], set())
            off = {d: official.get(code, {}).get(d, {}) for d in ex_synced}
            triggers, _ = run_rules(days, rule, off)
            by_date = {}
            for t in triggers:
                by_date.setdefault(t['date'], []).append(t)
            day_idx = {d['date']: k for k, d in enumerate(days)}
            pct = {d: p for d, _, _, p in ser}
            limit = rule['limit']

            def forward(i):
                """从 days[i] 收盘起的后续表现；None 表示样本期内看不到 T+1"""
                p0 = pos[days[i]['date']]
                if p0 + 1 >= len(exchange_dates):
                    return None
                nxt = exchange_dates[p0 + 1]
                if nxt not in day_idx:
                    return {'suspended': True}
                out = {'suspended': False}
                p1 = pct.get(nxt) or 0
                out['r1'] = p1
                out['limit_up'] = p1 >= limit - 0.15
                out['limit_down'] = p1 <= -limit + 0.15
                for k in (3, 5):
                    if p0 + k >= len(exchange_dates):
                        continue
                    prod = 1.0
                    for dd in exchange_dates[p0 + 1:p0 + k + 1]:
                        if dd in day_idx:
                            prod *= days[day_idx[dd]]['r']
                    out[f'r{k}'] = (prod - 1) * 100
                return out

            rs = [d['r'] for d in days]
            irs = [d['ir'] for d in days]
            abn_dates = {1: [], -1: []}
            reset3 = 0
            for i, day in enumerate(days):
                d = day['date']
                if day.get('resumed'):
                    reset3 = i
                todays = by_date.get(d, [])
                abn = [t for t in todays if t['type'] == 'ABN3']
                sev = [t for t in todays if t['type'] in ('SEV10', 'SEV30')] + \
                      [{'dir': dr} for dr in off.get(d, {}).get('SEV_CNT', set())]
                for t in abn:
                    abn_dates[t['dir']].append(d)
                # 只统计交易所事件已同步的交易日，保证监管组与对照组样本期一致
                if d < warm or d not in ex_synced:
                    if abn:
                        reset3 = i + 1
                    continue
                fw = None
                if abn or sev:
                    fw = forward(i)
                for t in abn:
                    if fw is None:
                        break
                    if t['dir'] == -1:
                        samples['ABN3_DOWN'].append(fw)
                        continue
                    cnt = sum(1 for x in abn_dates[1] if pos[d] - pos[x] <= 9)
                    samples['ABN3_UP_1' if cnt == 1 else 'ABN3_UP_2' if cnt == 2 else 'ABN3_UP_3P'].append(fw)
                    if rule['sev_cnt'] and cnt == rule['sev_cnt'] - 1:
                        samples['ABN3_UP_LAST'].append(fw)
                if sev and fw is not None:
                    dirs = {t['dir'] for t in sev}
                    if 1 in dirs:
                        samples['SEV_UP'].append(fw)
                    if -1 in dirs:
                        samples['SEV_DOWN'].append(fw)

                # 对照组：未触发但接近阈值
                if not abn:
                    best = max((_window_dev(rs, irs, j, i) for j in range(max(reset3, i - 2), i + 1)), default=0)
                    if rule['abn3'] - 5 <= best < rule['abn3']:
                        f = forward(i)
                        if f is not None:
                            samples['NEAR_ABN3_UP'].append(f)
                else:
                    reset3 = i + 1
                if not sev:
                    best10 = max((_window_dev(rs, irs, j, i) for j in range(max(0, i - 9), i + 1)), default=0)
                    if 85 <= best10 < 100:
                        f = forward(i)
                        if f is not None:
                            samples['NEAR_SEV10_UP'].append(f)

        groups = []
        for key, label in IMPACT_GROUPS:
            rows = samples[key]
            traded = [r for r in rows if not r['suspended']]
            n = len(rows)
            r1 = [r['r1'] for r in traded]
            r3 = [r['r3'] for r in traded if 'r3' in r]
            r5 = [r['r5'] for r in traded if 'r5' in r]
            m1, md1 = _summ(r1)
            m3, md3 = _summ(r3)
            m5, md5 = _summ(r5)
            groups.append({
                'key': key, 'label': label, 'n': n,
                'suspend_rate': round(100 * (n - len(traded)) / n, 1) if n else None,
                't1_mean': m1, 't1_median': md1,
                't1_up_rate': round(100 * sum(1 for x in r1 if x > 0) / len(r1), 1) if r1 else None,
                't1_limit_up_rate': round(100 * sum(1 for r in traded if r['limit_up']) / len(traded), 1) if traded else None,
                't1_limit_down_rate': round(100 * sum(1 for r in traded if r['limit_down']) / len(traded), 1) if traded else None,
                't3_mean': m3, 't3_median': md3, 'n3': len(r3),
                't5_mean': m5, 't5_median': md5, 'n5': len(r5),
            })
        synced_all = sorted(set().union(*synced.values())) if synced else []
        return {'groups': groups,
                'start': synced_all[0] if synced_all else start,
                'end': min(end, synced_all[-1]) if synced_all else end}
    finally:
        close_session(session)


# ============ 已监管股票列表 ============

def list_regulated_stocks(days=10):
    """
    最近 days 个交易日内被交易所公布异常波动 / 严重异常波动的股票（按股票聚合）。
    每只股票附带：10 日内同向异常波动次数、距严重异常波动还差几次、公告后至今涨跌幅、监管上下文。
    """
    from database import StockBasic, StockDailyData
    session = get_session()
    try:
        exchange_dates = sorted(r[0] for r in session.query(StockDailyData.trade_date).group_by(
            StockDailyData.trade_date).order_by(StockDailyData.trade_date.desc()).limit(days).all())
        if not exchange_dates:
            return {'as_of': None, 'stocks': []}
        cutoff, end = exchange_dates[0], exchange_dates[-1]
        events = session.query(RegulatoryEvent).filter(
            RegulatoryEvent.ann_date >= cutoff, RegulatoryEvent.ann_date <= end).all()
        codes = sorted({e.ts_code for e in events})
        basics = {b.ts_code: b for b in session.query(StockBasic).filter(StockBasic.ts_code.in_(codes)).all()}
        closes = {}
        for c, d, close in session.query(StockDailyData.ts_code, StockDailyData.trade_date, StockDailyData.close).filter(
                StockDailyData.ts_code.in_(codes), StockDailyData.trade_date >= cutoff).all():
            closes.setdefault(c, {})[d] = close
    finally:
        close_session(session)

    meta = [{'ts_code': c, 'market': basics[c].market if c in basics else '主板'} for c in codes]
    contexts = build_regulation_context(meta)

    by_code = {}
    for e in events:
        by_code.setdefault(e.ts_code, []).append(e)

    stocks = []
    for code, evs in by_code.items():
        evs.sort(key=lambda e: (e.ann_date, e.event_type), reverse=True)
        b = basics.get(code)
        ctx = contexts.get(code, {})
        rule = ctx.get('rule') or stock_rule(code, b.market if b else '主板')
        latest = evs[0]
        series = closes.get(code, {})
        last_date = max(series) if series else None
        ann_close = series.get(latest.ann_date)
        since = round((series[last_date] / ann_close - 1) * 100, 2) if (ann_close and last_date) else None
        severe = [e for e in evs if e.event_type in SEVERE_TYPES]
        up = ctx.get('abn3_count_up', 0)
        down = ctx.get('abn3_count_down', 0)
        need = rule.get('sev_cnt')
        if severe:
            status = 'severe'
        elif need and max(up, down) >= need - 1:
            status = 'next_severe'
        else:
            status = 'abnormal'
        stocks.append({
            'ts_code': code,
            'name': (b.name if b else latest.name),
            'market': b.market if b else None,
            'exchange': latest.exchange,
            'status': status,
            'latest_event': {'date': latest.ann_date, 'type': latest.event_type, 'dir': latest.direction,
                             'value': latest.value, 'reason': latest.reason},
            'events': [{'date': e.ann_date, 'type': e.event_type, 'dir': e.direction, 'value': e.value,
                        'start': e.period_start, 'end': e.period_end, 'reason': e.reason} for e in evs],
            'abn3_count_up': up,
            'abn3_count_down': down,
            'sev_cnt_required': need,
            'remaining_to_severe': (need - up) if need else None,
            'last_close': series.get(last_date) if last_date else None,
            'last_date': last_date,
            'change_since_event': since,
            'regulation': ctx or None,
        })
    order = {'severe': 0, 'next_severe': 1, 'abnormal': 2}
    stocks.sort(key=lambda s: (order[s['status']], -int(s['latest_event']['date']), -(s['abn3_count_up'])))
    return {'as_of': end, 'days': days, 'stocks': stocks}

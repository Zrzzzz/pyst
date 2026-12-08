"""
Flask 应用主程序
提供 API 接口和静态网页
使用 Jinja2 模板渲染静态网页
"""
import os
from datetime import datetime
from dotenv import load_dotenv

# 必须在导入其他模块之前加载环境变量
load_dotenv()

from flask import Flask, jsonify, render_template, request
from flask_cors import CORS
import logger_config  # 必须在导入 logger 之前
from loguru import logger
from database import init_db
from data_manager import DataManager
from trade_calendar import TradeCalendarManager
from monitor import INDEX_CODES
from cache_manager import CacheManager
from apscheduler.schedulers.background import BackgroundScheduler
from config import CHANGELOG, COPYRIGHT, WATERMARK
from regulation import (sync_regulatory_events, build_regulation_context,
                        list_regulated_stocks, compute_regulation_impact)

# 每次刷新拉取的交易日数量
REFRESH_DAYS = 60

# 初始化 Flask 应用
# 配置静态文件和模板目录
app = Flask(__name__,
            static_folder='templates/assets',
            static_url_path='/assets',
            template_folder='templates')
app.config['JSON_AS_ASCII'] = False

# 启用 CORS
CORS(app)

# 初始化数据库
try:
    init_db()
    logger.info("数据库初始化成功")
except Exception as e:
    logger.error(f"数据库初始化失败: {e}")

# 初始化定时任务
scheduler = BackgroundScheduler()


def refresh_data():
    """定期刷新数据的任务"""
    try:
        logger.info("开始刷新股票和指数数据...")
        dm = DataManager()
        tcm = TradeCalendarManager()
        cache_mgr = CacheManager()

        # 更新交易日历
        logger.info("更新交易日历...")
        dm.update_trade_cal_if_needed('SSE', days_threshold=180)
        dm.update_trade_cal_if_needed('SZSE', days_threshold=180)

        # 更新股票基本信息
        logger.info("更新股票基本信息...")
        dm.fetch_stock_basic()

        # 获取过去 REFRESH_DAYS 个交易日的数据（30 日严重异常波动窗口 + 监管影响统计需要更长历史）
        logger.info(f"获取过去{REFRESH_DAYS}个交易日的股票数据...")
        try:
            # 判断今天是否为交易日且在17:00之后
            today = datetime.now().strftime('%Y%m%d')
            current_hour = datetime.now().hour

            # 如果今天是交易日且在17:00之后，则包括今天；否则从上一个交易日开始
            if tcm.is_trading_day(today, 'SSE') and current_hour >= 17:
                end_date = today
                logger.info(f"今天 {today} 是交易日且已过17:00，包括今天")
            else:
                end_date = tcm.get_prev_trading_day(today, 'SSE')
                logger.info(f"使用上一个交易日 {end_date} 作为结束日期")

            # 获取最后 REFRESH_DAYS 个交易日
            trading_days = tcm.get_last_n_trading_days(REFRESH_DAYS, end_date, 'SSE')

            if trading_days:
                start_date = trading_days[0]
                end_date = trading_days[-1]
                logger.info(f"获取 {start_date} 到 {end_date} 的股票数据")

                # 获取所有上市股票列表
                stocks = dm.get_stock_list()
                if stocks:
                    ts_codes = [stock.ts_code for stock in stocks]
                    logger.info(f"准备获取 {len(ts_codes)} 只股票的数据")

                    # 批量获取日线数据
                    dm.fetch_stock_daily_batch(
                        ts_codes,
                        start_date=start_date,
                        end_date=end_date,
                        exchange='SSE'
                    )
                    logger.info("股票日线数据获取完成")
                else:
                    logger.warning("未找到任何股票")
            else:
                logger.warning("未获取到交易日数据")
        except Exception as e:
            logger.error(f"获取股票日线数据失败: {e}")

        # 刷新指数日线数据（与股票相同区间）
        logger.info("刷新指数日线数据...")
        try:
            logger.info(f"准备刷新 {len(INDEX_CODES)} 个指数的数据")

            # 使用与股票相同的日期范围
            if trading_days:
                start_date = trading_days[0]
                end_date = trading_days[-1]
                logger.info(f"获取 {start_date} 到 {end_date} 的指数数据")

                dm.fetch_index_daily_batch(
                    INDEX_CODES,
                    start_date=start_date,
                    end_date=end_date,
                    exchange='SSE'
                )
                logger.info("指数日线数据刷新完成")
            else:
                logger.warning("未获取到交易日数据，跳过指数数据刷新")
        except Exception as e:
            logger.error(f"刷新指数日线数据失败: {e}")

        # 同步交易所监管事件（异常波动 / 严重异常波动）
        logger.info("同步交易所监管事件...")
        try:
            sync_regulatory_events(lookback_days=REFRESH_DAYS)
        except Exception as e:
            logger.error(f"同步交易所监管事件失败: {e}")

        # 数据刷新完成后，填充缓存
        logger.info("填充双榜缓存...")
        try:
            from monitor import StockMonitor
            monitor = StockMonitor()

            # 获取10日数据
            logger.info("获取10日榜数据...")
            results_10 = monitor.query_stocks(n=10, threshold=100)
            results_10.sort(key=lambda x: x['deviation'], reverse=True)
            results_10 = results_10[:50]

            # 获取30日数据
            logger.info("获取30日榜数据...")
            results_30 = monitor.query_stocks(n=30, threshold=200)
            results_30.sort(key=lambda x: x['deviation'], reverse=True)
            results_30 = results_30[:50]

            # 附加监管上下文（前端据此模拟 T+n 是否触发异常波动 / 严重异常波动）
            try:
                meta = {s['ts_code']: {'ts_code': s['ts_code'], 'market': s['market']}
                        for s in results_10 + results_30}
                contexts = build_regulation_context(list(meta.values()))
                for s in results_10 + results_30:
                    s['regulation'] = contexts.get(s['ts_code'])
            except Exception as e:
                logger.error(f"生成监管上下文失败: {e}")

            # 缓存数据
            cache_data = {
                'stocks_10': results_10,
                'stocks_30': results_30
            }

            # 同时填充当天缓存和上一天缓存
            cache_mgr.set('stocks_both', cache_data, ttl_hours=24)
            cache_mgr.set('stocks_both_prev', cache_data, ttl_hours=24)

            logger.info(f"双榜缓存填充完成，10日榜 {len(results_10)} 只，30日榜 {len(results_30)} 只")
        except Exception as e:
            logger.error(f"填充双榜缓存失败: {e}")

        # 监管列表 / 监管影响统计缓存
        try:
            for days in (5, 10, 20):
                cache_mgr.set(f'regulated_{days}', list_regulated_stocks(days), ttl_hours=24)
            cache_mgr.set('regulation_impact', compute_regulation_impact(), ttl_hours=24)
            logger.info("监管列表与影响统计缓存完成")
        except Exception as e:
            logger.error(f"监管缓存失败: {e}")

        logger.info("股票和指数数据刷新完成")
    except Exception as e:
        logger.error(f"数据刷新失败: {e}")


# ============ 配置数据 ============
# 页面配置
PAGE_CONFIG = {
    'copyright': COPYRIGHT,
    'watermark': WATERMARK,
    'changelog': CHANGELOG
}

# ============ 页面路由 ============

@app.route('/')
def index():
    """主页 - 显示10日和30日偏离值榜"""
    return render_template('index.html', **PAGE_CONFIG)

# ============ API 路由 ============

@app.route('/api/stocks/both')
def api_stocks_both():
    """API: 同时获取10日和30日偏离值榜数据（智能缓存策略）"""
    try:
        cache_mgr = CacheManager()
        current_hour = datetime.now().hour

        # 确定要查询的缓存 key
        # 如果在 17 点之前，查询上一天的数据；否则查询当天的数据
        if current_hour < 17:
            cache_key = 'stocks_both_prev'
            logger.info(f"当前时间 {current_hour}:00，查询上一天的缓存数据")
        else:
            cache_key = 'stocks_both'
            logger.info(f"当前时间 {current_hour}:00，查询当天的缓存数据")

        # 尝试从缓存获取数据
        cached_data = cache_mgr.get(cache_key)

        if cached_data:
            logger.info(f"API 从缓存获取双榜数据 (key: {cache_key})")
            return jsonify({
                'code': 0,
                'message': 'success',
                'data': cached_data,
                'count': {
                    '10': len(cached_data.get('stocks_10', [])),
                    '30': len(cached_data.get('stocks_30', []))
                },
                'from_cache': True
            })

        # 缓存未命中，执行 refresh_data 填充缓存
        logger.warning(f"API 缓存未命中 (key: {cache_key})，执行 refresh_data 填充缓存")
        refresh_data()

        # 再次尝试从缓存获取数据
        cached_data = cache_mgr.get(cache_key)
        if cached_data:
            logger.info(f"API 从新填充的缓存获取双榜数据 (key: {cache_key})")
            return jsonify({
                'code': 0,
                'message': 'success',
                'data': cached_data,
                'count': {
                    '10': len(cached_data.get('stocks_10', [])),
                    '30': len(cached_data.get('stocks_30', []))
                },
                'from_cache': True
            })

        # 缓存仍未命中，返回空数据
        logger.warning("API 缓存仍未命中，返回空数据")
        return jsonify({
            'code': 0,
            'message': 'no cache',
            'data': {'stocks_10': [], 'stocks_30': []},
            'count': {
                '10': 0,
                '30': 0
            },
            'from_cache': False
        })
    except Exception as e:
        logger.error(f"API 获取双榜数据失败: {e}")
        return jsonify({
            'code': 500,
            'message': str(e),
            'data': {'stocks_10': [], 'stocks_30': []}
        }), 500


@app.route('/api/regulation/stocks')
def api_regulated_stocks():
    """API: 最近 N 个交易日被交易所公布异常波动 / 严重异常波动的股票"""
    try:
        days = request.args.get('days', 10, type=int)
        days = days if days in (5, 10, 20) else 10
        cache_mgr = CacheManager()
        data = cache_mgr.get(f'regulated_{days}')
        if not data:
            data = list_regulated_stocks(days)
            cache_mgr.set(f'regulated_{days}', data, ttl_hours=24)
        return jsonify({'code': 0, 'message': 'success', 'data': data})
    except Exception as e:
        logger.error(f"API 获取监管股票失败: {e}")
        return jsonify({'code': 500, 'message': str(e), 'data': {'stocks': []}}), 500


@app.route('/api/regulation/impact')
def api_regulation_impact():
    """API: 监管（异常波动 / 严重异常波动）对后续涨幅的影响统计"""
    try:
        cache_mgr = CacheManager()
        data = cache_mgr.get('regulation_impact')
        if not data:
            data = compute_regulation_impact()
            cache_mgr.set('regulation_impact', data, ttl_hours=24)
        return jsonify({'code': 0, 'message': 'success', 'data': data})
    except Exception as e:
        logger.error(f"API 获取监管影响统计失败: {e}")
        return jsonify({'code': 500, 'message': str(e), 'data': {'groups': []}}), 500


@app.route('/api/changelog')
def api_changelog():
    """API: 获取更新日志"""
    try:
        return jsonify({
            'code': 0,
            'message': 'success',
            'data': CHANGELOG
        })
    except Exception as e:
        logger.error(f"API 获取更新日志失败: {e}")
        return jsonify({
            'code': 500,
            'message': str(e),
            'data': []
        }), 500


def get_changelog():
    """获取更新日志 - 从 config.py 读取"""
    return CHANGELOG


# 启动定时任务（无论用什么方式启动都会执行）
scheduler.add_job(refresh_data, 'cron', hour=17, minute=0)
scheduler.start()

# 应用启动时立即刷新一次数据
refresh_data()
logger.info("定时任务已启动，每天 17:00 自动刷新数据")


# ============ SPA 路由处理 ============
# 所有非 API 请求都返回 index.html，由前端路由处理
@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve_spa(path):
    """SPA 路由处理 - 返回 index.html"""
    # 如果请求的是 API 路由，不处理（由上面的 @app.route 处理）
    if path.startswith('api/'):
        return jsonify({'code': 404, 'message': 'Not Found'}), 404

    # 如果请求的是静态资源，由 Flask 自动处理
    if path and os.path.exists(os.path.join(app.template_folder, path)):
        return app.send_static_file(path)

    # 其他所有请求返回 index.html，由前端路由处理
    return render_template('index.html', **PAGE_CONFIG)


if __name__ == '__main__':
    logger.info("Flask 应用启动 - 使用前后端一体化模式")
    logger.info("访问地址: http://127.0.0.1:5000")
    app.run(debug=True, host='127.0.0.1', port=5000)


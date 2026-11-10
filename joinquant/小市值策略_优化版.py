# 小市值轮动策略 · 优化版（聚宽 Python3）
# 在原始需求（20-30 亿取最小三只、开盘买、持 5 日调仓）基础上做三项改动：
# 1) 持有期 5 -> 10 个交易日，降低换手
# 2) 持股 3 -> 5 只，分散单票风险
# 3) 中证1000 收盘在 MA20 下方时空仓，规避系统性下跌
# 另加：ST/停牌/次新/涨停买不进 的过滤

import datetime


def initialize(context):
    set_benchmark('000300.XSHG')
    set_option('use_real_price', True)
    set_option('order_volume_ratio', 1)
    set_order_cost(OrderCost(open_tax=0, close_tax=0.001,
                             open_commission=0.0003,
                             close_commission=0.0003,
                             close_today_commission=0, min_commission=5),
                   type='stock')
    g.stocknum = 5
    g.days = 0
    g.refresh_rate = 10
    g.index = '000852.XSHG'
    g.ma_window = 20
    g.all_stocks = get_all_securities(['stock'])
    run_daily(trade, 'every_bar')


def index_uptrend(context):
    closes = attribute_history(g.index, g.ma_window, '1d', 'close', df=False)['close']
    if len(closes) < g.ma_window:
        return True
    return closes[-1] > closes.mean()


def check_stocks(context, n):
    q = query(
        valuation.code,
        valuation.market_cap
    ).filter(
        valuation.market_cap.between(20, 30)
    ).order_by(
        valuation.market_cap.asc()
    ).limit(80)
    df = get_fundamentals(q)
    buylist = list(df['code'])
    buylist = filter_paused_stock(buylist)
    buylist = filter_st_stock(buylist)
    buylist = filter_new_stock(context, buylist)
    buylist = filter_limit_up(buylist)
    return buylist[:n]


def trade(context):
    if g.days % g.refresh_rate == 0:
        target = check_stocks(context, g.stocknum) if index_uptrend(context) else []

        for stock in list(context.portfolio.positions.keys()):
            if stock not in target:
                order_target_value(stock, 0)

        cash_per_stock = context.portfolio.total_value / g.stocknum
        for stock in target:
            if stock not in context.portfolio.positions and \
                    len(context.portfolio.positions) < g.stocknum:
                order_target_value(stock, cash_per_stock)

        g.days = 1
    else:
        g.days += 1


def filter_paused_stock(stock_list):
    current_data = get_current_data()
    return [stock for stock in stock_list if not current_data[stock].paused]


def filter_st_stock(stock_list):
    current_data = get_current_data()
    return [stock for stock in stock_list if not current_data[stock].is_st]


def filter_new_stock(context, stock_list):
    cutoff = context.previous_date - datetime.timedelta(days=60)
    result = []
    for stock in stock_list:
        if stock in g.all_stocks.index and g.all_stocks.loc[stock, 'start_date'] <= cutoff:
            result.append(stock)
    return result


def filter_limit_up(stock_list):
    current_data = get_current_data()
    return [stock for stock in stock_list if current_data[stock].last_price < current_data[stock].high_limit]

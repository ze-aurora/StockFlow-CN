# 小市值轮动策略（聚宽 JoinQuant · Python3）
#
# 需求（客户备注原文）：
#   筛选市值介于 20-30 亿的股票，取其中市值最小的三只，
#   每天开盘买入，持有五个交易日，然后调仓。
#
# 实现要点：
#   1. 每个交易日开盘（09:30）执行一次 trade；
#   2. 每满 5 个交易日调一次仓：先清仓，再买入当期市值最小的三只；
#   3. 选股时剔除停牌股和 ST 股；
#   4. 资金按持仓只数等分，委托数量由聚宽自动取整到 100 股。


def initialize(context):
    """初始化：回测开始时只执行一次，用来设基准、费率、参数。"""
    # 业绩基准：沪深300
    set_benchmark('000300.XSHG')
    # 使用真实价格（动态复权）成交，避免用复权价交易导致收益虚高
    set_option('use_real_price', True)
    # 成交量比例上限：1 表示最多吃掉当根 K 线 100% 的成交量
    set_option('order_volume_ratio', 1)
    # 交易成本：买入佣金万三；卖出佣金万三 + 印花税千一；单笔最低 5 元
    set_order_cost(OrderCost(open_tax=0, close_tax=0.001,
                             open_commission=0.0003,
                             close_commission=0.0003,
                             close_today_commission=0, min_commission=5),
                   type='stock')
    # 持仓只数：3 只
    g.stocknum = 3
    # 交易日计数器：调仓后重置为 1，用于判断是否满 5 个交易日
    g.days = 0
    # 调仓频率：每 5 个交易日换一次股
    g.refresh_rate = 5
    # 注册每日任务：每个交易日开盘时执行 trade
    run_daily(trade, 'every_bar')


def check_stocks(context):
    """选股：20-30 亿市值里最小的三只，剔除停牌和 ST。"""
    # 聚宽估值查询：取股票代码和总市值（单位：亿元）
    q = query(
        valuation.code,
        valuation.market_cap
    ).filter(
        valuation.market_cap.between(20, 30)   # 市值区间 20-30 亿
    ).order_by(
        valuation.market_cap.asc()             # 按市值从小到大排
    )
    df = get_fundamentals(q)
    buylist = list(df['code'])
    # 剔除当天停牌的股票（无法交易）
    buylist = filter_paused_stock(buylist)
    # 剔除 ST / *ST 股票（退市风险高）
    buylist = filter_st_stock(buylist)
    # 市值升序后取前 3 只
    return buylist[:g.stocknum]


def trade(context):
    """每日开盘执行；只有满 5 个交易日才真正调仓。"""
    if g.days % g.refresh_rate == 0:
        # ===== 调仓日 =====
        # 1) 卖出全部现有持仓
        for stock in list(context.portfolio.positions.keys()):
            order_target_value(stock, 0)

        # 2) 剩余资金按剩余仓位数等分
        position_count = len(context.portfolio.positions)
        if position_count < g.stocknum:
            cash_per_stock = context.portfolio.cash / (g.stocknum - position_count)
        else:
            cash_per_stock = 0

        # 3) 按名单买入，数量由聚宽自动取整到 100 股
        for stock in check_stocks(context):
            if len(context.portfolio.positions.keys()) < g.stocknum:
                order_value(stock, cash_per_stock)

        # 调仓完成，计数器从 1 重新开始
        g.days = 1
    else:
        # 非调仓日：只累加交易日计数
        g.days += 1


def filter_paused_stock(stock_list):
    """剔除当天停牌的股票。"""
    current_data = get_current_data()
    return [stock for stock in stock_list if not current_data[stock].paused]


def filter_st_stock(stock_list):
    """剔除 ST / *ST 股票。"""
    current_data = get_current_data()
    return [stock for stock in stock_list if not current_data[stock].is_st]

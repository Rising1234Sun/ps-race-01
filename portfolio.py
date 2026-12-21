import math
import statistics

from quotes import TRACK


BETA = dict(SPY=1, QQQ=1.15, DIA=.87, IWM=1.12, TLT=-.15, GLD=.08, SLV=.3,
            XLE=.75, XLP=.5, XLU=.45, XLV=.6, XLY=1.15, AAPL=1.1, MSFT=1.1,
            AMZN=1.25, NVDA=1.65, AVGO=1.55, TSLA=1.8, PLTR=1.8,
            META=1.25, AMD=1.75, GOOGL=1.12)
COMPANIES = set("AAPL MSFT NVDA AMZN TSLA AVGO PLTR META AMD GOOGL".split())


def signal(symbol, series):
    prior, opening, *path = series
    if symbol not in BETA or len(path) < 6 or not all(math.isfinite(p) and p > 0 for p in series):
        return None
    gap = opening / prior - 1
    move = path[-1] / opening - 1
    if abs(gap) > .075 or abs(move) > .08:
        return None
    steps = [b / a - 1 for a, b in zip([opening] + path, path)]
    if max(map(abs, steps)) > .035:
        return None
    scale = max(.003, statistics.median(map(abs, steps)) * 5)
    return move + .65 * gap, scale


def basket(history, tradable, borrow):
    table = {}
    for s in TRACK:
        if s in history and s in tradable:
            value = signal(s, history[s])
            if value is not None:
                table[s] = value
    if len(table) < 8:
        return {}
    center = statistics.median(v[0] for v in table.values())
    residual = {s: (v - center) / scale for s, (v, scale) in table.items()}
    ranked = sorted(table, key=lambda s: (residual[s], s))
    def choose(order, sign):
        group = []
        for s in order:
            if sign * residual[s] <= 0 or (sign < 0 and s not in borrow):
                continue
            if s in COMPANIES and len(COMPANIES.intersection(group)) >= 2:
                continue
            opening = history[s][1:8]
            last = history[s][-1]
            if sign > 0 and last < min(opening) * .997:
                continue
            if sign < 0 and last > max(opening) * 1.003:
                continue
            group.append(s)
            if len(group) == 4:
                break
        return group

    longs = choose(reversed(ranked), 1)
    shorts = choose(ranked, -1)
    n = min(len(longs), len(shorts))
    if n < 3:
        return {}
    signs = {s: side for side, group in ((1, longs), (-1, shorts)) for s in group[:n]}
    beta = abs(sum(sign * BETA[s] for s, sign in signs.items()))
    size = min(.115, .20 / max(.01, beta))
    return {s: size * sign for s, sign in signs.items()}


def quantities(weights, prices, equity):
    cash = min(100000., equity)
    return {s: math.trunc(cash * w / prices[s]) for s, w in weights.items()
            if abs(cash * w) >= prices[s]}


def exposure(target, prices):
    signed = [q * prices[s] for s, q in target.items()]
    return (sum(map(abs, signed)), sum(signed),
            sum(q * prices[s] * BETA[s] for s, q in target.items()))


def stop_reason(equity, peak, count, minute):
    if minute >= 365:
        return "收盘"
    if equity <= 99550 or peak - equity >= 550:
        return "亏损限额"
    if equity >= 100820:
        return "止盈"
    if peak >= 100280 and equity <= max(100060, peak - 200):
        return "保护收益"
    return ""

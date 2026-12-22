import math
import statistics

from quotes import TRACK


BETA = dict(SPY=1, QQQ=1.15, DIA=.87, IWM=1.12, TLT=-.15, GLD=.08, SLV=.3,
            XLE=.75, XLP=.5, XLU=.45, XLV=.6, XLY=1.15, AAPL=1.1, MSFT=1.1,
            AMZN=1.25, NVDA=1.65, AVGO=1.55, TSLA=1.8, PLTR=1.8,
            META=1.25, AMD=1.75, GOOGL=1.12)
CHIPS = set("NVDA AMD AVGO SMH SOXX MU MRVL ARM TSM INTC ASML QCOM AMAT LRCX KLAC TXN SNDK".split())
BETA.update({s: 1.55 for s in CHIPS if s not in BETA})
BETA.update(ORCL=1.2, NFLX=1.2, ADBE=1.2, CRM=1.2, JPM=.95, COST=.75, WMT=.6,
            LLY=.65, XOM=.85, UNH=.7, CAT=1.15)
FIRST_GRID = 2
NOTIONAL = .16
FRACTION = .65
TRIGGER = 45


def dislocation(history):
    broad = [path[1]/path[0]-1 for s,path in history.items() if s in ("QQQ", "SPY", "DIA")]
    group = [path[1]/path[0]-1 for s,path in history.items() if s in CHIPS]
    if not broad or len(group) < 2:
        return False
    shift = statistics.median(group)
    extra = shift - statistics.median(broad)
    return abs(shift) > .015 and abs(extra) > .012 and sum(
        x * shift > 0 for x in group) >= .67 * len(group)


def signal(symbol, series):
    prior, opening, *path = series
    if symbol not in BETA or len(path) < FIRST_GRID or not all(math.isfinite(p) and p > 0 for p in series):
        return None
    gap = opening / prior - 1
    move = path[-1] / opening - 1
    if abs(gap) > .125 or abs(move) > .09:
        return None
    steps = [b / a - 1 for a, b in zip([opening] + path, path)]
    scale = max(.003, math.sqrt(statistics.mean(x*x for x in steps)))
    if scale > .022:
        return None
    return gap, move, scale


def basket(history, tradable, borrow):
    table = {}
    for s in TRACK:
        if s in history and s in tradable:
            value = signal(s, history[s])
            if value is not None:
                table[s] = value
    if len(table) < 8:
        return {}
    gap = statistics.median(v[0] for v in table.values())
    center = statistics.median(v[1] for v in table.values())
    alpha = .65 if dislocation(history) else 1.
    residual = {s: (m - center + alpha * (g - gap)) * math.sqrt(.003 / vol)
                for s, (g, m, vol) in table.items()}
    sector = [g-gap for s, (g, _, _) in table.items() if s in CHIPS]
    broad = statistics.median(abs(v[1] - center) for v in table.values())
    overnight = statistics.median(abs(v[0]) for v in table.values())
    max_group = 2
    if len(sector) >= 3:
        drift = statistics.median(sector)
        if abs(drift) > .012 and sum(v * drift > 0 for v in sector) >= .67 * len(sector):
            max_group = 3
    ranked = sorted(table, key=lambda s: (residual[s], s))
    def choose(order, sign):
        group = []
        for s in order:
            if sign * residual[s] <= 0 or (sign < 0 and s not in borrow):
                continue
            if s in CHIPS and len(CHIPS.intersection(group)) >= max_group:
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
    size = min(NOTIONAL, .32 / max(.01, beta))
    size *= min(1., .022 / max(.0001, overnight), .012 / max(.0001, broad))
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
    if peak >= 100300 and equity <= max(100070, peak - 320):
        return "保护收益"
    return ""


def backdrop(st, minute):
    race = st.get("race") or {}
    if not race.get("ready"):
        return "等待参考", 0.
    gap = race["aim"] - (st["equity"] - 100000)
    if gap <= 0:
        return "守位", gap
    if minute >= 280 or gap >= 400:
        return "追赶", gap
    return "接近", gap


def decision(st, minute, count):
    base = stop_reason(st["equity"], st["peak"], st["fills"], minute)
    if base in ("收盘", "亏损限额") or st["fills"] + count < 10:
        return base
    race = st.get("race") or {}
    if not race.get("ready"):
        return base
    profit = st["equity"] - 100000
    peak = st["peak"] - 100000
    projected = race["line"] * math.sqrt(365 / max(30, minute))
    acceleration = race.get("speed", 0.) * min(110., 365-minute)
    target = max(race["aim"] + acceleration, projected + 50)
    cushion = max(45, (365-minute)*.55)
    if minute >= 100 and profit > target + cushion and (minute >= 270 or peak-profit >= 70):
        return "提前锁定"
    if (minute >= 200 and peak >= target+60 and profit < max(target, peak-160)
            and profit > max(race["line"]+25, projected+15)):
        return "守位保护"
    if minute >= 315 and profit > race["aim"] + acceleration:
        return "尾盘保护"
    if (base and minute < 300 and profit < target and peak < target
            and profit > max(110, peak-375)):
        return ""
    return base

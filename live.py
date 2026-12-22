import fcntl
import json
import math
import os
import re
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import portfolio
import field
from portfolio import BETA, basket, exposure, quantities, stop_reason
from quotes import Feeds, TRACK
from venue import (START, CLOSE, END, WINDOW, Halt, Ledger, Refused, Transient,
                   Venue, commit_state, context, need, read_state, stamp)


ROOT = Path(__file__).resolve().parent
LOCAL = ROOT / ".local"
SLUG = "predicted-stocks-race-01"


def record(event, **values):
    print(json.dumps(dict(time=int(time.time()), event=event, **values),
                     ensure_ascii=False, allow_nan=False), flush=True)


def authorize(binding, receipt):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True,
                                       env={"PATH": os.environ["PATH"]}).strip()
    sha = git("rev-parse", "HEAD")
    need(re.fullmatch("[a-f0-9]{40}", sha) and receipt["commit"] == sha, "提交版本未锁定")
    need(receipt["competition"] == SLUG and receipt["accepted"] is True and
         receipt["title"] == "Entry" and receipt["submission_id"] and
         receipt["agent"] == binding["receipt"]["agent_id"] and
         receipt["handle"] == binding["handle"], "未找到匹配的参赛回执")
    need(not git("status", "--porcelain"), "工作树有改动")
    return sha


def capture(state, ticks, now):
    age = now - START
    grid = int(age // 300)
    if not 1 <= grid <= 24 or age - grid * 300 > 75:
        return
    row = state["bars"].setdefault(str(grid), {})
    for s, q in ticks.items():
        if s not in row and q.stamp >= START + grid * 300 - 25:
            row[s] = [q.previous, q.opening, q.price]


def histories(state, grid, start=1):
    data = {}
    bars = state["bars"]
    for sym in TRACK:
        if sym not in bars.get(str(grid), {}):
            continue
        path, missing = [], 0
        for k in range(start, grid + 1):
            item = bars.get(str(k), {}).get(sym)
            if not item:
                if not path or missing >= 1 or k in (6, grid):
                    break
                missing += 1
                path.append(path[-1])
            else:
                if not path:
                    path = item[:2]
                if abs(item[1] / path[1] - 1) > .003 or abs(item[0] / path[0] - 1) > .006:
                    break
                path.append(item[2])
        if len(path) == grid - start + 3:
            data[sym] = path
    return data


def prepare(state, ticks, now, equity):
    grid = int((now - START) // 300)
    if not portfolio.FIRST_GRID <= grid <= 24 or (now - START) % 300 < 45:
        return
    data = histories(state, grid)
    if len(data) < 8 and grid > portfolio.FIRST_GRID:
        data = histories(state, grid, grid - portfolio.FIRST_GRID + 1)
        state["shock"] = True
    if grid < 4 and portfolio.dislocation(data):
        return
    tradable = set(state["tradable"]).intersection(ticks)
    weights = basket(data, tradable, set(state["borrow"]))
    if state.get("shock"):
        weights = {s: .45 * w for s, w in weights.items()}
    prices = {s: x[-1] for s, x in data.items()}
    full = quantities(weights, prices, equity)
    targets = quantities({s: w*portfolio.FRACTION for s,w in weights.items()}, prices, equity)
    gross, net, beta = exposure(targets, prices)
    if len(targets) < 6 or targets.keys() != full.keys() or gross > 97000 or abs(net) > 3500 or abs(beta) > 26000:
        return
    start = START + (grid + 1) * 300
    state["plan"] = dict(targets=targets, full=full, ref={s: prices[s] for s in targets},
                         start=start, finish=start + 420)
    record("组合已锁定", size=len(targets), gross=round(gross), net=round(net), beta=round(beta))


def scale_in(st, held, marks, now):
    plan = st["plan"]
    if not plan or st["exit"] or plan.get("added") or st.get("blind") or st.get("shock"):
        return
    minute = (now - START) / 60
    mode, gap = portfolio.backdrop(st, minute)
    limit, trigger = 3000, portfolio.TRIGGER
    if minute > 65 and mode != "等待参考":
        if gap < 120 or minute >= 160 or st["equity"] <= 100050:
            return
        if mode == "追赶":
            limit = 6300
        else:
            trigger = 65
    if not 600 <= now - plan["start"] <= limit or st["equity"] < 100000 + trigger:
        return
    if st["peak"] - st["equity"] > 100 or len(held) < 6 or set(held) != set(marks):
        return
    if set(held) != set(plan["targets"]) or any(held[s] != q for s, q in plan["targets"].items()):
        return
    targets = plan["full"]
    gross, net, beta = exposure(targets, marks)
    if (gross > 138000 or abs(net) > 4000 or abs(beta) > 34000 or
            any(abs(q * marks[s]) > 17500 for s,q in targets.items())):
        return
    plan.update(added=True, ref=marks.copy(), targets=targets, finish=now+240)
    st["tries"] = {}
    record("分段调整", equity=st["equity"], gross=round(gross))


def ready(state, ticks, now):
    plan = state["plan"]
    if not plan or now < plan["start"] or state["fills"]:
        return True
    available = {-1: 0, 1: 0}
    jumps = 0
    for s, target in plan["targets"].items():
        if s not in ticks or not -2 <= now - ticks[s].stamp <= 30:
            continue
        change = ticks[s].price / plan["ref"][s] - 1
        sign = 1 if target > 0 else -1
        if abs(change) > .018:
            jumps += 1
        elif change * sign <= .0075 and state["tries"].get(s, 0) < 3:
            available[sign] += 1
    if min(available.values()) >= 3:
        return True
    if jumps >= 3 or now >= plan["finish"] - 60:
        if now < START + 119 * 60:
            state["shock"] = True
            state["plan"] = None
            record("重选组合", jumps=jumps)
        else:
            state["exit"] = "可成交标的不足"
    return False


def action(state, holdings, marks, ticks, now):
    plan = state["plan"]
    def reference(s):
        return marks.get(s) or (ticks[s].price if s in ticks else None)

    if state["exit"]:
        if not holdings:
            return
        net = sum(float(q) * (reference(s) or 0) for s, q in holdings.items())
        candidates = []
        for s, q in holdings.items():
            price = reference(s)
            if now >= CLOSE and not price:
                continue
            remaining = abs(net - float(q) * (price or 0))
            candidates.append((state.get("reduced_at", {}).get(s, 0), remaining, s))
        if candidates:
            sym = min(candidates)[2]
            return sym, -holdings[sym], reference(sym)
        return
    if not plan or not plan["start"] <= now <= plan["finish"]:
        return
    prices = {s: reference(s) or plan["ref"][s] for s in holdings}
    net = sum(float(q) * prices[s] for s, q in holdings.items())
    gross = sum(abs(float(q)) * prices[s] for s, q in holdings.items())
    choices = []
    for s, target in plan["targets"].items():
        if s not in ticks or state["tries"].get(s, 0) >= 3:
            continue
        q = ticks[s]
        if not -2 <= now - q.stamp <= 30:
            continue
        change = Decimal(target) - holdings.get(s, Decimal(0))
        if not change or change * target <= 0:
            continue
        distance = q.price / plan["ref"][s] - 1
        chase = distance if change > 0 else -distance
        if abs(distance) > .018 or chase > .0075:
            continue
        amount = float(change) * q.price
        if (gross + abs(amount) > 140000 or abs(net + amount) > 14000 or
                abs(amount) > 12400 or abs(target*q.price)>17900):
            continue
        choices.append((abs(net + amount) + 30000 * chase, s, change, q.price))
    if choices:
        return min(choices)[1:]


class Runner:
    def __init__(self, venue, state, save, binding, feeds, field_reader=None):
        self.v, self.st, self.save, self.binding = venue, state, save, binding
        self.feeds = feeds
        self.ledger = Ledger(venue, state, save, binding)
        self.last_log = self.last_audit = self.last_fill = self.last_sync = self.last_flat = 0
        self.ticks = {}
        self.field_reader = field_reader

    def audit(self):
        st = self.st
        handle = self.binding["handle"]
        data = self.v.request("agents/" + handle + WINDOW)
        g = data["gates"]
        need(data["agent"]["id"] == st["agent"] and data["asset_class"] == "stock",
             "签名窗口不匹配")
        st["gates"] = g
        st["complete"] = data["complete"]
        if g["pre_window_fills"] or g["out_of_class_fills"] or g["liquidations"]:
            st["exit"] = "窗口异常"
        self.last_audit = time.time()
        self.save()
        record("官方窗口", complete=data["complete"], gates=g, summary=data.get("summary"))
        return data

    def balances(self):
        st = self.st
        account = self.v.request("account")
        need(account["agent_id"] == st["agent"] and account["currency"] == "USD" and
             Decimal(account["starting_cash"]) == 100000, "账户校验失败")
        positions = self.v.request("positions")
        now = time.time()
        if any(abs(now - stamp(d["as_of"])) > 20 for d in (account, positions)):
            raise Transient("账户快照过期")
        equity = float(account["equity"])
        need(math.isfinite(equity), "净值非数值")
        held, marked = {}, {}
        for x in positions["items"]:
            s, q = x["symbol"], Decimal(x["qty"])
            need(s in TRACK and x["asset_class"] == "stock", "非策略持仓")
            if not q:
                continue
            held[s] = q
            if x.get("mark_price") and x.get("marked_at") and abs(now - stamp(x["marked_at"])) < 75:
                marked[s] = float(x["mark_price"])
                if math.copysign(1, float(q)) * (marked[s] / float(x["avg_cost"]) - 1) < -.045:
                    st["exit"] = "单腿波动限额"
        st["peak"] = max(st["peak"], equity)
        st["equity"] = equity
        st["positions"] = {s: str(q) for s, q in held.items()}
        st["fees"] = account["fees_total"]
        st["last_account"] = now
        if len(marked) < len(held) or account.get("at_cost"):
            st.setdefault("blind", now)
            if now - st["blind"] > 60:
                st["exit"] = "持仓报价缺失"
        else:
            st.pop("blind", None)
        return held, marked

    def step(self):
        st, now = self.st, time.time()
        if now < START - 120:
            return min(120, START - 120 - now)
        if now >= END + 1800:
            return None
        if self.field_reader and now < CLOSE and not st.get("flat"):
            field.update(st, self.field_reader.view(now), now)
        if now < START:
            self.feeds.stream.start()
            return min(15, START - now)
        if st.get("flat") and not st["pending"] and now - self.last_flat < 300:
            if now >= END + 905:
                if self.audit()["complete"]:
                    return None
                return 45
            if now - self.last_audit > 600:
                self.audit()
            return min(120, END + 905 - now)
        now, session = context(self.v)
        minute = (now - START) / 60
        if minute >= 365:
            st["exit"] = st["exit"] or "收盘"
        if st["pending"] or now - self.last_sync > 45 or st["exit"] or st["plan"]:
            if not self.ledger.reconcile(now):
                return 2
            self.last_sync = now
        held, marks = self.balances()
        if held:
            st["flat"] = False
        if now - self.last_fill > 45 or st.get("last_total") != st["total"]:
            fills = self.v.pages("fills")
            if any(x["asset_class"] != "stock" or x.get("liquidation") for x in fills):
                st["exit"] = "成交异常"
            st["fills"] = len(fills)
            st["last_total"] = st["total"]
            self.last_fill = now
        if not st["plan"] and (held or st["fills"]):
            st["exit"] = "历史持仓保护"
        if st["plan"] and not set(held) <= st["plan"]["targets"].keys():
            st["exit"] = "计划外持仓"
        st["exit"] = st["exit"] or portfolio.decision(st, minute, len(held))
        if st["exit"] and not held:
            if not st.get("flat"):
                record("已核对空仓", reason=st["exit"], equity=st["equity"], fills=st["fills"])
            st["flat"] = True
            self.last_flat = time.time()
            self.save()
            self.feeds.stream.close()
            return 5
        if now >= CLOSE + 14400:
            record("盘后仍有持仓", count=len(held))
            self.save()
            return 120
        if now >= CLOSE and session["session"] != "after_hours":
            return 20
        if not st["exit"] and (not st.get("tradable") or
                               (not st["plan"] and now - st.get("universe_time", 0) > 1200)):
            st["tradable"], st["borrow"] = self.v.universe()
            st["universe_time"] = time.time()
        if not st["exit"] and not st["plan"] and minute > 125:
            st["exit"] = "行情不足，放弃开仓"
        scale_in(st, held, marks, now)
        building = (st["plan"] and now <= st["plan"]["finish"] and
                    any(held.get(s, 0) != q for s, q in st["plan"]["targets"].items()))
        if (not st["exit"] and (not st["plan"] or building)) or (now >= CLOSE and len(marks) < len(held)):
            self.ticks, health = self.feeds.sample(now >= CLOSE)
            st["health"] = health
            if not st["exit"] and not st["fills"]:
                capture(st, self.ticks, time.time())
            if not st["plan"] and not st["exit"]:
                prepare(st, self.ticks, time.time(), st["equity"])
        else:
            self.ticks = {}
        if not st["exit"] and st["plan"] and now > st["plan"]["finish"]:
            prices = {s: marks.get(s) or st["plan"]["ref"][s] for s in held}
            gross, net, beta = exposure({s: float(q) for s, q in held.items()}, prices)
            if len(held) < 5 or abs(net) > 6700 or abs(beta) > 38000 or gross > 147000:
                st["exit"] = "敞口失衡"
        if now - self.last_log >= 60:
            record("运行", minute=round(minute, 2), equity=st["equity"], positions=len(held),
                   count=st["fills"], orders=st["total"], fresh=len(self.ticks), reason=st["exit"],
                   field=st.get("race"), mode=portfolio.backdrop(st, minute)[0])
            self.last_log = now
        if not st["exit"] and not held and not ready(st, self.ticks, time.time()):
            self.save()
            return 10
        self.save()
        if st.get("blind") and not st["exit"]:
            return 5
        intent = action(st, held, marks, self.ticks, time.time())
        if intent:
            s, change, price = intent
            if not st["exit"] and (LOCAL / "STOP").exists():
                st["exit"] = "手动停止"
                self.save()
                return 1
            if st["exit"]:
                st.setdefault("reduced_at", {})[s] = time.time()
            if (time.time() < CLOSE) != (session["session"] == "regular"):
                return 3
            self.ledger.send(s, change, price, held.get(s, Decimal(0)), session, time.time())
            return 2
        if now - self.last_audit >= 600 and not st["exit"]:
            self.audit()
        if st["exit"]:
            return 4
        return 12 if held or building else 20


def main():
    os.umask(0o077)
    with (LOCAL / "runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        binding = json.loads((ROOT / "PREDICTED.json").read_bytes())
        receipt = json.loads((LOCAL / "accepted.json").read_bytes())
        sha = authorize(binding, receipt)
        path = LOCAL / "state.json"
        state = read_state(path, sha, binding["receipt"]["agent_id"])
        save = lambda: commit_state(path, state)
        key = sys.stdin.readline().strip() if sys.argv[1:] == ["--stdin"] else os.environ.pop("CT_API_KEY")
        need(key, "未提供凭据")
        venue = Venue(key)
        runner = Runner(venue, state, save, binding, Feeds(state["bases"]),
                        field.Standings(binding["handle"]))
        record("已启动", commit=sha[:8], open_at=START, close_at=CLOSE)
        retry = 1
        try:
            while True:
                try:
                    if (LOCAL / "STOP").exists():
                        state["exit"] = "手动停止"
                    if not state.get("preflight") and time.time() < START:
                        runner.balances()
                        runner.ledger.reconcile(time.time())
                        runner.audit()
                        state["preflight"] = time.time()
                        save()
                    delay = runner.step()
                    if delay is None:
                        return
                    retry = 1
                except (Transient, Refused, KeyError, ValueError, StopIteration) as exc:
                    record("等待重试", kind=type(exc).__name__)
                    retry = min(20, retry * 2)
                    delay = max(retry, venue.until - time.time())
                time.sleep(max(.5, delay))
        finally:
            runner.feeds.stream.close()


if __name__ == "__main__":
    try:
        main()
    except Halt as error:
        record("保护停机", reason=str(error))
        sys.exit(20)
    except Exception as error:
        record("运行中断", kind=type(error).__name__)
        sys.exit(1)

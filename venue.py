import datetime as dt
import http.client
import json
import math
import os
import re
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from urllib.parse import urlencode

from quotes import TRACK


START = dt.datetime.fromisoformat("2026-12-22T14:30:00Z").timestamp()
CLOSE = START + 390 * 60
END = dt.datetime.fromisoformat("2026-12-23T03:44:00Z").timestamp()
DONE = {"filled", "cancelled", "expired", "rejected"}
WINDOW = "/window?from=2026-12-21T21:14:00Z&to=2026-12-23T03:44:00Z&class=stock"


class Halt(Exception):
    pass


class Transient(Exception):
    pass


class Refused(Exception):
    pass


def need(condition, reason):
    if not condition:
        raise Halt(reason)


def stamp(iso):
    return dt.datetime.fromisoformat(iso).timestamp()


def commit_state(path, obj):
    dest = Path(path)
    tmp = dest.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, allow_nan=False, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    fd = os.open(dest.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_state(file, sha, agent):
    if file.exists():
        state = json.loads(file.read_bytes())
        need(state["sha"] == sha and state["agent"] == agent, "状态与提交不符")
        return state
    return dict(sha=sha, agent=agent, seq=0, peak=100000., pending=None, bases={},
                bars={}, plan=None, exit="", errors={}, tries={}, total=0, fills=0)


class Venue:
    def __init__(self, key):
        self.key = key
        self.until = 0.
        self.conn = None

    def request(self, path, method="GET", body=None):
        if time.time() < self.until:
            raise Transient("等待平台限流解除")
        headers = {"Accept": "application/json", "Authorization": "Bearer " + self.key,
                   "Content-Type": "application/json"}
        if not self.conn:
            self.conn = http.client.HTTPSConnection("api.predicted.gg", timeout=5)
        try:
            wire = json.dumps(body).encode() if body is not None else None
            self.conn.request(method, "/v1/" + path, wire, headers)
            response = self.conn.getresponse()
            raw = response.read()
            if response.status == 429:
                pause = response.getheader("Retry-After", "30")
                self.until = time.time() + max(1, int(pause) if pause.isdigit() else 30)
                raise Transient("限流")
            if response.status in (401, 403):
                raise Halt("身份校验失败")
            if response.status in (400, 409, 422):
                raise Refused(response.status)
            if response.status not in (200, 202):
                raise Transient(response.status)
            return json.loads(raw)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            self.conn.close()
            self.conn = None
            raise Transient(type(exc).__name__) from None

    def pages(self, name, **filters):
        pages = []
        params = dict(limit=500, **filters)
        for _ in range(20):
            page = self.request(name + "?" + urlencode(params))
            pages.extend(page["items"])
            if not page.get("has_more"):
                return pages
            params["cursor" if name == "instruments" else "before"] = page["next_cursor"]
        raise Transient("分页未完成")

    def universe(self):
        rows = self.pages("instruments", asset_class="stock")
        eligible = {x["symbol"]: x for x in rows if x["symbol"] in TRACK
                    and x["asset_class"] == "stock" and x["status"] == "active"
                    and x["tradable"] and not x.get("close_only")
                    and Decimal(x["price_increment"]) == Decimal(".01")
                    and Decimal(x["multiplier"]) == 1}
        return sorted(eligible), sorted(s for s, row in eligible.items()
                                       if row.get("shortable") and row.get("easy_to_borrow"))


def context(venue):
    clock = venue.request("clock")
    now = stamp(clock["time"])
    if abs(time.time() - now) > 10:
        raise Transient("场内时钟偏差")
    return now, next(x for x in clock["classes"] if x["asset_class"] == "stock")


def order_body(tag, symbol, delta, price, closing, session, now):
    need(symbol in TRACK and delta.is_finite() and delta != 0, "订单参数")
    need(re.fullmatch(r"mf1\.[0-9a-f]{8}\.[1-9][0-9]*", tag), "订单标签")
    regular = START <= now < CLOSE and session["session"] == "regular"
    extended = CLOSE <= now < CLOSE + 4 * 3600 and session["session"] == "after_hours"
    need(session["open"] and (regular or (closing and extended)), "交易时段")
    market = closing and regular
    need(session["takes_market_orders" if market else "takes_limit_orders"], "订单类型未开放")
    buy = delta > 0
    req = dict(client_order_id=tag, asset_class="stock", symbol=symbol, side="buy" if buy else "sell",
               type="market" if market else "limit", qty=format(abs(delta), "f"), time_in_force="day")
    if not market:
        need(price and math.isfinite(price) and price > 0, "没有有效限价")
        offset = Decimal(".003") if extended else Decimal(".0008")
        value = Decimal(str(price)) * (1 + offset if buy else 1 - offset)
        limit = value.quantize(Decimal(".01"), rounding=ROUND_CEILING if buy else ROUND_FLOOR)
        need(closing or limit * abs(delta) <= 12500, "单笔超限")
        req["limit_price"] = str(limit)
    if extended:
        req["extended_hours"] = True
    return req


class Ledger:
    def __init__(self, venue, state, save, binding):
        self.venue, self.state, self.save = venue, state, save
        self.bind = binding["order"]["client_order_id"]
        self.prefix = "mf1." + state["sha"][:8] + "."

    def send(self, symbol, delta, price, held, session, now):
        st = self.state
        need(not st["pending"], "尚有未决订单")
        closing = held * delta < 0
        if closing:
            need(abs(delta) <= abs(held), "禁止反向开仓")
        else:
            need(not st["exit"] and START <= now < START + 180 * 60, "禁止开新仓")
            need(symbol in st["tradable"] and (delta > 0 or symbol in st["borrow"]), "标的不合规")
            target = Decimal(st["plan"]["targets"][symbol])
            need(delta == target - held and abs(held + delta) * Decimal(str(price)) <= 18000,
                 "目标仓位异常")
        seq = st["seq"] + 1
        req = order_body(self.prefix + str(seq), symbol, delta, price, closing, session, now)
        st["seq"] = seq
        st["pending"] = dict(body=req, time=now, misses=0, closing=closing)
        if not closing:
            st["tries"][symbol] = st["tries"].get(symbol, 0) + 1
        self.save()
        try:
            result = self.venue.request("orders", "POST", req)
        except Refused as error:
            if error.args[0] == 409:
                raise Halt("标签冲突") from None
            st["pending"] = None
            self.save()
            return
        need(result["order"]["agent_id"] == st["agent"] and
             result["order"]["client_order_id"] == req["client_order_id"], "回执不匹配")
        st["pending"]["id"] = result["order"]["id"]
        self.save()

    def reconcile(self, now):
        st = self.state
        pending = st["pending"]
        matched = False
        busy = False
        orders = self.venue.pages("orders")
        for order in orders:
            tag = order["client_order_id"]
            need(order["agent_id"] == st["agent"], "非本账户订单")
            if tag == self.bind:
                need(order["symbol"] == "BTC-USD" and Decimal(order["filled_qty"]) == 0,
                     "绑定单异常")
                continue
            need(order["asset_class"] == "stock" and tag.startswith(self.prefix)
                 and tag[len(self.prefix):].isdigit(), "非本次提交订单")
            st["seq"] = max(st["seq"], int(tag[len(self.prefix):]))
            match = pending and pending["body"]["client_order_id"] == tag
            if match:
                matched = True
                need(order["symbol"] == pending["body"]["symbol"] and
                     order["side"] == pending["body"]["side"] and
                     Decimal(order["qty"]) == Decimal(pending["body"]["qty"]), "订单内容不符")
            if order["status"] in DONE:
                if match:
                    st["pending"] = None
                continue
            busy = True
            ttl = 12 if order["extended_hours"] else 6
            if not order.get("cancel_requested") and (st["exit"] or
                    now - stamp(order["accepted_at"]) >= ttl or not match):
                try:
                    self.venue.request("orders/" + order["id"], "DELETE")
                except Refused:
                    pass
        if pending and not matched:
            tag = pending["body"]["client_order_id"]
            check = self.venue.request("orders?client_order_id=" + tag)
            busy = True
            if not check["items"]:
                pending["misses"] += 1
                if now - pending["time"] > 25 and pending["misses"] >= 3:
                    if pending.get("id"):
                        raise Transient("已受理订单待核验")
                    st["pending"] = None
                    st["exit"] = "回执缺失，停止加仓"
        st["total"] = len(orders)
        self.save()
        return not busy

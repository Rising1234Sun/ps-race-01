import concurrent.futures
import datetime as dt
import http.client
import json
import math
import os
import pathlib
import statistics
import subprocess
import threading
import time
import urllib.parse
from typing import NamedTuple
from zoneinfo import ZoneInfo


NY = ZoneInfo("America/New_York")
TRACK = ("SPY QQQ IWM DIA TLT GLD SLV XLE XLP XLU XLV XLY AAPL MSFT NVDA "
         "AMZN TSLA AVGO PLTR META AMD GOOGL SMH SOXX MU MRVL ARM TSM INTC "
         "ASML QCOM AMAT LRCX KLAC TXN SNDK ORCL NFLX ADBE CRM JPM COST WMT "
         "LLY XOM UNH CAT").split()
ARCA = set("SPY IWM DIA GLD SLV XLE XLP XLU XLV XLY".split())
NYSE = set("TSM ORCL CRM JPM WMT LLY XOM UNH CAT".split())


class Tick(NamedTuple):
    price: float
    opening: float
    previous: float
    stamp: float
    source: str


def number(value):
    return float(str(value).replace(",", ""))


def fetch(host, path, query):
    c = http.client.HTTPSConnection(host, timeout=4)
    try:
        c.request("GET", path + "?" + urllib.parse.urlencode(query, safe=","),
                  headers={"Accept": "*/*", "User-Agent": "Mozilla/5.0"})
        r = c.getresponse()
        if r.status != 200:
            raise ConnectionError(r.status)
        return r.read(1_000_000)
    finally:
        c.close()


def cnbc(extended=False):
    raw = fetch("quote.cnbc.com", "/quote-html-webservice/restQuote/symbolType/symbol",
                dict(symbols="|".join(TRACK), requestMethod="itv", noform=1,
                     partnerId=2, fund=1, exthrs=1, output="json"))
    for item in json.loads(raw)["FormattedQuoteResult"]["FormattedQuote"]:
        try:
            row = item["ExtendedMktQuote"] if extended else item
            if str(item.get("realTime")).lower() != "true":
                continue
            stamp = dt.datetime.fromisoformat(row["last_time"]).timestamp()
            yield item["symbol"], Tick(number(row["last"]), number(item["open"]),
                                       number(item["previous_day_closing"]), stamp, "cnbc")
        except (ValueError, TypeError, KeyError):
            continue


def east():
    codes = ",".join(f"{107 if s in ARCA else 106 if s in NYSE else 105}.{s}" for s in TRACK)
    raw = fetch("push2.eastmoney.com", "/api/qt/ulist.np/get",
                dict(fltt=2, secids=codes, fields="f2,f12,f13,f17,f18,f124"))
    for x in json.loads(raw)["data"]["diff"]:
        try:
            yield x["f12"], Tick(float(x["f2"]), float(x["f17"]), float(x["f18"]),
                                 float(x["f124"]), "east")
        except (ValueError, TypeError, KeyError):
            continue


def tencent():
    c = http.client.HTTPSConnection("qt.gtimg.cn", timeout=4)
    try:
        c.request("GET", "/q=" + ",".join("us" + s for s in TRACK))
        r = c.getresponse()
        if r.status != 200:
            raise ConnectionError(r.status)
        for row in r.read(100_000).decode("gb18030", "replace").split(";"):
            try:
                parts = row.split("~")
                stamp = dt.datetime.fromisoformat(parts[30]).replace(tzinfo=NY).timestamp()
                yield parts[2].split(".")[0], Tick(float(parts[3]), float(parts[5]),
                                                    float(parts[4]), stamp, "tencent")
            except (IndexError, ValueError):
                continue
    finally:
        c.close()


def select(sources, now, age=35):
    out = {}
    for symbol in TRACK:
        pool = [d[symbol] for d in sources if symbol in d]
        pool = [q for q in pool if -2 <= now - q.stamp <= age
                and all(math.isfinite(x) and 5 < x < 10000 for x in q[:3])
                and .82 < q.opening / q.previous < 1.18
                and .78 < q.price / q.opening < 1.22
                and dt.datetime.fromtimestamp(q.stamp, NY).date() ==
                    dt.datetime.fromtimestamp(now, NY).date()]
        if not pool:
            continue
        pool.sort(key=lambda t: -t.stamp)
        if len(pool) > 1:
            mid = statistics.median(q.price for q in pool)
            op = statistics.median(q.opening for q in pool)
            pool = [q for q in pool if abs(q.price / mid - 1) < .0015
                    and abs(q.opening / op - 1) < .003]
            if len(pool) < 2:
                continue
        out[symbol] = pool[0]
    return out


class Stream:
    def __init__(self):
        self.latest = {}
        self.active = False
        self.mutex = threading.Lock()
        self.proc = None
        self.delay = 5
        self.restart = 0

    def start(self):
        if self.active or time.monotonic() < self.restart:
            return
        self.active = True
        threading.Thread(target=self.consume, daemon=True).start()

    def consume(self):
        try:
            path = pathlib.Path(__file__).with_name("stream.mjs")
            with subprocess.Popen(["node", str(path), *TRACK], stdout=subprocess.PIPE,
                                  env={"PATH": os.environ["PATH"]}, text=True,
                                  stderr=subprocess.DEVNULL) as p:
                self.proc = p
                for line in p.stdout:
                    try:
                        s, price, stamp, session, op, prev = json.loads(line)
                        if s in TRACK and abs(time.time() - stamp) <= 60:
                            with self.mutex:
                                self.latest[s] = (price, stamp, session, op, prev)
                            self.delay = 5
                    except (TypeError, ValueError):
                        continue
        except OSError:
            pass
        finally:
            self.restart = time.monotonic() + self.delay
            self.delay = min(300, 2 * self.delay)
            self.active = False

    def snapshot(self, bases, session=1):
        result = {}
        with self.mutex:
            for s, (price, stamp, hours, op, prev) in self.latest.items():
                op, prev = bases.get(s, (op, prev))
                if hours == session and op and prev:
                    result[s] = Tick(price, op, prev, stamp, "yahoo")
        return result

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


class Feeds:
    def __init__(self, bases=None):
        self.errors = {}
        self.next_try = {}
        self.bases = bases if bases is not None else {}
        self.stream = Stream()

    def sample(self, extended=False):
        self.stream.start()
        jobs = {"cnbc": lambda: cnbc(extended), "east": east, "tencent": tencent}
        def read(name):
            start = time.monotonic()
            rows = dict(jobs[name]())
            return rows, round(time.monotonic() - start, 3)

        sources, health = [], {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            futures = {executor.submit(read, name): name for name in jobs
                       if self.next_try.get(name, 0) <= time.time()}
            for future in concurrent.futures.as_completed(futures):
                name = futures[future]
                try:
                    rows, elapsed = future.result()
                    ages = [time.time() - q.stamp for q in rows.values()]
                    health[name] = [len(rows), elapsed, round(statistics.median(ages), 1),
                                    sum(-2 <= t <= 45 for t in ages)]
                    sources.append(rows)
                    self.errors[name] = 0
                except Exception as exc:
                    n = self.errors[name] = self.errors.get(name, 0) + 1
                    self.next_try[name] = time.time() + min(600, 15 * 2 ** min(n, 6))
                    health[name] = type(exc).__name__
        now = time.time()
        http = select(sources, now)
        if not extended:
            # 延时源只补同一常规盘的开盘价与昨收，委托仍要求新鲜的成交价。
            day = dt.datetime.fromtimestamp(now, NY)
            start = day.replace(hour=9, minute=30, second=0, microsecond=0).timestamp()
            for source in sources:
                for symbol, quote in source.items():
                    if (symbol in TRACK and start <= quote.stamp <= now + 2 and
                            5 < quote.opening < 10000 and 5 < quote.previous < 10000
                            and .82 < quote.opening / quote.previous < 1.18):
                        self.bases.setdefault(symbol, (quote.opening, quote.previous))
            for symbol, quote in http.items():
                self.bases[symbol] = (quote.opening, quote.previous)
        live = self.stream.snapshot(self.bases, 2 if extended else 1)
        health["yahoo"] = sum(-2 <= now - q.stamp <= 35 for q in live.values())
        return select(sources + [live], now), health

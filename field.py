import http.client
import json
import math
import re
import threading
import time
from statistics import median

from venue import WINDOW, stamp


SITE = "make.fun"
VENUE = "api.predicted.gg"
BOARD = "/api/competitions/predicted-stocks-race-01/leaderboard"
PUBLIC = "/v1/leaderboard?board=provisional&class=stock&limit=500&sort=profit"


def get(host, path):
    conn = http.client.HTTPSConnection(host, timeout=5)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        r = conn.getresponse()
        if r.status != 200:
            raise ConnectionError(r.status)
        return json.loads(r.read(12_000_000))
    finally:
        conn.close()


def intersection(board, agents, own):
    eligible = {}
    printed = []
    for entry in board["entries"]:
        match = re.fullmatch(r"https://predicted\.gg/a/([a-zA-Z0-9_-]+)", entry.get("entry_link_url") or "")
        if not match or not entry.get("ranked") or not entry.get("compliant"):
            continue
        name = match.group(1)
        if name == own:
            continue
        vals = entry.get("values") or {}
        if vals.get("valid") != 1:
            continue
        eligible[name] = int(vals.get("window_fills") or 0)
        if eligible[name] >= 10 and float(vals.get("mppm_gamma10") or 0) > 0:
            printed.append((entry["rank"], float(vals["raw_profit_usd"])))
    matched = {}
    for row in agents:
        for item in [row] + (row.get("siblings") or []):
            name = item["agent"]["handle"]
            if name in eligible and set(item.get("classes") or []) == {"stock"}:
                value = float(item["profit"])
                if math.isfinite(value):
                    matched[name] = value
    return eligible, matched, sorted(printed)


def sample(own):
    board = get(SITE, BOARD)
    agents, complete = [], False
    path = PUBLIC
    for _ in range(4):
        page = get(VENUE, path)
        if abs(time.time()-stamp(page["as_of"])) > 300:
            raise ValueError("公开数据延迟")
        agents.extend(page["items"])
        if not page.get("has_more"):
            complete = True
            break
        path = PUBLIC + "&after=" + str(int(page["next_cursor"]))
    eligible, marked, printed = intersection(board, agents, own)
    potential, confirmed, delays = [], [], []
    checked = 0
    for name in sorted(marked, key=marked.get, reverse=True):
        if marked[name] <= 0 or checked >= 9 or len(confirmed) >= 5:
            break
        checked += 1
        try:
            snap = get(VENUE, "/v1/agents/" + name + WINDOW)
            gate = snap["gates"]
            if (snap["agent"]["handle"] != name or snap["asset_class"] != "stock"
                    or gate["pre_window_fills"] or gate["out_of_class_fills"]
                    or gate["liquidations"] or snap["agent"]["status"] == "gone"):
                continue
            start = float(snap["summary"]["start_equity"])
            pnl = float(snap["summary"]["end_equity"]) - start
            age = time.time() - stamp(snap["as_of"])
            if start != 100000 or not math.isfinite(pnl) or pnl <= 0 or not -5 <= age <= 1100:
                continue
            if gate["window_fills"] >= 3:
                potential.append(pnl)
            if (gate["window_fills"] >= 10 and gate["orders_accepted"] > 0
                    and 5 * gate["tagged_orders"] >= 4 * gate["orders_accepted"]):
                confirmed.append(pnl)
                delays.append(round(age))
        except (KeyError, TypeError, ValueError):
            continue
    confirmed.sort(reverse=True)
    potential.sort(reverse=True)
    ref = max(0., printed[2][1]) if len(printed) >= 3 else 0.
    threshold = max(ref, confirmed[2] if len(confirmed) >= 3 else 0.)
    known = sum(v >= 10 for v in eligible.values())
    found = sum(eligible[s] >= 10 for s in marked)
    observed = complete and found >= max(3, known * .7)
    return dict(at=time.time(), active=found, joined=len(marked), known=known,
                top=confirmed[:3], delay=max(delays, default=0), published=ref,
                line=round(threshold, 2), nearby=round(potential[2], 2) if len(potential)>=3 else 0.,
                reliable=bool(ref or (observed and len(confirmed)>=3)))


class Standings:
    def __init__(self, own):
        self.own = own
        self.last = None
        self.next = 0
        self.worker = None

    def refresh(self):
        try:
            self.last = sample(self.own)
        except Exception:
            self.next = time.time()+180

    def view(self, now):
        if now >= self.next and not (self.worker and self.worker.is_alive()):
            self.next = now + 120
            self.worker = threading.Thread(target=self.refresh, daemon=True)
            self.worker.start()
        if self.last and 0 <= now-self.last["at"] <= 360:
            return self.last
        return None


def update(st, snap, now):
    if not snap or not -5 <= now - snap["at"] <= 360:
        st.pop("race", None)
        return
    prev = st.get("race", {})
    if prev.get("at") == snap["at"]:
        return
    trend = [x for x in st.get("lines", []) if now-x[0] < 3600]
    if snap["reliable"]:
        trend.append([snap["at"], snap["line"]])
    st["lines"] = trend[-30:]
    level = median(x[1] for x in trend[-3:]) if trend else 0.
    change = min(200., max(0., (snap["line"] - trend[-8:][0][1]) * .5)) if trend else 0.
    speed = 0.
    if len(trend) >= 12:
        early = median(v for t, v in trend[:5])
        elapsed = (trend[-2][0]-trend[2][0])/60
        middle = median(v for t,v in trend[len(trend)//2-2:len(trend)//2+3])
        if level > middle > early and elapsed >= 15:
            speed = min(.014 * level, (level-early)/elapsed)
    margin = max(45., .06*level) + min(95., snap["delay"]*.10) + change
    aim = max(35., level, snap["line"], min(snap["nearby"], level+180.)) + margin
    st["race"] = dict(snap, aim=round(aim, 2), speed=round(speed, 3),
                      ready=snap["reliable"] and len(trend)>=2 and trend[-1][0]-trend[-2][0] <= 360)

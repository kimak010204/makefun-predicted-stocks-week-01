#!/usr/bin/env python3
"""Live paper-trading bot for make.fun campaign predicted-stocks-week-01.

Strategy (built for MPPM at gamma=10, which punishes variance hard):
a cash-ballasted, diversified basket of liquid US equities/ETFs.
Gross exposure is only 20-33% of equity (scaled by trend breadth),
the rest stays in cash. No leverage, no shorts, no options, stock
asset class only. Names are screened on 20/50-day trend and 1-3 month
momentum from a free daily price feed and weighted by inverse recent
volatility with a per-name cap, so no single volatile name dominates.

Entries are staged in two tranches per name across the first two
sessions the bot trades (compressed if it starts late), which yields
well over the required 10 stock fills while keeping every order
tagged mf1.<commit8>.<n>. Fees are roughly 0.1% per fill, so the bot
trades rarely: no churn, no rebalancing trades, only entries, risk
exits, and one final flatten.

Risk guards:
  * portfolio drawdown from peak equity > 1.8%  -> flatten and lock
  * gain from start equity >= 0.9%              -> flatten and lock
    (protects a strong MPPM instead of giving it back)
  * a single name down > 4% from its average entry -> sell that name
  * no new buys on the final session (30 Dec) unless fills are still
    short of the gate, and never in the final afternoon
  * everything is flattened during the final session starting
    19:30Z, targeted complete by 20:30Z, before the 21:00Z close
Positions are held over the Christmas/weekend gap: the basket is
diversified and low-gross, and trimming/rebuying would pay the
~0.1% fee twice for little risk reduction. The guards above still
apply at the next session open.

Orders are market orders (time_in_force gtc): fills matter for the
>=10-fill gate and the basket names are highly liquid; the venue's
volume cap may partial-fill, so filled_qty is read and recorded.
Sizing uses the feed's latest price (Yahoo chart API daily closes
with the live regular-market price as the final point, Stooq CSV as
fallback); if no fresh price is available the bot places no new
buys rather than trading blind, but guards/flatten still run from
position quantities.

Usage:
  python3 bot.py --dry-run   # print the plan, send nothing
  python3 bot.py --once      # one live cycle
  python3 bot.py             # live loop, session-aware sleep
  python3 bot.py --self-test # offline unit checks

Live env: CT_API_KEY and RACE_COMMIT8 (8 hex chars of the submitted
commit). Optional: PREDICTED_API_URL, BOT_STATE, BOT_LOG.
State (order counter, tranche stage, peak equity, lock flag) lives
outside the repo. Standard library only.
"""

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "JPM", "XOM"]
SESSIONS = {
    date(2026, 12, 23): (dtime(14, 30), dtime(21, 0)),
    date(2026, 12, 24): (dtime(14, 30), dtime(18, 0)),  # early close
    date(2026, 12, 28): (dtime(14, 30), dtime(21, 0)),
    date(2026, 12, 29): (dtime(14, 30), dtime(21, 0)),
    date(2026, 12, 30): (dtime(14, 30), dtime(21, 0)),
}
FINAL_DAY = date(2026, 12, 30)
FLATTEN_FROM = dtime(19, 30)       # final session: start flattening (UTC)
NO_BUY_AFTER_FINAL = dtime(16, 0)  # final session: no buys after this (UTC)
OPEN_SETTLE_MIN = 10               # skip the first minutes after the open
CLOSE_BUFFER_MIN = 15              # no new buys this close to the close
DRAWDOWN_LIMIT = 0.018
PROFIT_LOCK = 0.009
NAME_STOP = 0.04
TRANCHES = 2
MIN_NOTIONAL = 10.0
ORDER_EQUITY_CAP = 0.24            # venue cap is 25% of equity per opening order
FEED_TTL_SEC = 6 * 3600
FEED_MAX_AGE_SEC = 3 * 24 * 3600
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    log_path = os.environ.get("BOT_LOG")
    if log_path:
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------- sessions

def session_window(day: date):
    """(open_dt, close_dt) in UTC for a session date, or None."""
    hours = SESSIONS.get(day)
    if not hours:
        return None
    return (
        datetime.combine(day, hours[0], tzinfo=timezone.utc),
        datetime.combine(day, hours[1], tzinfo=timezone.utc),
    )


def in_session(now: datetime) -> bool:
    window = session_window(now.date())
    return bool(window and window[0] <= now < window[1])


def remaining_sessions(now: datetime) -> int:
    """Sessions not yet closed, including today's if still ahead/open."""
    count = 0
    for day in SESSIONS:
        window = session_window(day)
        if window and now < window[1]:
            count += 1
    return count


def buys_allowed(now: datetime, accepted_orders: int) -> tuple[bool, str]:
    window = session_window(now.date())
    if not window:
        return False, "not a session day"
    open_dt, close_dt = window
    if now < open_dt + timedelta(minutes=OPEN_SETTLE_MIN):
        return False, "before open settle window"
    if now >= close_dt - timedelta(minutes=CLOSE_BUFFER_MIN):
        return False, "too close to session close"
    if now.date() == FINAL_DAY:
        if now.time() >= NO_BUY_AFTER_FINAL:
            return False, "final session afternoon"
        if accepted_orders >= 12:
            return False, "final session and fill gate already covered"
    return True, "ok"


# ---------------------------------------------------------------- state

def state_path() -> Path:
    override = os.environ.get("BOT_STATE")
    if override:
        return Path(override)
    return Path.home() / ".cache" / "predicted-stocks-bot" / "state.json"


def load_state() -> dict:
    path = state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_state(state: dict) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def fresh_state() -> dict:
    return {
        "counter": 0,            # accepted tagged orders so far (next n = +1)
        "accepted_orders": 0,
        "start_equity": None,
        "peak_equity": None,
        "locked": False,
        "lock_reason": None,
        "tranches": {},          # symbol -> {stage, last_date, last_ts, cooldown_until}
        "stopped": [],           # symbols sold by the per-name stop, never rebought
    }


# ---------------------------------------------------------------- venue API

class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code or ""
        self.message = message or ""


class Venue:
    def __init__(self, api_key: str, base_url: str):
        self.api_key = api_key
        self.base = base_url.rstrip("/")

    def _request(self, method: str, path: str, payload=None, timeout=20):
        url = self.base + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.api_key}")
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
                return json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            code, message = "", body[:200]
            try:
                parsed = json.loads(body)
                code = str(parsed.get("code", ""))
                message = str(parsed.get("message", message))
            except ValueError:
                pass
            raise ApiError(exc.code, code, message) from exc

    def get(self, path: str):
        return self._request("GET", path)

    def place_order(self, payload: dict):
        """POST an order; one retry on network failure reuses the same
        client_order_id, which the venue treats idempotently."""
        try:
            return self._request("POST", "/v1/orders", payload)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(2)
            return self._request("POST", "/v1/orders", payload)


def as_list(payload, *keys):
    """Defensively pull a list out of varied response shapes."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys + ("items", "data", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested = as_list(value, *keys)
                if nested:
                    return nested
    return []


def as_float(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_account(payload) -> dict:
    node = payload if isinstance(payload, dict) else {}
    for key in ("account", "data"):
        if isinstance(node.get(key), dict):
            node = node[key]
            break
    equity = None
    for key in ("equity", "total_equity", "net_liquidation", "balance", "cash"):
        equity = as_float(node.get(key))
        if equity is not None:
            break
    return {"equity": equity, "cash": as_float(node.get("cash")), "raw": node}


def parse_positions(payload) -> list[dict]:
    positions = []
    for item in as_list(payload, "positions"):
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or item.get("instrument") or "").upper()
        qty_raw = item.get("qty", item.get("quantity", item.get("shares")))
        qty = as_float(qty_raw)
        if not symbol or qty is None or qty == 0:
            continue
        avg = None
        for key in ("avg_entry_price", "average_entry_price", "avg_price",
                    "entry_price", "cost_basis_per_share"):
            avg = as_float(item.get(key))
            if avg is not None:
                break
        mark = None
        for key in ("mark_price", "current_price", "last_price", "price"):
            mark = as_float(item.get(key))
            if mark is not None:
                break
        positions.append({
            "symbol": symbol,
            "qty": qty,
            "qty_raw": str(qty_raw),
            "avg_entry": avg,
            "mark": mark,
            "asset_class": str(item.get("asset_class") or "stock").lower(),
        })
    return positions


def parse_instruments(payload) -> set:
    symbols = set()
    for item in as_list(payload, "instruments", "symbols"):
        if isinstance(item, str):
            symbols.add(item.upper())
        elif isinstance(item, dict):
            sym = item.get("symbol") or item.get("ticker") or item.get("name")
            if sym:
                symbols.add(str(sym).upper())
    return symbols


# ---------------------------------------------------------------- price feed

def fetch_yahoo_closes(symbol: str) -> list[float]:
    """Daily closes from the Yahoo chart API; the final point is
    replaced with the live regular-market price when available so
    sizing uses a fresh reference."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?range=6mo&interval=1d")
    req = urllib.request.Request(url)
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    result = payload["chart"]["result"][0]
    raw = result["indicators"]["quote"][0]["close"]
    closes = [float(c) for c in raw if c is not None and float(c) > 0]
    live = as_float(result.get("meta", {}).get("regularMarketPrice"))
    if closes and live and live > 0:
        closes[-1] = live
    return closes[-90:]


def fetch_stooq_closes(symbol: str) -> list[float]:
    url = f"https://stooq.com/q/d/l/?s={symbol.lower()}.us&i=d"
    req = urllib.request.Request(url)
    req.add_header("User-Agent", USER_AGENT)
    with urllib.request.urlopen(req, timeout=20) as resp:
        text = resp.read().decode("utf-8", "replace")
    closes = []
    for row in csv.DictReader(io.StringIO(text)):
        close = as_float(row.get("Close"))
        if close is not None and close > 0:
            closes.append(close)
    return closes[-90:]


def fetch_closes(symbol: str) -> list[float]:
    """Yahoo first (Stooq bot-walls some IPs), Stooq as fallback."""
    try:
        series = fetch_yahoo_closes(symbol)
        if len(series) >= 55:
            return series
    except Exception as exc:
        log(f"yahoo feed failed {symbol}: {exc}")
    return fetch_stooq_closes(symbol)


def load_feed() -> dict:
    """symbol -> list of daily closes (oldest first). Cached on disk;
    stale cache is used only within FEED_MAX_AGE_SEC, else dropped."""
    cache_file = state_path().parent / "feed-cache.json"
    now = time.time()
    cached = {}
    try:
        blob = json.loads(cache_file.read_text(encoding="utf-8"))
        if now - float(blob.get("ts", 0)) <= FEED_MAX_AGE_SEC:
            cached = blob.get("closes", {})
            if now - float(blob.get("ts", 0)) <= FEED_TTL_SEC and cached:
                return {k: list(v) for k, v in cached.items()}
    except (OSError, ValueError, TypeError):
        cached = {}
    closes = {}
    for symbol in UNIVERSE:
        try:
            series = fetch_closes(symbol)
            if len(series) >= 55:
                closes[symbol] = series
        except Exception as exc:  # feed must never crash the bot
            log(f"feed fetch failed {symbol}: {exc}")
    if closes:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps({"ts": now, "closes": closes}), encoding="utf-8")
        except OSError:
            pass
        return closes
    return {k: list(v) for k, v in cached.items()}


def sma(series: list[float], n: int):
    if len(series) < n:
        return None
    return sum(series[-n:]) / n


def daily_vol(series: list[float], n: int = 20):
    if len(series) < n + 1:
        return None
    rets = [math.log(series[i] / series[i - 1]) for i in range(len(series) - n, len(series))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
    return math.sqrt(var)


def analyse(symbol: str, closes: list[float]) -> dict:
    last = closes[-1]
    sma20, sma50 = sma(closes, 20), sma(closes, 50)
    mom21 = last / closes[-22] - 1 if len(closes) >= 22 else 0.0
    mom63 = last / closes[-64] - 1 if len(closes) >= 64 else mom21
    vol = daily_vol(closes) or 0.02
    above_trend = bool(sma50 and last > sma50)
    eligible = above_trend or mom63 > 0
    score = mom63 + 0.5 * mom21 + (0.02 if sma20 and last > sma20 else 0.0)
    return {
        "symbol": symbol, "price": last, "sma20": sma20, "sma50": sma50,
        "mom21": mom21, "mom63": mom63, "vol": max(vol, 0.003),
        "eligible": eligible, "score": score,
    }


def build_plan(feed: dict, supported: set | None) -> dict:
    """Return {gross, weights{symbol:weight}, info{symbol:analysis}}.
    Falls back to equal weights when the feed is unavailable."""
    candidates = [s for s in UNIVERSE if supported is None or s in supported]
    if len(candidates) < 7:
        # A truncated/paginated instruments page must not shrink the
        # basket below a diversified, gate-clearing size; unsupported
        # names simply refuse at order time and cost no tag share.
        candidates = list(UNIVERSE)
    info = {}
    for symbol in candidates:
        closes = feed.get(symbol)
        if closes and len(closes) >= 55:
            info[symbol] = analyse(symbol, closes)
    if len(info) < max(4, len(candidates) // 2):
        # Feed too thin: equal-weight basket, mid gross, prices unknown
        # for names without data (those buys are skipped live).
        weights = {s: 1.0 / len(candidates) for s in candidates}
        return {"gross": 0.25, "weights": weights, "info": info, "feed_ok": False}
    eligible = [s for s in candidates if s in info and info[s]["eligible"]]
    breadth = len(eligible) / max(len(info), 1)
    if breadth >= 0.7:
        gross = 0.33
    elif breadth >= 0.5:
        gross = 0.29
    elif breadth >= 0.35:
        gross = 0.25
    else:
        gross = 0.20
    chosen = eligible
    if len(chosen) < 7:
        # Weak tape: gross is already cut above; still hold at least
        # seven names (best scores) for diversification and so the
        # two-tranche entry plan alone clears the >=10-fill gate.
        ranked = sorted(info, key=lambda s: info[s]["score"], reverse=True)
        chosen = ranked[:7]
    raw = {s: 1.0 / info[s]["vol"] for s in chosen}
    weights = capped_weights(raw)
    return {"gross": gross, "weights": weights, "info": info, "feed_ok": True,
            "breadth": breadth}


def capped_weights(raw: dict) -> dict:
    """Normalise inverse-vol weights with a per-name cap, redistributing
    the excess to uncapped names."""
    if not raw:
        return {}
    cap = max(0.16, 1.3 / len(raw))
    weights = {s: 0.0 for s in raw}
    remaining = 1.0
    pool = dict(raw)
    while pool:
        total = sum(pool.values())
        over = [s for s in pool if remaining * pool[s] / total > cap]
        if not over:
            for s in pool:
                weights[s] = remaining * pool[s] / total
            break
        for s in over:
            weights[s] = cap
            remaining -= cap
            del pool[s]
        if remaining <= 0:
            break
    total = sum(weights.values())
    return {s: w / total for s, w in weights.items()} if total > 0 else weights


def fmt_qty(qty: float) -> str:
    return f"{qty:.6f}".rstrip("0").rstrip(".") or "0"


# ---------------------------------------------------------------- trading

class Bot:
    def __init__(self, venue: Venue, commit8: str, state: dict):
        self.venue = venue
        self.commit8 = commit8
        self.state = state

    def next_tag(self) -> str:
        return f"mf1.{self.commit8}.{self.state['counter'] + 1}"

    def send(self, payload: dict, label: str) -> bool:
        """Send one tagged order. The counter advances only when the
        venue accepts, so a refused order never burns a tag number;
        on an ambiguous network failure it advances to stay unique."""
        payload = dict(payload, client_order_id=self.next_tag())
        try:
            result = self.venue.place_order(payload)
        except ApiError as exc:
            log(f"order refused {label} tag={payload['client_order_id']} "
                f"code={exc.code} msg={exc.message}")
            return False
        except Exception as exc:
            self.state["counter"] += 1
            self.state["accepted_orders"] += 1
            save_state(self.state)
            log(f"order outcome unknown {label} tag={payload['client_order_id']}: {exc}")
            return False
        self.state["counter"] += 1
        self.state["accepted_orders"] += 1
        order = result.get("order", result) if isinstance(result, dict) else {}
        log(f"order accepted {label} tag={payload['client_order_id']} "
            f"status={order.get('status')} filled_qty={order.get('filled_qty')}")
        save_state(self.state)
        return True

    def sell_position(self, pos: dict, reason: str) -> bool:
        return self.send({
            "symbol": pos["symbol"],
            "asset_class": "stock",
            "side": "sell",
            "qty": pos["qty_raw"],  # exact held qty, every decimal
            "type": "market",
            "time_in_force": "gtc",
            "position_effect": "close",
        }, f"sell {pos['symbol']} ({reason})")

    def flatten(self, positions: list[dict], reason: str) -> None:
        for pos in positions:
            if pos["asset_class"] == "stock" and pos["qty"] > 0:
                self.sell_position(pos, reason)

    def cycle(self, now: datetime) -> None:
        state = self.state
        account = parse_account(self.venue.get("/v1/account"))
        equity = account["equity"]
        if equity is None or equity <= 0:
            log("account equity unreadable; skipping cycle")
            return
        positions = parse_positions(self.venue.get("/v1/positions"))
        if state["start_equity"] is None:
            state["start_equity"] = equity
            state["peak_equity"] = equity
            log(f"start equity recorded {equity:.2f}")
        state["peak_equity"] = max(state["peak_equity"] or equity, equity)
        save_state(state)
        log(f"cycle equity={equity:.2f} positions={len(positions)} "
            f"accepted={state['accepted_orders']} locked={state['locked']}")

        if not in_session(now):
            log("outside session; no orders")
            return

        # --- risk guards / flatten paths first
        drawdown = 1 - equity / state["peak_equity"] if state["peak_equity"] else 0.0
        gain = equity / state["start_equity"] - 1 if state["start_equity"] else 0.0
        if not state["locked"] and drawdown > DRAWDOWN_LIMIT:
            state["locked"], state["lock_reason"] = True, f"drawdown {drawdown:.2%}"
        elif not state["locked"] and gain >= PROFIT_LOCK:
            state["locked"], state["lock_reason"] = True, f"profit lock {gain:.2%}"
        final_flatten = now.date() == FINAL_DAY and now.time() >= FLATTEN_FROM
        if final_flatten and not state["locked"]:
            state["locked"], state["lock_reason"] = True, "final session flatten"
        if state["locked"]:
            save_state(state)
            if positions:
                log(f"locked ({state['lock_reason']}); flattening")
                self.flatten(positions, state["lock_reason"])
            return

        # --- per-name stops (need both entry and a mark/feed price)
        feed = load_feed()
        held = {p["symbol"]: p for p in positions}
        for pos in list(positions):
            price = pos["mark"]
            if price is None and feed.get(pos["symbol"]):
                price = feed[pos["symbol"]][-1]
            if pos["avg_entry"] and price and price < pos["avg_entry"] * (1 - NAME_STOP):
                log(f"name stop {pos['symbol']} entry={pos['avg_entry']} price={price}")
                if self.sell_position(pos, "name stop"):
                    if pos["symbol"] not in state["stopped"]:
                        state["stopped"].append(pos["symbol"])
                    held.pop(pos["symbol"], None)
                    save_state(state)

        # --- entries
        allowed, why = buys_allowed(now, state["accepted_orders"])
        if not allowed:
            log(f"no buys: {why}")
            return
        try:
            supported = parse_instruments(
                self.venue.get("/v1/instruments?asset_class=stock"))
        except Exception as exc:
            log(f"instruments fetch failed, assuming universe: {exc}")
            supported = set()
        plan = build_plan(feed, supported or None)
        log(f"plan gross={plan['gross']:.0%} feed_ok={plan['feed_ok']} "
            f"names={sorted(plan['weights'])}")
        compressed = remaining_sessions(now) <= 2
        for symbol, weight in sorted(plan["weights"].items()):
            if symbol in state["stopped"]:
                continue
            info = plan["info"].get(symbol)
            price = info["price"] if info else None
            if not price:
                log(f"skip {symbol}: no fresh reference price")
                continue
            stage = state["tranches"].get(symbol, {"stage": 0})
            if stage["stage"] >= TRANCHES:
                continue
            if stage.get("cooldown_until", 0) > time.time():
                continue
            if stage["stage"] == 1 and not compressed:
                # second tranche waits for a later session than the first
                if stage.get("last_date") == now.date().isoformat():
                    continue
            if stage["stage"] == 1 and compressed:
                if time.time() - stage.get("last_ts", 0) < 3600:
                    continue
            target = equity * plan["gross"] * weight
            held_value = held[symbol]["qty"] * price if symbol in held else 0.0
            notional = min(target / TRANCHES, target - held_value,
                           equity * ORDER_EQUITY_CAP)
            if notional < MIN_NOTIONAL:
                continue
            qty = notional / price
            ok = self.send({
                "symbol": symbol,
                "asset_class": "stock",
                "side": "buy",
                "qty": fmt_qty(qty),
                "type": "market",
                "time_in_force": "gtc",
                "position_effect": "open",
            }, f"buy {symbol} tranche {stage['stage'] + 1} notional~{notional:.2f}")
            if ok:
                state["tranches"][symbol] = {
                    "stage": stage["stage"] + 1,
                    "last_date": now.date().isoformat(),
                    "last_ts": time.time(),
                    "cooldown_until": 0,
                }
            else:
                stage["cooldown_until"] = time.time() + 600
                state["tranches"][symbol] = stage
            save_state(state)


# ---------------------------------------------------------------- modes

def dry_run(commit8: str) -> int:
    feed = load_feed()
    plan = build_plan(feed, None)
    equity = 100000.0
    print("DRY RUN - no orders will be sent")
    print(f"assumed equity {equity:.2f} (simulated; live reads /v1/account)")
    print(f"gross target {plan['gross']:.0%} of equity, rest cash; "
          f"feed_ok={plan['feed_ok']}")
    n = 0
    for symbol, weight in sorted(plan["weights"].items(),
                                 key=lambda kv: -kv[1]):
        info = plan["info"].get(symbol)
        target = equity * plan["gross"] * weight
        tranche = target / TRANCHES
        if info:
            qty = fmt_qty(tranche / info["price"])
            detail = (f"ref {info['price']:.2f} mom63 {info['mom63']:+.1%} "
                      f"vol {info['vol']:.2%} eligible={info['eligible']}")
        else:
            qty, detail = "?", "no fresh price; live bot would skip"
        n += 1
        print(f"{symbol:6s} weight {weight:5.1%} target {target:9.2f} "
              f"tranche {tranche:9.2f} qty {qty:>10s} "
              f"tag mf1.{commit8}.{n}  {detail}")
    print(f"planned buy orders: {len(plan['weights']) * TRANCHES} "
          f"({len(plan['weights'])} names x {TRANCHES} tranches), "
          f"plus flatten sells on {FINAL_DAY} from {FLATTEN_FROM}Z")
    print(f"guards: drawdown>{DRAWDOWN_LIMIT:.1%} flatten+lock, "
          f"gain>={PROFIT_LOCK:.1%} flatten+lock, name stop {NAME_STOP:.0%}")
    return 0


def self_test() -> int:
    # session logic
    assert in_session(datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc))
    assert not in_session(datetime(2026, 12, 24, 18, 30, tzinfo=timezone.utc))
    assert in_session(datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc))
    assert not in_session(datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc))
    assert remaining_sessions(datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc)) == 5
    assert remaining_sessions(datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)) == 1
    ok, _ = buys_allowed(datetime(2026, 12, 30, 17, 0, tzinfo=timezone.utc), 0)
    assert not ok  # final afternoon
    ok, _ = buys_allowed(datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc), 20)
    assert not ok  # final day, gate covered
    ok, _ = buys_allowed(datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc), 0)
    assert ok
    # weights cap
    w = capped_weights({"A": 100.0, "B": 1.0, "C": 1.0, "D": 1.0, "E": 1.0, "F": 1.0})
    assert abs(sum(w.values()) - 1) < 1e-9 and w["A"] <= 1.3 / 6 + 1e-9, w
    w = capped_weights({s: (100.0 if s == "A" else 1.0)
                        for s in "ABCDEFGHIJ"})
    assert abs(sum(w.values()) - 1) < 1e-9 and w["A"] <= 0.16 + 1e-9, w
    # plan from synthetic feed: rising series -> eligible, gross in range
    feed = {s: [100 * (1.001 ** i) for i in range(90)] for s in UNIVERSE}
    plan = build_plan(feed, set(UNIVERSE))
    assert plan["feed_ok"] and 0.20 <= plan["gross"] <= 0.33, plan["gross"]
    assert len(plan["weights"]) >= 5
    assert abs(sum(plan["weights"].values()) - 1) < 1e-9
    # feed failure fallback
    plan = build_plan({}, None)
    assert not plan["feed_ok"] and len(plan["weights"]) == len(UNIVERSE)
    # defensive parsing
    pos = parse_positions({"items": [{"symbol": "spy", "qty": "1.500000",
                                      "avg_entry_price": "600"}]})
    assert pos[0]["symbol"] == "SPY" and pos[0]["qty_raw"] == "1.500000"
    assert parse_account({"account": {"equity": "100000"}})["equity"] == 100000
    assert parse_instruments({"instruments": [{"symbol": "SPY"}]}) == {"SPY"}
    # qty formatting + tag shape
    assert fmt_qty(1.500000) == "1.5" and fmt_qty(0.000001) == "0.000001"
    assert COMMIT8_RE.match("0123abcd") and not COMMIT8_RE.match("xyz")
    print("self-test: all checks passed")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan; send nothing")
    parser.add_argument("--once", action="store_true", help="one live cycle")
    parser.add_argument("--self-test", action="store_true",
                        help="offline unit checks")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if args.dry_run:
        if commit8 and not COMMIT8_RE.match(commit8):
            print("RACE_COMMIT8 is set but not 8 hex chars; refusing")
            return 2
        return dry_run(commit8 or "00000000")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        print("CT_API_KEY is required for live mode (or use --dry-run)")
        return 2
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be the first 8 hex chars of the submitted "
              "commit; refusing live mode")
        return 2
    base = os.environ.get("PREDICTED_API_URL") or "https://api.predicted.gg"
    state = fresh_state()
    state.update(load_state())
    bot = Bot(Venue(api_key, base), commit8, state)
    log(f"bot starting base={base} commit8={commit8} once={args.once}")
    while True:
        now = datetime.now(timezone.utc)
        try:
            bot.cycle(now)
        except Exception as exc:  # never crash the loop on one bad cycle
            log(f"cycle error: {type(exc).__name__}: {exc}")
        if args.once:
            return 0
        time.sleep(60 if in_session(now) else 300)


if __name__ == "__main__":
    sys.exit(main())

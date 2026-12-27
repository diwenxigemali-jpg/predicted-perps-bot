"""Single-agent predicted.gg paper strategy. No external dependencies."""
import sys
import json
import logging
import math
import os
import re
import shutil
import statistics
import threading
import time
from datetime import datetime
from decimal import Decimal as D
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent
API = "https://predicted.gg/v1"
ACCOUNT, POSITIONS, INSTRUMENTS, ORDERS = "/account", "/positions", "/instruments", "/orders"
STOP = threading.Event()
log = logging.info


class GuardError(ValueError):
    """Safe diagnostic with no request headers or credentials."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # Never forward authorization to a different origin.


def fetch(url, params=None, key=None, body=None):
    if params:
        url += "?" + urlencode(params)
    headers = {"Accept": "application/json", "User-Agent": "diwen-paper/1.0"}
    if key:
        headers["Authorization"] = "Bearer " + key
    data = None
    if body is not None:
        if not key or url != API + ORDERS:
            raise ValueError("invalid write destination")
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    request = Request(url, data, headers)
    for attempt in range(3):
        delay = 2 ** attempt
        try:
            with build_opener(NoRedirect).open(request, timeout=10) as resp:
                return json.load(resp)
        except HTTPError as err:
            if body is not None or err.code not in (408, 429, 500, 502, 503, 504) or attempt == 2:
                raise
            delay = max(delay, int(err.headers.get("Retry-After") or 0))
        except (OSError, HTTPException, json.JSONDecodeError):
            if body is not None or attempt == 2:
                raise
        logging.warning("GET retry in %ss", delay)
        if STOP.wait(delay):
            raise InterruptedError("shutdown")


def stamp(iso):
    return datetime.fromisoformat(iso).timestamp()


def decimal(x):
    n = D(str(x))
    if not n.is_finite():
        raise GuardError("non-finite number")
    return n


def size(instrument, maximum):
    step = decimal(instrument["qty_increment"])
    minimum = decimal(instrument["min_qty"])
    if step <= 0 or minimum <= 0:
        raise GuardError("invalid lot")
    qty = decimal(maximum) // step * step
    return qty if qty >= minimum else D(0)


def available(i):
    return (i.get("asset_class") == ASSET and i.get("instrument_type") == KIND
            and i.get("venue") == VENUE and i.get("status") == "active"
            and i.get("tradable") is True and not i.get("close_only")
            and decimal(i["multiplier"]) == 1)


HANDLE = "diwen-perps"
AGENT = "agt_ffgrmlhriqk6kldioyqgsd5jpu"
END = stamp("2027-01-03T07:48:00+08:00")
ASSET, KIND, VENUE = "crypto", "perp", "HYPERLIQUID"
INTERVAL, COOLDOWN = 60, 2 * 3600
CHART = "https://futures.kraken.com/api/charts/v1/trade/{}/15m"
SYMBOLS = {"BTC-PERP.HYPERLIQUID": "PF_XBTUSD", "ETH-PERP.HYPERLIQUID": "PF_ETHUSD"}
STOP_LOSS = D("0.015")
TAKE = D("0.03")


def signal_data(pair, demo):
    if demo:
        direction = 1 if pair == "PF_XBTUSD" else -1
        base = 50000 if direction == 1 else 1600
        prices = [base * (1 + direction * i * .0007 + .002 * math.sin(i)) for i in range(120)]
        mark = prices[-1]
    else:
        candles = fetch(CHART.format(pair))["candles"]
        now = time.time()
        closed = [c for c in candles if c["time"] / 1000 + 900 <= now][-120:]
        if (len(closed) < 120 or now - closed[-1]["time"] / 1000 > 1860
                or any(b["time"] - a["time"] != 900000 for a, b in zip(closed, closed[1:]))):
            raise GuardError("stale or incomplete candles")
        prices = [float(c["close"]) for c in closed]
        mark = float(candles[-1]["close"])
    if not all(math.isfinite(x) and x > 0 for x in prices + [mark]):
        raise GuardError("invalid prices")

    def ema(span):
        value = prices[0]
        for x in prices[1:]:
            value += 2 / (span + 1) * (x - value)
        return value

    gap = ema(12) / ema(36) - 1
    sigma = statistics.stdev(math.log(b / a) for a, b in zip(prices[-97:-1], prices[-96:]))
    daily = max(.005, sigma * math.sqrt(96))
    direction = 1 if gap > .001 else -1 if gap < -.001 else 0
    log("%s EMA gap=%.3f%% daily vol=%.2f%% direction=%+d", pair, gap*100, daily*100, direction)
    return direction, decimal(daily), decimal(mark)


def target(equity, vol, dd, gross):
    if dd >= D(".05"):
        return D(0)
    factor = D(".5") if dd >= D(".03") else D(1)
    # Budget 15bp of daily equity volatility per leg, allow 50bp extra stop slippage.
    cap = min(D(".09"), D(".0015") / vol, D(".005") / (STOP_LOSS + D(".005")))
    return max(D(0), min(equity * factor * cap, equity * factor * D(".18") - gross))


def strategy(bot):
    gross = D(0)
    halves = bot.state["halves"]
    for symbol in list(halves):
        if symbol not in bot.positions or bot.dd < D(".03"):
            del halves[symbol]
    reduced = False
    for symbol, p in bot.positions.items():
        if symbol not in SYMBOLS:
            raise GuardError("unexpected perpetual")
        qty, entry = decimal(p["qty"]), decimal(p["avg_cost"])
        mark = decimal(p.get("mark_price", entry))
        gross += abs(qty) * mark
        pnl = (mark / entry - 1) * (1 if qty > 0 else -1)
        age = bot.now - stamp(p["opened_at"]) if p.get("opened_at") else math.inf
        reason = None
        if bot.dd >= D(".05") or gross > bot.equity * D(".20"):
            reason = "risk brake"
        elif pnl <= -STOP_LOSS or pnl >= TAKE or age >= 12 * 3600:
            reason = "stop/target/timeout"
        elif not p.get("marked_at") or bot.now - stamp(p["marked_at"]) > 300:
            reason = "missing/stale mark"
        if reason:
            bot.close(p, reason)
            reduced = True
        elif bot.dd >= D(".03"):
            if symbol not in halves:
                halves[symbol] = str(abs(qty) / 2)
                bot.save()
            remaining = decimal(halves[symbol])
            if abs(qty) > remaining:
                # Retain at most half, even when the quantity is an odd number of lots.
                info = bot.get(INSTRUMENTS + "/" + symbol)
                keep = size(info, remaining)
                cut = abs(qty) - keep
                bot.close(p, "drawdown half", cut if cut >= decimal(info["min_qty"]) else None)
                reduced = True
    if reduced or bot.dd >= D(".05"):
        log("risk/exit cycle, no entries")
        return
    instruments = {}
    if not bot.dry and bot.can_open and len(bot.positions) < len(SYMBOLS):
        rows = bot.get(INSTRUMENTS, asset_class=ASSET, instrument_type=KIND,
                       venue=VENUE, limit=500)["items"]
        instruments = {i["symbol"]: i for i in rows if available(i)}
    for symbol, pair in SYMBOLS.items():
        direction, vol, price = signal_data(pair, bot.demo)
        if symbol in bot.positions:
            p = bot.positions[symbol]
            if decimal(p["qty"]) * direction < 0:
                bot.close(p, "EMA reversal")
            else:
                log("HOLD %s", symbol)
            continue
        info = (dict(min_qty=".0001", qty_increment=".0001", shortable=True)
                if bot.dry else instruments.get(symbol))
        if (not direction or not info or not bot.can_open
                or (direction < 0 and not info.get("shortable"))
                or bot.state["cooldown"].get(symbol, 0) > bot.now):
            log("SKIP %s signal, cooldown or eligibility", symbol)
            continue
        budget = target(bot.equity, vol, bot.dd, gross)
        qty = size(info, budget / price)
        if not qty:
            log("SKIP %s no capacity", symbol)
            continue
        if bot.order(symbol, "buy" if direction > 0 else "sell", qty, "open", "EMA"):
            gross += qty * price
            if bot.dd >= D(".03"):
                bot.state["halves"][symbol] = str(qty)
                bot.save()


if __name__ == "__main__":
    if (Path("/bot/PREDICTED.json").is_file() and Path("/output").is_dir()
            and "--loop" not in sys.argv):
        shutil.copyfile("/bot/PREDICTED.json", "/output/PREDICTED.json")
    else:
        from runtime import launch
        sys.exit(launch(sys.modules[__name__]))


#!/usr/bin/env python3
"""Breadth-gated momentum rotation for hourly Solana bars (bars-replay).

Cash is the default state. Exposure is earned only when market breadth and
volatility-adjusted momentum agree across the seven-asset universe; positions
are sized by inverse volatility, rebalanced stickily to control fees, and cut
by trailing stops plus a portfolio drawdown brake. Fully deterministic: no
randomness, no wall clock, no network, stdlib only.

Wire protocol (line-delimited JSON on stdin/stdout):
  in : {"type": "hello", ...}                 session metadata, no reply
  in : {"type": "batch", "bars": [bar, ...]}  one batch of hourly bars
  out: {"type": "orders", "orders": [...]}    one reply per batch
The parser tolerates field-name variants for bars, balances and positions,
and each order carries the common alias fields with identical values.
"""

import json
import math
import sys

DEFAULT_ASSETS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
START_CASH = 10000.0
FEE_RATE = 0.0015          # assumed fill cost, used only for internal sizing
MIN_ORDER = 260.0          # ignore dust rebalances; fees would eat them
MAX_SYMBOL_WEIGHT = 0.50
MAX_EXPOSURE = 0.90
REVIEW_EVERY = 6           # hours between scheduled allocation reviews
WARMUP = 4                 # bars needed before the first allocation


def pick(obj, names, default=None):
    """Return the first present, non-null field among alias names."""
    if not isinstance(obj, dict):
        return default
    for name in names:
        if name in obj and obj[name] is not None:
            return obj[name]
    return default


def as_float(value, default=None):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def bar_symbol(bar):
    raw = pick(bar, ("symbol", "asset", "ticker", "pair", "mint_symbol", "name"))
    if raw is None:
        return None
    sym = str(raw).strip().upper()
    for suffix in ("/USDC", "-USDC", "_USDC", "USDC", "/USD", "-USD"):
        if sym.endswith(suffix) and len(sym) > len(suffix):
            sym = sym[: -len(suffix)]
            break
    return sym or None


def bar_close(bar):
    for name in ("close", "c", "price", "close_price", "last", "value"):
        val = as_float(pick(bar, (name,)))
        if val is not None and val > 0:
            return val
    return None


def bar_time(bar):
    raw = pick(bar, ("timestamp", "ts", "open_time", "bar_time", "time",
                     "start", "hour", "index", "seq", "t"))
    return None if raw is None else str(raw)


def extract_bars(msg):
    """Pull the bar list out of a batch/hello message, whatever its shape."""
    for name in ("bars", "bar", "candles", "data", "events", "prices", "assets"):
        val = msg.get(name)
        if isinstance(val, list) and val and isinstance(val[0], dict):
            return val
        if isinstance(val, dict) and val:
            out = []
            for sym, payload in val.items():
                if isinstance(payload, dict):
                    merged = dict(payload)
                    merged.setdefault("symbol", sym)
                    out.append(merged)
                else:
                    price = as_float(payload)
                    if price:
                        out.append({"symbol": sym, "close": price})
            if out:
                return out
    if bar_symbol(msg) and bar_close(msg):
        return [msg]
    return []


def log_return(closes, hours):
    if len(closes) <= hours or closes[-1 - hours] <= 0:
        return None
    return math.log(closes[-1] / closes[-1 - hours])


def realised_vol(closes, window=12):
    rets = []
    tail = closes[-(window + 1):]
    for prev, cur in zip(tail, tail[1:]):
        if prev > 0 and cur > 0:
            rets.append(math.log(cur / prev))
    if len(rets) < 2:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def ema(closes, span=12):
    alpha = 2.0 / (min(span, len(closes)) + 1.0)
    value = closes[0]
    for price in closes[1:]:
        value += alpha * (price - value)
    return value


class Bot:
    def __init__(self):
        self.assets = list(DEFAULT_ASSETS)
        self.closes = {sym: [] for sym in self.assets}
        self.last_price = {}
        self.cash = START_CASH
        self.holdings = {}        # symbol -> estimated USDC value held
        self.entry_price = {}
        self.peak_price = {}
        self.cooldown_until = {}  # symbol -> hour index
        self.hour = 0
        self.seen_times = []
        self.bars_seen = 0
        self.trades = 0
        self.last_review_hour = -REVIEW_EVERY
        self.last_targets = {}
        self.equity_peak = START_CASH
        self.brake_until = -1
        self.total_hours = 72
        self.finished = False

    # -- state ingestion -------------------------------------------------
    def on_hello(self, msg):
        raw_assets = pick(msg, ("assets", "symbols", "universe", "tickers"))
        if isinstance(raw_assets, list) and raw_assets:
            names = []
            for item in raw_assets:
                sym = bar_symbol(item) if isinstance(item, dict) else str(item).upper()
                if sym and sym not in names:
                    names.append(sym)
            if names:
                self.assets = names
                for sym in names:
                    self.closes.setdefault(sym, [])
        cash = as_float(pick(msg, ("starting_cash", "start_cash", "cash",
                                   "balance", "starting_balance", "capital")))
        if cash and cash > 0:
            self.cash = cash
            self.equity_peak = cash
        total = as_float(pick(msg, ("total_hours", "hours", "horizon_hours",
                                    "window_hours", "bars_total", "steps")))
        if total and total >= 24:
            self.total_hours = int(total)
        self.absorb_positions(msg)

    def absorb_positions(self, msg):
        """Adopt authoritative cash/positions when the harness reports them."""
        cash = as_float(pick(msg, ("cash", "cash_usdc", "usdc", "balance")))
        if cash is not None and cash >= 0 and self.trades == 0:
            self.cash = cash
        pos = pick(msg, ("positions", "holdings", "portfolio"))
        if isinstance(pos, dict) and pos:
            fresh = {}
            for sym, payload in pos.items():
                sym = str(sym).upper()
                if isinstance(payload, dict):
                    value = as_float(pick(payload, ("value", "value_usdc",
                                                    "notional", "amount_usdc")))
                    qty = as_float(pick(payload, ("quantity", "qty", "amount",
                                                  "units")))
                    if value is None and qty and sym in self.last_price:
                        value = qty * self.last_price[sym]
                else:
                    value = as_float(payload)
                if value and value > 1.0:
                    fresh[sym] = value
            if fresh:
                self.holdings = fresh

    def on_batch(self, msg):
        bars = extract_bars(msg)
        new_times = []
        for bar in bars:
            sym = bar_symbol(bar)
            close = bar_close(bar)
            if sym is None or close is None:
                continue
            if sym not in self.closes:
                self.closes[sym] = []
                if sym not in self.assets:
                    self.assets.append(sym)
            stamp = bar_time(bar)
            # Skip a re-sent bar for the same symbol and timestamp.
            if stamp is not None and getattr(self, "_last_stamp", {}).get(sym) == stamp:
                self.closes[sym][-1] = close
            else:
                self.closes[sym].append(close)
                if stamp is not None:
                    if not hasattr(self, "_last_stamp"):
                        self._last_stamp = {}
                    self._last_stamp[sym] = stamp
            prev = self.last_price.get(sym)
            if prev and prev > 0 and sym in self.holdings:
                # Mark the estimated position value with the new bar close.
                self.holdings[sym] *= close / prev
            self.last_price[sym] = close
            self.bars_seen += 1
            if (stamp is not None and stamp not in self.seen_times
                    and stamp not in new_times):
                new_times.append(stamp)
        for stamp in new_times:
            self.seen_times.append(stamp)
        if self.seen_times:
            self.hour = len(self.seen_times)
        elif self.assets:
            self.hour = max(1, self.bars_seen // max(1, len(self.assets)))
        self.absorb_positions(msg)
        self.mark_to_market()
        return self.decide(msg)

    def mark_to_market(self):
        equity = self.equity()
        if equity > self.equity_peak:
            self.equity_peak = equity

    def equity(self):
        return max(self.cash + sum(self.holdings.values()), 1.0)

    # -- signal ----------------------------------------------------------
    def scores(self):
        """Volatility-adjusted momentum score per asset with enough history."""
        out = {}
        for sym in self.assets:
            closes = self.closes.get(sym, [])
            if len(closes) < WARMUP:
                continue
            vol = realised_vol(closes)
            parts = []
            for hours, weight in ((3, 0.30), (6, 0.45), (12, 0.25)):
                ret = log_return(closes, min(hours, len(closes) - 1))
                if ret is not None:
                    parts.append((ret, weight))
            if not parts:
                continue
            wsum = sum(w for _, w in parts)
            momentum = sum(r * w for r, w in parts) / wsum
            trend = closes[-1] / ema(closes) - 1.0
            score = momentum / (vol + 0.004) + 6.0 * trend
            # Washout rebound bonus: deep 12h fall, last 2h turning up.
            drop = log_return(closes, min(12, len(closes) - 1)) or 0.0
            bounce = log_return(closes, min(2, len(closes) - 1)) or 0.0
            if drop < -0.07 and bounce > 0.012:
                score += min(0.9, bounce * 18.0)
            out[sym] = {
                "score": score,
                "vol": vol,
                "trend": trend,
                "ret6": log_return(closes, min(6, len(closes) - 1)) or 0.0,
                "above_ema": closes[-1] > ema(closes),
            }
        return out

    def target_weights(self, table):
        """Breadth-gated top-2/3 allocation, inverse-vol sized, cash default."""
        if not table:
            return {}
        ranked = sorted(table.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
        breadth = sum(1 for v in table.values()
                      if v["above_ema"] and v["ret6"] > 0) / len(table)
        median_score = sorted(v["score"] for v in table.values())[len(table) // 2]
        if breadth < 0.34 or median_score <= -0.15:
            return {}
        slots = 3 if breadth >= 0.68 else 2
        exposure = min(MAX_EXPOSURE, 0.42 + 0.62 * breadth)
        if self.hour < self.brake_until:
            exposure *= 0.45
        picks = [(sym, v) for sym, v in ranked[:slots]
                 if v["score"] > 0.05 and v["trend"] > -0.012
                 and self.hour >= self.cooldown_until.get(sym, 0)]
        if not picks:
            return {}
        # Hysteresis: a held name keeps its seat unless a challenger beats
        # it by a wide score margin; rotation fees need a real reason.
        pick_syms = {sym for sym, _ in picks}
        for sym in sorted(self.holdings):
            info = table.get(sym)
            if sym in pick_syms or info is None or info["score"] <= 0:
                continue
            weakest = min(picks, key=lambda kv: kv[1]["score"])
            if weakest[1]["score"] - info["score"] < 0.45:
                picks.remove(weakest)
                picks.append((sym, info))
                pick_syms.discard(weakest[0])
                pick_syms.add(sym)
        inv = {sym: 1.0 / (v["vol"] + 0.004) for sym, v in picks}
        total_inv = sum(inv.values())
        weights = {}
        for sym, _ in picks:
            weights[sym] = min(MAX_SYMBOL_WEIGHT,
                               max(0.12, exposure * inv[sym] / total_inv))
        scale = min(1.0, MAX_EXPOSURE / max(sum(weights.values()), 1e-9))
        return {sym: w * scale for sym, w in weights.items()}

    # -- order construction ----------------------------------------------
    def make_order(self, sym, side, quote):
        price = self.last_price.get(sym, 0.0)
        quote = round(float(quote), 2)
        order = {
            "symbol": sym,
            "asset": sym,
            "side": side,
            "action": side,
            "quote_amount": quote,
            "amount_usdc": quote,
            "amount": quote,
        }
        if price > 0:
            order["quantity"] = round(quote / price, 8)
        return order

    def apply_order(self, sym, side, quote):
        price = self.last_price.get(sym, 0.0)
        if side == "buy":
            spend = min(quote, max(self.cash, 0.0))
            if spend <= 0:
                return False
            self.cash -= spend
            self.holdings[sym] = self.holdings.get(sym, 0.0) + spend * (1 - FEE_RATE)
            if sym not in self.entry_price and price > 0:
                self.entry_price[sym] = price
                self.peak_price[sym] = price
        else:
            held = self.holdings.get(sym, 0.0)
            sell = min(quote, held)
            if sell <= 0:
                return False
            self.cash += sell * (1 - FEE_RATE)
            left = held - sell
            if left < 20.0:
                self.holdings.pop(sym, None)
                self.entry_price.pop(sym, None)
                self.peak_price.pop(sym, None)
            else:
                self.holdings[sym] = left
        self.trades += 1
        return True

    def rebalance_to(self, weights, min_order=MIN_ORDER):
        equity = self.equity()
        orders = []
        symbols = sorted(set(weights) | set(self.holdings))
        # Sells first so freed cash can fund the buys in the same batch.
        deltas = {}
        for sym in symbols:
            target = weights.get(sym, 0.0) * equity
            deltas[sym] = target - self.holdings.get(sym, 0.0)
        for sym in symbols:
            if deltas[sym] < -min_order:
                quote = min(-deltas[sym], self.holdings.get(sym, 0.0))
                if quote >= min_order and self.apply_order(sym, "sell", quote):
                    orders.append(self.make_order(sym, "sell", quote))
        for sym in symbols:
            if deltas[sym] > min_order:
                quote = min(deltas[sym], max(self.cash, 0.0))
                if quote >= min_order and self.apply_order(sym, "buy", quote):
                    orders.append(self.make_order(sym, "buy", quote))
        self.last_targets = dict(weights)
        return orders

    # -- risk layer and review schedule ----------------------------------
    def stop_orders(self):
        """Trailing stop per position; a stopped name cools down for 8 hours."""
        orders = []
        for sym in sorted(list(self.holdings)):
            price = self.last_price.get(sym)
            if not price:
                continue
            self.peak_price[sym] = max(self.peak_price.get(sym, price), price)
            entry = self.entry_price.get(sym, price)
            from_peak = price / self.peak_price[sym] - 1.0
            from_entry = price / entry - 1.0 if entry > 0 else 0.0
            if from_peak <= -0.07 or from_entry <= -0.055:
                quote = self.holdings.get(sym, 0.0)
                if quote >= 40.0 and self.apply_order(sym, "sell", quote):
                    orders.append(self.make_order(sym, "sell", quote))
                    self.cooldown_until[sym] = self.hour + 8
        return orders

    def drawdown_brake(self):
        """Portfolio brake: halve exposure past -8%, flatten past -12%."""
        equity = self.equity()
        if self.equity_peak <= 0:
            return []
        drawdown = equity / self.equity_peak - 1.0
        if drawdown <= -0.12 and self.holdings:
            self.brake_until = self.hour + 12
            return self.rebalance_to({}, min_order=40.0)
        if drawdown <= -0.08 and self.hour >= self.brake_until and self.holdings:
            self.brake_until = self.hour + 8
            halved = {sym: (value / equity) * 0.5
                      for sym, value in self.holdings.items()}
            return self.rebalance_to(halved, min_order=40.0)
        return []

    def probe_order(self, table):
        """Small top-ranked probe so the 8-trade floor is met in dead tape."""
        ranked = sorted(table.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
        for sym, info in ranked:
            if self.hour < self.cooldown_until.get(sym, 0):
                continue
            if sym in self.holdings and self.holdings[sym] > 0.10 * self.equity():
                continue
            quote = min(0.09 * self.equity(), max(self.cash, 0.0))
            if quote >= 120.0 and self.apply_order(sym, "buy", quote):
                return [self.make_order(sym, "buy", quote)]
        return []

    def decide(self, msg):
        orders = []
        remaining = self.total_hours - self.hour
        # Flatten into the close: the last two hours are fee and gap risk
        # with almost no momentum left to harvest.
        if remaining <= 2 and self.hour >= WARMUP:
            if self.holdings:
                return self.rebalance_to({}, min_order=40.0)
            return []
        orders.extend(self.stop_orders())
        orders.extend(self.drawdown_brake())
        if orders:
            return orders
        review_due = (self.hour >= WARMUP
                      and self.hour - self.last_review_hour >= REVIEW_EVERY)
        # Trade-count guarantee: late in the window, review twice as often
        # and accept smaller slices until the floor is safely cleared.
        hungry = self.trades < 8 and remaining <= 30
        if hungry and self.hour >= WARMUP and self.hour - self.last_review_hour >= 2:
            review_due = True
        if not review_due:
            return orders
        self.last_review_hour = self.hour
        table = self.scores()
        weights = self.target_weights(table)
        # Stickiness: keep the standing book unless the pick set changed,
        # a weight drifted far, or a full half-day passed since rebalancing.
        same_picks = set(weights) == set(self.last_targets)
        drift = max((abs(weights.get(s, 0.0) - self.last_targets.get(s, 0.0))
                     for s in set(weights) | set(self.last_targets)),
                    default=0.0)
        stale = self.hour - getattr(self, "_last_rebalance_hour", -99) >= 24
        if same_picks and drift < 0.25 and not stale and not hungry:
            return orders
        min_order = 110.0 if hungry else MIN_ORDER
        placed = self.rebalance_to(weights, min_order=min_order)
        if placed:
            self._last_rebalance_hour = self.hour
            orders.extend(placed)
        elif hungry and table:
            orders.extend(self.probe_order(table))
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = str(pick(msg, ("type", "kind", "event"), "")).lower()
        if kind in ("hello", "init", "start", "config", "session"):
            bot.on_hello(msg)
            continue
        if kind in ("end", "done", "finish", "close", "final"):
            bot.finished = True
            continue
        orders = bot.on_batch(msg)
        reply = {"type": "orders", "orders": orders}
        seq = pick(msg, ("seq", "id", "batch_id", "index"))
        if seq is not None:
            reply["seq"] = seq
        out.write(json.dumps(reply, separators=(",", ":"), sort_keys=True) + "\n")
        out.flush()


if __name__ == "__main__":
    main()

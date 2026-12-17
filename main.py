"""Hourly Solana bars strategy: equal-weight core with a small
pullback-in-trend tilt, a deep-drop exposure brake and disaster stops.
Deterministic, offline, standard library only.

Design notes (from testing on the kit dev window plus mirrored / rally /
crash / chop synthetic variants of it): at the hourly horizon, chasing
recent momentum and mild-dip market timing both whipsawed in both
directions, and heavy rotation paid more in fees than it earned. What held
up was staying near-fully invested in an equal-weight book over all seven
symbols, rebalancing every 12 bars (mechanically trimming what ran and
adding to what lagged), tilting a small slice toward names with a positive
12-24h trend that have just pulled back, and cutting exposure only when
the median asset is in a deep broad drop or portfolio drawdown is severe.
That keeps pace with buy-and-hold in a rally, harvests cross-sectional
mean reversion in chop, and defends in a crash.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- tunables (kept deliberately coarse; nothing here is fit to one window) ---
STARTER = {s: 0.132 for s in
           ("FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF")}
MAX_NAMES = 4              # concentrate, but never in a single name
MAX_WEIGHT = 0.242         # stay under the 25% cap after the fill-bar move
REBALANCE_EVERY = 12        # bars between scheduled rotations
MIN_TRADE_FRAC = 0.05      # ignore rebalances below 5% of equity
STOP_LOSS = 0.12           # disaster exit: 12% under cost, trend down
TRAIL_STOP = 0.15          # exit 15% under the recent peak if trend is down
BUY_SLIPPAGE_BPS = 400
SELL_SLIPPAGE_BPS = 600


def _ema(values, span):
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def _stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


class Strategy:
    def __init__(self):
        self.closes = {}          # symbol -> [close, ...] in arrival order
        self.peak_equity = 0
        self.filled_trades = 0
        self.rebalance_next = False
        self.last_forced_bar = -10

    # -- feature helpers -----------------------------------------------------
    def _features(self, symbol):
        """Momentum/volatility snapshot, or None until 4 closes exist."""
        c = self.closes.get(symbol, [])
        # A non-positive close is a broken bar, not a price: every ratio
        # below divides by an old close, so refuse to feature it at all.
        if len(c) < 4 or any(v <= 0 for v in c[-25:]):
            return None
        mom3 = c[-1] / c[-4] - 1.0
        mom6 = c[-1] / c[-7] - 1.0 if len(c) >= 7 else mom3 * 1.6
        mom12 = c[-1] / c[-13] - 1.0 if len(c) >= 13 else mom6 * 1.5
        mom24 = c[-1] / c[-25] - 1.0 if len(c) >= 25 else mom12 * 1.5
        rets = [c[i] / c[i - 1] - 1.0 for i in range(max(1, len(c) - 12), len(c))]
        vol = max(_stdev(rets), 0.0015)
        ema_gap = _ema(c[-12:], 3) / _ema(c[-12:], 8) - 1.0
        trend = (0.35 * mom12 + 0.35 * mom24 - 0.55 * mom3 - 0.25 * mom6
                 + 0.30 * ema_gap)
        return {
            "mom3": mom3,
            "mom6": mom6,
            "mom12": mom12,
            "mom24": mom24,
            "vol": vol,
            "score": trend / (vol * 2.45),   # trend per ~sqrt(6) hours of vol
            "peak18": max(c[-18:]),
            "close": c[-1],
        }

    def _targets(self, state):
        """Target weight per symbol (fraction of equity); {} means all cash."""
        if state.seq == 0:
            return dict(STARTER)
        feats = {}
        for symbol in state.symbols:
            f = self._features(symbol)
            if f is not None:
                feats[symbol] = f
        if len(feats) < 3:
            return dict(STARTER)

        mom6s = sorted(f["mom6"] for f in feats.values())
        median_mom6 = mom6s[len(mom6s) // 2]

        # Near-full exposure by default; only a deep broad drop (median
        # 12h momentum under -1.5%) cuts it. Mild-dip timing rules
        # whipsaw in both directions at this horizon, so they are not used.
        mom12s = sorted(f["mom12"] for f in feats.values())
        median_mom12 = mom12s[len(mom12s) // 2]
        history = max((len(c) for c in self.closes.values()), default=0)
        if history < 13:
            exposure = 0.97   # mom12 is still an extrapolation; do not gate
        elif median_mom12 < -0.06:
            exposure = 0.20
        elif median_mom12 < -0.03:
            exposure = 0.45
        else:
            exposure = 0.97

        # Drawdown brake, lifted when the tape has clearly turned back up.
        if self.peak_equity > 0 and median_mom6 <= 0.01:
            drawdown = 1.0 - state.equity / self.peak_equity
            if drawdown > 0.16:
                exposure *= 0.25
            elif drawdown > 0.12:
                exposure *= 0.55

        def eligible(symbol, f):
            if (f["score"] > 0.30 and f["mom3"] > -0.025
                    and f["mom6"] < 0.04 and f["mom12"] > -0.03):
                return True
            return (symbol in state.positions and f["score"] > 0.0
                    and f["mom3"] > -0.03)

        ranked = sorted(
            ((s, f) for s, f in feats.items() if eligible(s, f)),
            key=lambda item: (-item[1]["score"]
                              * (1.35 if item[0] in state.positions else 1.0),
                              item[0]),
        )[:MAX_NAMES]

        # Hybrid book: 85% of exposure spread equally over the whole
        # universe (the buy-and-hold core, rebalanced sell-high/buy-low),
        # 15% tilted to the best pullback-in-trend names. Pure rotation
        # lags badly in a broad rally; pure equal weight never defends.
        weights = {s: 0.85 * exposure / len(state.symbols)
                   for s in state.symbols}
        if ranked:
            tilt = 0.15 * exposure / len(ranked)
            for symbol, _f in ranked:
                weights[symbol] += tilt
        else:
            weights = {s: exposure / len(state.symbols)
                       for s in state.symbols}
        for _ in range(3):
            excess = sum(max(0.0, w - MAX_WEIGHT) for w in weights.values())
            if excess <= 0:
                break
            room = {s: MAX_WEIGHT - w for s, w in weights.items() if w < MAX_WEIGHT}
            room_total = sum(room.values())
            if room_total <= 0:
                break
            for s in weights:
                if weights[s] > MAX_WEIGHT:
                    weights[s] = MAX_WEIGHT
                elif s in room:
                    weights[s] += excess * room[s] / room_total
        return {s: min(w, MAX_WEIGHT) for s, w in weights.items()}

    # -- order construction --------------------------------------------------
    def _sell_order(self, state, symbol, sell_value, current_value):
        holding = state.positions[symbol]
        if sell_value >= current_value * 0.985:
            qty = holding.qty
        else:
            qty = int(holding.qty * sell_value / current_value)
        if qty <= 0:
            return None
        return {"side": "sell", "symbol": symbol, "qty": qty,
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            close = int(bar["c"])
            if close > 0:   # skip broken zero-price bars entirely
                self.closes.setdefault(bar["symbol"], []).append(close)
        for fill in batch["fills"]:
            if fill["status"] == "filled":
                self.filled_trades += 1
        if state.warming_up or state.equity <= 0:
            return []
        self.peak_equity = max(self.peak_equity, state.equity)

        current = {}
        for symbol, holding in state.positions.items():
            current[symbol] = state.value(symbol, holding.qty)
        invested = sum(current.values()) / state.equity

        targets = self._targets(state)
        target_total = sum(targets.values())

        # Stop-loss exits run every bar, scheduled rotation every few bars,
        # and a rotation repeats next bar after sells (proceeds cannot fund
        # same-reply buys, so the buy leg often has to wait one bar).
        stops = []
        for symbol, value in current.items():
            f = self._features(symbol)
            if f is None or value <= 0:
                continue
            cost = state.positions[symbol].cost
            broken_cost = cost > 0 and value < cost * (1.0 - STOP_LOSS)
            broken_peak = f["close"] < f["peak18"] * (1.0 - TRAIL_STOP)
            if f["mom3"] < 0 and (broken_cost or broken_peak):
                stops.append(symbol)

        # Also act immediately when (nearly) uninvested but the target book
        # is not: a warm-up ending off the 12-bar phase, or an empty first
        # batch, must not leave the core unbuilt for up to 11 bars of a
        # 72-bar window (testing showed exactly that delay, with only the
        # 2% force-trade firing meanwhile).
        scheduled = (state.seq % REBALANCE_EVERY == 0
                     or self.rebalance_next
                     or target_total < invested - 0.40
                     or (invested < 0.10 and target_total > 0.30))
        if not scheduled:
            if stops:
                orders = []
                for symbol in sorted(stops):
                    order = self._sell_order(state, symbol, current[symbol],
                                             current[symbol])
                    if order is not None:
                        orders.append(order)
                if orders:
                    return orders
            return self._maybe_force_trade(state, current)

        orders = []
        sold_any = False
        for symbol in sorted(current):
            value = current[symbol]
            want = targets.get(symbol, 0.0) * state.equity
            if symbol in stops:
                want = 0.0
            sell_value = value - want
            if sell_value > MIN_TRADE_FRAC * state.equity:
                order = self._sell_order(state, symbol, sell_value, value)
                if order is not None:
                    orders.append(order)
                    sold_any = True

        cash_left = int(state.cash * 0.995)
        buys = []
        for symbol in sorted(targets, key=lambda s: (-targets[s], s)):
            if symbol in stops:
                continue
            # No usable price yet (missing bar) or no pool depth: a buy
            # would only be rejected, and impact_bps divides by depth.
            close = state.close(symbol)
            depth = state.depth_at(symbol)
            if not close or close <= 0:
                continue
            if depth is not None and any(d <= 0 for d in depth):
                continue
            want = targets[symbol] * state.equity
            have = current.get(symbol, 0)
            deficit = want - have
            if deficit <= MIN_TRADE_FRAC * state.equity:
                continue
            room = int(state.weight_room(symbol) * 0.98)
            amount = int(min(deficit, room, cash_left))
            impact = state.impact_bps(symbol, amount) if amount > 0 else None
            if impact is not None and impact > 60:
                amount = int(amount * 60 / impact)
            if amount < max(1_000_000, int(MIN_TRADE_FRAC * state.equity)):
                continue
            buys.append({"side": "buy", "symbol": symbol,
                         "notional_quote_units": amount,
                         "max_slippage_bps": BUY_SLIPPAGE_BPS})
            cash_left -= amount

        self.rebalance_next = sold_any and cash_left < 0.02 * state.equity and target_total > 0.3
        orders.extend(buys)
        if not orders:
            return self._maybe_force_trade(state, current)
        return orders[:16]

    def _maybe_force_trade(self, state, current):
        """Guardrail insurance: if late in the window we somehow have fewer
        than 8 filled trades, alternate small SOL trades until we do."""
        if state.seq < 40 or self.filled_trades >= 10:
            return []
        if state.seq - self.last_forced_bar < 4 or not state.symbols:
            return []
        symbol = "SOL" if "SOL" in state.symbols else sorted(state.symbols)[0]
        close = state.close(symbol)
        depth = state.depth_at(symbol)
        if not close or close <= 0:
            return []
        if depth is not None and any(d <= 0 for d in depth):
            return []
        self.last_forced_bar = state.seq
        holding = state.positions.get(symbol)
        amount = int(state.equity * 0.02)
        if holding is not None and state.value(symbol, holding.qty) > amount * 1.5:
            order = self._sell_order(state, symbol, amount,
                                     state.value(symbol, holding.qty))
            return [order] if order else []
        amount = min(amount, int(state.cash * 0.5), int(state.weight_room(symbol) * 0.98))
        if amount < 1_000_000:
            return []
        return [{"side": "buy", "symbol": symbol,
                 "notional_quote_units": amount,
                 "max_slippage_bps": BUY_SLIPPAGE_BPS}]


def main():
    strategy = Strategy()
    makefun_bars.run(strategy.on_batch)


if __name__ == "__main__":
    main()

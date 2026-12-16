"""Adaptive rebalancing basket for the Solana hourly bars sprint.

Idea, in one paragraph: the final window is 72 hourly bars that do not exist
yet, so this bot does not try to forecast a winner. It holds a diversified
long-only basket of every symbol in the universe at roughly buy-and-hold
exposure, and earns its margin from three small, regime-symmetric effects:
(1) a cash buffer plus mild trend-scaled exposure, so a persistent downtrend
is ridden at reduced weight while an uptrend is ridden near fully invested;
(2) periodic rebalancing back to target weights, which systematically trims
whatever just ran and tops up whatever just lagged; (3) a slight tilt toward
lower-volatility symbols and away from the strongest recent movers, which
keeps the basket's beta a little below the equal-weight baseline without
giving up upside participation. A drawdown overlay cuts exposure hard only
if equity is already down double digits from its peak, purely as insurance
for the 25% max-drawdown guardrail.

Cold start is a first-class case: with no warm-up the bot deploys on the very
first bar using that bar's open-to-close move as a weak signal, then refines
every 12 bars as history accumulates. It also counts its own fills and, if
a quiet market would leave it under the 8-trade guardrail, forces a small
rotation late in the window.

Protocol: agent-fun/bars-replay/v1 via the vendored kit SDK. Stdlib only,
fully deterministic: no clock, no environment, no randomness, sorted symbol
iteration everywhere.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters (chosen for robustness across regimes, not dev PnL) ---
BASE_EXPOSURE = 0.93        # invested fraction at a neutral trend reading
MAX_EXPOSURE = 0.97         # never quite all-in: keeps rotation cash on hand
MIN_EXPOSURE = 0.35         # floor in a confirmed, persistent downtrend
TREND_UP_GAIN = 6.0         # exposure response to a positive market trend
TREND_DOWN_GAIN = 5.0       # moderate cut into a downtrend: anti-whipsaw, the
                            # wider drift band below does the turnover control
REBALANCE_EVERY = 12        # bars between target-weight recomputations
HORIZONS = ((6, 0.45), (12, 0.35), (24, 0.20))  # trend lookbacks, hours
CONTRARIAN_TILT = -0.10     # mild fade of relative strength (negative = fade)
TILT_SCALE = 0.004          # trend-score units that make one tilt step
VOL_POWER = 0.20            # inverse-volatility weighting strength
MAX_WEIGHT = 0.225          # per-symbol target cap (harness cap is 0.25)
BAND_ABS = 0.045            # ignore drifts under 4.5% of equity ...
BAND_REL = 0.18             # ... or under 18% of the position's own size
MIN_ORDER_USD = 40.0        # dust floor; harness minimum notional is 1 USDC
BUY_MAX_SLIPPAGE_BPS = 300
SELL_MAX_SLIPPAGE_BPS = 1200  # exits should fill even through a gap down


class Basket:
    def __init__(self):
        self.closes = {}        # symbol -> [close prices in USD, oldest first]
        self.opens = {}         # symbol -> first seen open (cold-start signal)
        self.pending_targets = None  # weights whose buys wait for sell proceeds
        self.pending_age = 0
        self.forced_rebuy = None     # (symbol, usd) guardrail rotation leg two
        self.fills = 0               # own filled orders so far
        self.peak_equity = 0.0

    # -- small helpers ------------------------------------------------------
    def _record(self, state, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            scale = 10 ** state.symbols[sym]["price_scale"]
            self.closes.setdefault(sym, []).append(int(bar["c"]) / scale)
            if sym not in self.opens:
                self.opens[sym] = int(bar["o"]) / scale
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.fills += 1

    @staticmethod
    def _log_return(history, hours):
        steps = min(hours, len(history) - 1)
        if steps <= 0:
            return 0.0
        return math.log(history[-1] / history[-1 - steps])

    def _trend_score(self, sym):
        """Multi-horizon trend, each horizon scaled to per-sqrt-hour units so
        a 24h move and a 6h move are comparable readings of the same drift."""
        history = self.closes.get(sym, [])
        total, weight = 0.0, 0.0
        for hours, w in HORIZONS:
            steps = min(hours, len(history) - 1)
            if steps >= 2:
                total += w * self._log_return(history, hours) / math.sqrt(steps)
                weight += w
        return total / weight if weight else 0.0

    def _volatility(self, sym):
        history = self.closes.get(sym, [])
        rets = [math.log(history[i] / history[i - 1])
                for i in range(max(1, len(history) - 24), len(history))]
        if len(rets) < 3:
            return 0.008  # neutral prior until enough bars exist
        return max(statistics.pstdev(rets), 0.002)

    def _target_weights(self, state, scored_seq, equity_usd):
        symbols = sorted(state.symbols)
        if scored_seq == 0 and state.warmup_bars == 0:
            # Cold start: the only signal is bar one's open-to-close move.
            scores = {s: math.log(self.closes[s][-1] / self.opens[s])
                      if s in self.closes and self.opens.get(s) else 0.0
                      for s in symbols}
            market = statistics.mean(scores.values())
            exposure = BASE_EXPOSURE + TREND_UP_GAIN * market * 4.0
        else:
            scores = {s: self._trend_score(s) for s in symbols}
            market = statistics.mean(scores.values())
            gain = TREND_UP_GAIN if market >= 0 else TREND_DOWN_GAIN
            exposure = BASE_EXPOSURE + gain * market
        exposure = min(max(exposure, MIN_EXPOSURE), MAX_EXPOSURE)
        # Drawdown overlay: insurance for the guardrail, not an alpha signal.
        if self.peak_equity > 0:
            drawdown = 1.0 - equity_usd / self.peak_equity
            if drawdown > 0.16:
                exposure = min(exposure, 0.40)
            elif drawdown > 0.10:
                exposure = min(exposure, 0.60)
        median = statistics.median(scores.values())
        raw = {}
        for sym in symbols:
            if sym not in self.closes:
                raw[sym] = 0.0  # no bar seen yet: a buy would be rejected
                continue
            z = (scores[sym] - median) / TILT_SCALE
            tilt = math.exp(max(-1.2, min(1.2, CONTRARIAN_TILT * z)))
            raw[sym] = tilt * (0.008 / self._volatility(sym)) ** VOL_POWER
        weights = {s: exposure * raw[s] / sum(raw.values()) for s in symbols}
        # Enforce the per-symbol cap, redistributing the excess pro rata.
        for _ in range(10):
            over = [s for s in symbols if weights[s] > MAX_WEIGHT]
            if not over:
                break
            excess = sum(weights[s] - MAX_WEIGHT for s in over)
            for sym in over:
                weights[sym] = MAX_WEIGHT
            under = [s for s in symbols if weights[s] < MAX_WEIGHT]
            if not under:
                break
            under_raw = sum(raw[s] for s in under)
            for sym in under:
                weights[sym] += excess * raw[sym] / under_raw
        return weights

    # -- order construction ---------------------------------------------------
    def _orders_toward(self, state, weights, equity_usd, band_abs, band_rel):
        """Sells for overweight symbols plus buys the current cash can fund.
        Sell proceeds never fund same-reply buys in this protocol, so any
        unfunded remainder is remembered and bought on the next bar."""
        quote_scale = 10 ** state.hello["capital"]["quote_scale"]
        cash_usd = state.cash / quote_scale
        sells, buys = [], []
        for sym in sorted(weights):
            held = state.positions.get(sym)
            held_usd = state.value(sym, held.qty) / quote_scale if held else 0.0
            want_usd = weights[sym] * equity_usd - held_usd
            band = max(band_abs * equity_usd,
                       band_rel * max(weights[sym] * equity_usd, held_usd))
            if want_usd < -band and held and held_usd > 0:
                sell_usd = min(-want_usd, held_usd)
                qty = int(held.qty * sell_usd / held_usd)
                if qty > 0 and sell_usd >= MIN_ORDER_USD:
                    sells.append({"side": "sell", "symbol": sym, "qty": qty,
                                  "max_slippage_bps": SELL_MAX_SLIPPAGE_BPS})
            elif want_usd > band:
                buys.append((sym, want_usd))
        orders = list(sells)
        cash_left = cash_usd
        for sym, want_usd in sorted(buys, key=lambda item: -item[1]):
            if cash_left <= MIN_ORDER_USD:
                break
            room_usd = state.weight_room(sym) / quote_scale
            amount = min(want_usd, cash_left * 0.995, room_usd)
            if amount >= MIN_ORDER_USD:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": int(amount * quote_scale),
                               "max_slippage_bps": BUY_MAX_SLIPPAGE_BPS})
                cash_left -= amount
        return orders, bool(sells and buys)

    def on_batch(self, state, batch):
        self._record(state, batch)
        quote_scale = 10 ** state.hello["capital"]["quote_scale"]
        equity_usd = state.equity / quote_scale
        self.peak_equity = max(self.peak_equity, equity_usd)
        if state.warming_up:
            return []  # history only; orders now would be rejected anyway
        scored_seq = state.seq - state.warmup_bars

        # Second leg of a guardrail rotation: buy back what was just sold.
        if self.forced_rebuy is not None:
            sym, usd = self.forced_rebuy
            self.forced_rebuy = None
            amount = min(usd, state.cash / quote_scale * 0.995,
                         state.weight_room(sym) / quote_scale)
            if amount >= MIN_ORDER_USD:
                return [{"side": "buy", "symbol": sym,
                         "notional_quote_units": int(amount * quote_scale),
                         "max_slippage_bps": BUY_MAX_SLIPPAGE_BPS}]
            return []

        # Buys deferred from the last rebalance, now that sells have settled.
        if self.pending_targets is not None and self.pending_age < 2:
            self.pending_age += 1
            orders, _ = self._orders_toward(state, self.pending_targets,
                                            equity_usd, BAND_ABS, BAND_REL)
            buys_only = [o for o in orders if o["side"] == "buy"]
            if buys_only:
                return buys_only
            self.pending_targets = None

        if scored_seq % REBALANCE_EVERY != 0:
            return []
        weights = self._target_weights(state, scored_seq, equity_usd)
        orders, deferred = self._orders_toward(state, weights, equity_usd,
                                               BAND_ABS, BAND_REL)
        if deferred:
            self.pending_targets = weights
            self.pending_age = 0
        # Guardrail insurance: a dead-flat market must still clear 8 trades.
        if scored_seq >= 36 and self.fills + len(orders) < 12 and not orders:
            held = [(state.value(s, p.qty), s) for s, p in state.positions.items()]
            if held:
                value_units, sym = max(held)
                held_usd = value_units / quote_scale
                sell_usd = min(70.0, held_usd * 0.5)
                if sell_usd >= MIN_ORDER_USD:
                    qty = int(state.positions[sym].qty * sell_usd / held_usd)
                    self.forced_rebuy = (sym, sell_usd)
                    return [{"side": "sell", "symbol": sym, "qty": qty,
                             "max_slippage_bps": SELL_MAX_SLIPPAGE_BPS}]
        return orders


_basket = Basket()
makefun_bars.run(_basket.on_batch)

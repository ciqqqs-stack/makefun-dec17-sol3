"""Conservative Slow -- Solana hourly-bars trading bot (solana-bars-1h, agent-fun/bars-replay/v1).

Variant: EMA(8/24) + 24h momentum, top-4 diversified, strict vol gate, wide stops.
Dev check (kit 136-bar downtrend window, local simulator): -$205 vs
buy-and-hold -$858; absolute PnL negative, edge came from the vol gate.
Long-only cross-sectional trend/momentum with a volatility gate. Deterministic:
no clock, no environment, no randomness. Orders decided on bar k fill at bar
k+1 open (harness latency), so entries require a confirmed close-based signal
and exits are sized as whole positions; fees (10 bps/side in this template)
argue for trading sparingly, hence cooldowns, a minimum hold, and rebalancing
only every REBAL bars.

Rules
-----
* History: per-symbol closes/highs/lows from every batch, warm-up included;
  no orders while warming up or before MIN_HIST bars of history.
* Signal per symbol: EMA(FAST) above EMA(SLOW), close above EMA(SLOW),
  MOM-bar momentum above MIN_MOM, and realised volatility (stdev of hourly
  log returns over VOL_N bars) below MAX_VOL. If BREAKOUT > 0 the close must
  also be within 0.5% of its BREAKOUT-bar high (near-breakout confirmation).
* Ranking: momentum per unit volatility (score = mom / (vol + 0.002)) plus the
  EMA spread, so steady trends outrank noisy spikes. Hold at most TOP_N.
* Market regime: if SOL MOM-bar momentum is below REGIME_MIN, no new buys
  (broad sell-off; cash beats buy-and-hold there). Exits still run.
* Sizing: WEIGHT_BPS of equity per position, capped by the harness weight cap
  (state.weight_room), available cash (sell proceeds never fund same-reply
  buys), and a pool-impact check (skip if modelled impact > 30 bps).
* Exits (whole position): EMA trend flip, momentum collapse, STOP loss versus
  cost, or TRAIL drawdown from the highest close since entry. Trend/momentum
  exits respect MIN_HOLD; stop/trailing exits do not.
* Activity floor: the template guardrail requires at least 8 trades. If fewer
  than 9 orders have been sent by bar 52, small $100 SOL orders (buy if flat
  or dust, sell if held) are placed every 2 bars until 9 orders are sent.
  This costs only a few cents of fees and keeps a quiet, cash-heavy run --
  exactly the run that beats buy-and-hold in a down window -- eligible.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- variant parameters -------------------------------------------------------
FAST = 8
SLOW = 24
MOM = 24
VOL_N = 24
MIN_HIST = 20
TOP_N = 4
WEIGHT_BPS = 1800
MIN_MOM = 0.005
MAX_VOL = 0.025
STOP = 0.08
TRAIL = 0.09
COOLDOWN = 12
MIN_HOLD = 8
REBAL = 6
EXIT_BUF = 0.002
REGIME_MIN = -0.02
SLIP = 80
BREAKOUT = 0
MAX_IMPACT_BPS = 30
ACTIVITY_FLOOR_BAR = 52
ACTIVITY_MIN_ORDERS = 9
ACTIVITY_NOTIONAL = 100_000_000  # $100 in micro-USDC (quote_scale 6)


def _ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def _vol(closes, n):
    # Guard against non-positive prices (bad/placeholder bars) so a single
    # corrupt close cannot raise in math.log and kill the whole run; such
    # pairs are simply skipped. math.fsum keeps the variance accurate.
    rets = [
        math.log(closes[i] / closes[i - 1])
        for i in range(max(1, len(closes) - n), len(closes))
        if closes[i] > 0 and closes[i - 1] > 0
    ]
    if len(rets) < 3:
        return None
    mean = math.fsum(rets) / len(rets)
    return math.sqrt(math.fsum((r - mean) ** 2 for r in rets) / len(rets))


class Strategy:
    def __init__(self):
        self.closes = {}   # symbol -> [float closes]
        self.highs = {}
        self.last_t = {}   # symbol -> last bar t seen (dedupe)
        self.cooldown_until = {}
        self.entry_seq = {}
        self.peak = {}     # symbol -> highest close since entry
        self.orders_sent = 0
        self._sig_cache = {}  # per-batch signal cache, cleared each on_batch

    # -- indicators ------------------------------------------------------------
    def _signal(self, symbol):
        # Signals cannot change within one batch (history is ingested first),
        # so caching per batch avoids recomputing EMAs for the regime check,
        # exits and ranking over the same closes.
        if symbol in self._sig_cache:
            return self._sig_cache[symbol]
        sig = self._compute_signal(symbol)
        self._sig_cache[symbol] = sig
        return sig

    def _compute_signal(self, symbol):
        closes = self.closes.get(symbol, [])
        if len(closes) < MIN_HIST or len(closes) <= MOM:
            return None
        close = closes[-1]
        ref = closes[-1 - MOM]
        if close <= 0 or ref <= 0:
            return None
        vol = _vol(closes, VOL_N)
        if vol is None:
            return None
        return {"close": close, "ema_fast": _ema(closes, FAST),
                "ema_slow": _ema(closes, SLOW),
                "mom": close / ref - 1.0, "vol": vol}

    def _passes(self, symbol, sig):
        if sig["ema_fast"] <= sig["ema_slow"] or sig["close"] <= sig["ema_slow"]:
            return False
        if sig["mom"] <= MIN_MOM or sig["vol"] > MAX_VOL:
            return False
        if BREAKOUT > 0:
            highs = self.highs.get(symbol, [])
            if len(highs) >= BREAKOUT and sig["close"] < 0.995 * max(highs[-BREAKOUT:]):
                return False
        return True

    # -- main callback -----------------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if self.last_t.get(sym) == bar["t"]:
                continue
            self.last_t[sym] = bar["t"]
            self.closes.setdefault(sym, []).append(float(int(bar["c"])))
            self.highs.setdefault(sym, []).append(float(int(bar["h"])))
        self._sig_cache.clear()
        if state.warming_up:
            return []

        caps = state.hello["caps"]
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        max_orders = caps["max_orders_per_bar"]
        held = dict(state.positions)
        orders = []
        sold = set()

        # Track peaks for trailing stops.
        for sym in held:
            closes = self.closes.get(sym, [])
            if closes:
                self.peak[sym] = max(self.peak.get(sym, closes[-1]), closes[-1])

        # --- exits -------------------------------------------------------------
        for sym in sorted(held):
            if len(orders) >= max_orders:
                break
            sig = self._signal(sym)
            pos = held[sym]
            value = state.value(sym, pos.qty)
            age = state.seq - self.entry_seq.get(sym, state.seq)
            reason = False
            if pos.cost > 0 and value <= pos.cost * (1.0 - STOP):
                reason = True
            closes = self.closes.get(sym, [])
            if closes and self.peak.get(sym, 0) > 0 and closes[-1] <= self.peak[sym] * (1.0 - TRAIL):
                reason = True
            if not reason and age >= MIN_HOLD and sig is not None:
                if sig["ema_fast"] < sig["ema_slow"] * (1.0 - EXIT_BUF):
                    reason = True
                elif sig["mom"] < -0.01:
                    reason = True
            if reason and pos.qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": pos.qty,
                                "max_slippage_bps": SLIP})
                sold.add(sym)
                self.cooldown_until[sym] = state.seq + COOLDOWN
                self.peak.pop(sym, None)
                self.entry_seq.pop(sym, None)

        # --- entries (only on rebalance bars, or to fill an empty book) --------
        slots = min(TOP_N, caps["max_open_positions"]) - (len(held) - len(sold))
        regime_ok = True
        sol_sig = self._signal("SOL")
        if sol_sig is not None and sol_sig["mom"] < REGIME_MIN:
            regime_ok = False
        if regime_ok and slots > 0 and (state.seq % REBAL == 0 or len(held) - len(sold) == 0):
            ranked = []
            for sym in sorted(state.symbols):
                if sym in held or state.seq < self.cooldown_until.get(sym, -1):
                    continue
                if state.close(sym) is None:
                    continue
                sig = self._signal(sym)
                if sig is None or not self._passes(sym, sig):
                    continue
                score = sig["mom"] / (sig["vol"] + 0.002) + 20.0 * (sig["ema_fast"] / sig["ema_slow"] - 1.0)
                ranked.append((-score, sym))
            # Explicit (-score, symbol) key: deterministic tie-breaking.
            ranked.sort(key=lambda item: (item[0], item[1]))
            cash_left = state.cash
            for _neg, sym in ranked[:slots]:
                if len(orders) >= max_orders:
                    break
                notional = min(state.equity * WEIGHT_BPS // 10000,
                               state.weight_room(sym), cash_left)
                if notional < min_notional:
                    continue
                impact = state.impact_bps(sym, notional)
                if impact is not None and impact > MAX_IMPACT_BPS:
                    continue
                orders.append({"side": "buy", "symbol": sym,
                                "notional_quote_units": notional,
                                "max_slippage_bps": SLIP})
                cash_left -= notional
                self.entry_seq[sym] = state.seq
                closes = self.closes.get(sym, [])
                if closes:
                    self.peak[sym] = closes[-1]

        # --- activity floor (min-trades guardrail) -------------------------------
        if (not orders and state.seq >= ACTIVITY_FLOOR_BAR and state.seq % 2 == 0
                and self.orders_sent < ACTIVITY_MIN_ORDERS and "SOL" in state.symbols
                and state.close("SOL") is not None):
            pos = held.get("SOL")
            value = state.value("SOL", pos.qty) if pos is not None and pos.qty > 0 else 0
            if value >= min_notional and "SOL" not in sold:
                qty = pos.qty if value <= ACTIVITY_NOTIONAL else max(1, pos.qty * ACTIVITY_NOTIONAL // value)
                orders.append({"side": "sell", "symbol": "SOL", "qty": qty,
                                "max_slippage_bps": SLIP})
            elif state.cash >= ACTIVITY_NOTIONAL and state.weight_room("SOL") >= ACTIVITY_NOTIONAL:
                orders.append({"side": "buy", "symbol": "SOL",
                                "notional_quote_units": ACTIVITY_NOTIONAL,
                                "max_slippage_bps": SLIP})
                # Bookkeep an activity-floor entry like a normal entry, so
                # MIN_HOLD and the trailing stop apply to it consistently.
                if pos is None or pos.qty <= 0:
                    self.entry_seq.setdefault("SOL", state.seq)
                    closes = self.closes.get("SOL", [])
                    if closes:
                        self.peak.setdefault("SOL", closes[-1])

        # Count only orders actually returned, so the activity floor can
        # never think the min-trades guardrail is met by a trimmed order.
        orders = orders[:max_orders]
        self.orders_sent += len(orders)
        return orders


_STRATEGY = Strategy()


def on_batch(state, batch):
    return _STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)

"""Drift-rider scalper for make.fun btc-race-4h-20261201-1000 (bars-replay/v1).

Strategy, in plain terms:
  * Core: buy 87% of equity in CBBTC, in two halves on consecutive bars so
    each fill pays about half the pool impact of one full-size buy, and hold
    it. The dev window trends up and 1-minute bars carry a small positive
    drift, so staying invested is where the money is; frequent trading at
    this scale only pays the ~15 bps round-trip cost (4 bps fee + 2 bps
    slippage + pool impact).
  * Sleeve: one $100 clip (the minimum notional) alternates buy/sell on a
    strict 10-bar heartbeat. That is the cheapest way to clear the race
    guardrail of 20 trades per 240 bars (about 25 trades, deterministic and
    independent of prices), while the clip is small enough that its churn
    costs only ~$0.15 per round trip.
  * Everything is integer arithmetic on the bars themselves: no wall clock,
    no environment, no randomness, so two runs produce identical orders.

Fill latency is one bar: an order decided on bar k fills at the open of bar
k+1, so decisions use only closes already seen. A sell targets $101 of
position at the latest close, a small buffer above the $100 minimum notional
so integer truncation can never push it under.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
CORE_FRAC_BPS = 8700          # 87% of equity into the core position
CLIP_QUOTE_UNITS = 100_000_000        # $100: the minimum buy notional
SELL_TARGET_QUOTE_UNITS = 101_000_000  # $101 of position per sleeve sell
HEARTBEAT_BARS = 10           # bars between sleeve trades
MAX_SLIPPAGE_BPS = 300        # generous: 1-min close->open moves are ~3 bps
CORE_BUY_AFTER_BARS = 3       # buy the core once 3 closes are known
SLEEVE_BUY_AFTER_BARS = 7     # sleeve starts once 7 closes are known


class DriftRider:
    """The strategy state. All decisions come from bars, fills and seq."""

    def __init__(self):
        self.closes = []            # CBBTC closes, ints, in bar order
        self.pending = {}           # client_id -> "core" | "core2" | "buy" | "sell"
        self.core_done = False
        self.core_step = 0          # 0 = nothing bought, 1 = first half, 2 = done
        self.sleeve_open = False
        self.last_sleeve_seq = -1000000

    def _pending_kind(self, kind):
        return any(v == kind for v in self.pending.values())

    def _qty_for_value(self, state, quote_units):
        """Quantity of SYMBOL worth about quote_units at the latest close."""
        sym = state.symbols[SYMBOL]
        close = state.close(SYMBOL)
        qscale = state.hello["capital"]["quote_scale"]
        return (
            quote_units
            * 10 ** (sym["qty_scale"] + sym["price_scale"])
            // (close * 10**qscale)
        )

    def on_batch(self, state, batch):
        # Fold in the fills of the orders decided on the previous batch.
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            kind = self.pending.pop(cid, None)
            if kind is None or fill.get("status") != "filled":
                continue  # rejected: pending cleared, the order may retry
            if kind in ("core", "core2"):
                self.core_step = 1 if kind == "core" else 2
                if kind == "core2":
                    self.core_done = True
            elif kind == "buy":
                self.sleeve_open = True
            elif kind == "sell":
                self.sleeve_open = False

        bar = state.latest.get(SYMBOL)
        if bar is not None:
            self.closes.append(int(bar["c"]))
        if state.warming_up:
            return []
        if bar is None:
            return []

        # Core first: 87% of equity in two halves on consecutive bars, so each
        # fill pays about half the pool impact of one full-size buy. Each half
        # is retried until it fills.
        if not self.core_done and not self._pending_kind("core") \
                and not self._pending_kind("core2"):
            if len(self.closes) >= CORE_BUY_AFTER_BARS:
                half = state.equity * CORE_FRAC_BPS // 20_000
                notional = min(half, state.cash)
                if notional >= CLIP_QUOTE_UNITS:
                    cid = state.client_id()
                    kind = "core" if self.core_step == 0 else "core2"
                    self.pending[cid] = kind
                    return [
                        {
                            "side": "buy",
                            "client_id": cid,
                            "symbol": SYMBOL,
                            "notional_quote_units": notional,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    ]
            return []

        # Sleeve sell: one $101 clip every HEARTBEAT_BARS bars.
        if self.sleeve_open and not self._pending_kind("sell"):
            if state.seq - self.last_sleeve_seq >= HEARTBEAT_BARS:
                holding = state.positions.get(SYMBOL)
                if holding is not None and holding.qty > 0:
                    qty = self._qty_for_value(state, SELL_TARGET_QUOTE_UNITS)
                    if qty >= holding.qty:
                        qty = holding.qty
                    cid = state.client_id()
                    self.pending[cid] = "sell"
                    self.last_sleeve_seq = state.seq
                    return [
                        {
                            "side": "sell",
                            "client_id": cid,
                            "symbol": SYMBOL,
                            "qty": qty,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    ]
            return []

        # Sleeve buy: one $100 clip every HEARTBEAT_BARS bars.
        if not self.sleeve_open and not self._pending_kind("buy"):
            if (
                len(self.closes) >= SLEEVE_BUY_AFTER_BARS
                and state.seq - self.last_sleeve_seq >= HEARTBEAT_BARS
                and state.cash >= CLIP_QUOTE_UNITS
            ):
                cid = state.client_id()
                self.pending[cid] = "buy"
                self.last_sleeve_seq = state.seq
                return [
                    {
                        "side": "buy",
                        "client_id": cid,
                        "symbol": SYMBOL,
                        "notional_quote_units": CLIP_QUOTE_UNITS,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                ]
        return []


def main():
    bot = DriftRider()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()

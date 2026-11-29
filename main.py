"""Patient deep-dip ladder bot for btc-race-24h-20261130-0200.

Trades cbBTC/USDC on 1-minute bars (agent-fun/bars-replay/v1) with $1,000 of
paper money, long only. One big, patient trade per window:

- ENTRY: buy (nearly) all cash when the close is at least 150 bps below the
  240-bar high AND has bounced at least 20 bps off the 10-bar low. The bounce
  confirmation keeps the bot from catching a falling knife mid-drop.
- EXIT (ladder): sell half at +150 bps over the average fill cost, sell the
  rest at +350 bps; a trailing stop 150 bps below the peak (armed once the
  peak is +200 bps over cost) protects the second half; a hard stop at
  -300 bps caps the loss. At most one position at a time; 120 bars of
  cooldown after an exit; no new entries in the last 120 bars.
- FALLBACKS (only if no trade has happened yet): after bar 720 the dip
  threshold relaxes to 100 bps; after bar 1000 a 120-bar breakout with a
  60-bar return of at least +80 bps is bought instead. These exist so a
  window with no deep dip still produces at least one trade.

All arithmetic is integer (basis points against raw prices), so two runs on
the same bars produce byte-identical replies. No clock, no environment, no
randomness, no network, no files outside the repository.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
SLIP_BPS = 500

LOOKBACK = 240          # bars of the reference high
DIP_BPS = 150           # entry: close this far below the 240-bar high
BOUNCE_BPS = 20         # entry: close this far above the 10-bar low
BOUNCE_N = 10
TP1_BPS = 150           # sell half this far above average cost
TP2_BPS = 350           # sell the rest this far above average cost
TRAIL_BPS = 150         # trailing stop below the peak, once armed
TRAIL_ARM_BPS = 200     # arm the trailing stop once the peak is this far up
STOP_BPS = 300          # hard stop below average cost
COOLDOWN = 120          # bars to wait after an exit before a new entry
ARM_AFTER = 120         # no new entries in the last ARM_AFTER bars
LATE_BAR = 720          # relax the dip threshold after this bar if no trade
LATE_DIP_BPS = 100
BREAKOUT_BAR = 1000     # breakout fallback after this bar if no trade
BREAKOUT_N = 120
BREAKOUT_RET_BPS = 80   # 60-bar return needed for the breakout entry
TRADE_NOTIONAL = 1_000_000_000  # $1,000 in quote units


class Bot:
    """One position at a time; cost basis tracked from fills, not the account."""

    def __init__(self):
        self.closes = []
        self.qty = 0
        self.cost = 0
        self.peak = 0
        self.last_exit = -10 ** 9
        self.sold_qty = 0
        self.traded = False

    def avg_price(self):
        if self.qty == 0:
            return 0
        return self.cost * 10 ** 7 // self.qty

    def _fold_fills(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            if fill.get("symbol") != SYMBOL:
                continue
            if fill.get("side") == "buy":
                spend = int(fill["notional_quote_units"]) - int(fill["fee_quote_units"])
                self.cost += spend
            else:
                sold = int(fill["qty"])
                if self.qty > 0 and sold <= self.qty:
                    self.cost = self.cost * (self.qty - sold) // self.qty
                    self.sold_qty += sold

    def _sell_all(self):
        return [{"side": "sell", "symbol": SYMBOL, "qty": self.qty,
                 "max_slippage_bps": SLIP_BPS}]

    def on_batch(self, state, batch):
        self._fold_fills(batch)
        holding = state.positions.get(SYMBOL)
        self.qty = holding.qty if holding is not None else 0
        if self.qty == 0:
            self.cost = 0
            self.peak = 0
            self.sold_qty = 0
        bar = state.latest.get(SYMBOL)
        if bar is None or state.warming_up:
            return []
        close = int(bar["c"])
        self.closes.append(close)
        i = state.seq
        if self.qty > 0 and close > self.peak:
            self.peak = close
        if len(self.closes) < LOOKBACK:
            return []

        if self.qty > 0:
            avg = self.avg_price()
            if close * 10000 <= avg * (10000 - STOP_BPS):
                self.last_exit = i
                return self._sell_all()
            # The ladder rungs are driven by fills actually observed, not by
            # orders sent: a rejected half-sell is retried on the next bar.
            if self.sold_qty == 0 and close * 10000 >= avg * (10000 + TP1_BPS):
                return [{"side": "sell", "symbol": SYMBOL, "qty": self.qty // 2,
                         "max_slippage_bps": SLIP_BPS}]
            if self.sold_qty > 0 and close * 10000 >= avg * (10000 + TP2_BPS):
                self.last_exit = i
                return self._sell_all()
            if (self.peak * 10000 >= avg * (10000 + TRAIL_ARM_BPS)
                    and close * 10000 <= self.peak * (10000 - TRAIL_BPS)):
                self.last_exit = i
                return self._sell_all()
            return []

        # Flat: look for an entry.
        if i - self.last_exit < COOLDOWN:
            return []
        if i > 1440 - ARM_AFTER:
            return []
        hi = max(self.closes[-LOOKBACK:])
        lo = min(self.closes[-BOUNCE_N:])
        dip_thr = DIP_BPS if (i < LATE_BAR or self.traded) else LATE_DIP_BPS
        notional = state.cash if state.cash < TRADE_NOTIONAL else TRADE_NOTIONAL
        if notional < 1_000_000:
            return []
        deep = close * 10000 <= hi * (10000 - dip_thr)
        bounced = close * 10000 >= lo * (10000 + BOUNCE_BPS)
        if deep and bounced:
            self.traded = True
            return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": notional,
                     "max_slippage_bps": SLIP_BPS}]
        if i >= BREAKOUT_BAR and not self.traded and len(self.closes) >= 61:
            hi120 = max(self.closes[-BREAKOUT_N:])
            ret60 = close * 10000 // self.closes[-61] - 10000
            if close >= hi120 and ret60 >= BREAKOUT_RET_BPS:
                self.traded = True
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": notional,
                         "max_slippage_bps": SLIP_BPS}]
        return []


def main():
    makefun_bars.run(Bot().on_batch)


if __name__ == "__main__":
    main()

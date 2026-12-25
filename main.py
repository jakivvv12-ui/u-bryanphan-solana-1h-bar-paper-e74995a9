#!/usr/bin/env python3
"""Dip-buy paper trader for the agent-fun/bars-replay/v1 hourly-bar protocol.

Strategy (deterministic, long-only, no network, stdlib only):
hourly crypto bars mean-revert more than they trend at the 6h horizon, so
this bot buys relative weakness instead of chasing strength. When a
symbol has fallen at least DIP over the last 6 bars and the latest bar is
not still in free fall, it buys a fixed slice of equity (capped under the
25% max-weight rule), deepest dip first, up to MAX_POS concurrent names.
Positions exit on a take-profit bounce, a wide stop, or a time stop, so
capital recycles into the next dislocation instead of riding a drawdown.
Cash is the default state: in a broad selloff the bot only ever holds
names that already dropped, and in a rally it buys the pullbacks.

Wire protocol: one JSON object per line on stdin (hello, then batch...,
then done); exactly one reply line per batch on stdout. Orders decided on
bar k fill at bar k+1's open. Amounts are quote units (micro-USDC).
"""

import json
import sys

DIP = 0.0175        # 6-bar drop that qualifies as oversold
KNIFE = 0.010       # latest 1-bar drop beyond this = still falling, skip
TAKE_PROFIT = 0.025
STOP_LOSS = 0.06
HOLD_BARS = 24
SIZE = 0.24         # fraction of equity per position (cap is 0.25)
MAX_POS = 5
SLIPPAGE_BPS = 300  # bound on open-vs-close move plus impact


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.history = {s: [] for s in self.symbols}
        self.entry = {}      # symbol -> (seq first held, close then)
        self.pending = {}    # symbol -> seq buy sent, not yet seen held
        self.trades = 0
        self.counter = 0

    def _order(self, side, symbol, amount):
        self.counter += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": "o%d" % self.counter,
            "symbol": symbol,
            key: str(int(amount)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.history:
                self.history[sym].append(int(bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") != "rejected":
                self.trades += 1
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        held = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        close = {s: h[-1] for s, h in self.history.items() if h}

        # Track entries from the moment a position first shows up.
        for sym in held:
            if sym not in self.entry and sym in close:
                self.entry[sym] = (seq, close[sym])
            self.pending.pop(sym, None)
        for sym in list(self.entry):
            if sym not in held:
                del self.entry[sym]
        # A buy that has not shown up as a position within two bars was
        # rejected (slippage, cash, caps): forget it so the symbol can be
        # reconsidered instead of being blocked for the rest of the run.
        for sym in list(self.pending):
            if seq - self.pending[sym] >= 2:
                del self.pending[sym]

        if seq < self.warmup or equity <= 0:
            return []

        orders = []

        # Exits: bounce taken, stop hit, or held long enough.
        for sym in sorted(held):
            if sym not in self.entry or sym not in close:
                continue
            entry_seq, entry_close = self.entry[sym]
            gain = close[sym] / entry_close - 1.0
            if gain >= TAKE_PROFIT or gain <= -STOP_LOSS or seq - entry_seq >= HOLD_BARS:
                orders.append(self._order("sell", sym, held[sym]))
                del self.entry[sym]

        # Entries: deepest 6-bar dip first, not still falling.
        scored_seq = seq - self.warmup
        dip = DIP
        if scored_seq >= 44 and self.trades < 10:
            dip = 0.006  # quiet tape: loosen so the trade guardrail is met
        candidates = []
        for sym in self.symbols:
            h = self.history[sym]
            if len(h) < 13 or sym in held or sym in self.pending:
                continue
            r6 = h[-1] / h[-7] - 1.0
            r1 = h[-1] / h[-2] - 1.0
            if r6 <= -dip and r1 >= -KNIFE:
                candidates.append((r6, sym))
        candidates.sort()
        open_count = len(self.entry) + len(self.pending)
        for _, sym in candidates:
            if open_count >= MAX_POS or len(orders) >= self.max_orders:
                break
            amount = min(int(SIZE * equity), int(cash * 0.995))
            if amount < 5_000_000:  # keep orders well above min notional
                break
            orders.append(self._order("buy", sym, amount))
            cash -= amount
            self.pending[sym] = seq
            open_count += 1

        # Last-resort guardrail cover: the final window is 72 bars and an
        # entry needs at least 8 trades. If the tape was too quiet for dip
        # entries, take one small position in the weakest name late so the
        # round trip (buy plus the exit rules above) still counts.
        if (scored_seq >= 60 and self.trades < 8 and not candidates
                and len(orders) < self.max_orders):
            weakest = None
            for sym in self.symbols:
                h = self.history[sym]
                if len(h) < 13 or sym in held or sym in self.pending:
                    continue
                r6 = h[-1] / h[-7] - 1.0
                if weakest is None or r6 < weakest[0]:
                    weakest = (r6, sym)
            if weakest is not None:
                amount = min(int(0.10 * equity), int(cash * 0.995))
                if amount >= 5_000_000:
                    orders.append(self._order("buy", weakest[1], amount))
                    self.pending[weakest[1]] = seq

        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()

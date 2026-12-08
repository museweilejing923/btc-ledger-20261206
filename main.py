#!/usr/bin/env python3
# BTC Ledger bot: slow-trend single position with a drawdown circuit breaker.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle per line on stdin
# ({"asset":"ETH","t":<close ms>,"open":"...","high":"...","low":"...","close":"...","volume":"0"},
# prices in pBTC per unit), answered with exactly one decision line on stdout
# ({"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}, N a whole
# number 20..100), flushed before the next line is read. Decisions fill at the asset's
# next candle open with a 0.3% fee. The score is final BTC x (1 - worst drawdown).
#
# Strategy (see STRATEGY.md): hold at most one asset. Enter the strongest asset
# whose 56-step (14h) momentum is at least +1.6%, with 8-step momentum positive
# and price at or above its 56-step average. Position size scales inversely
# with the asset's realized 56-step volatility around a 40% base, so each
# entry risks a roughly constant share of equity per step: calm trends are
# sized up (to 65%), turbulent ones down (to the 20% minimum).
# Exit fully on a 2% equity drawdown (then pause 24 steps), a -2.5% position
# stop, or 56-step momentum below -0.7%. If nothing has traded by step 200,
# take a 20% position in the strongest asset for 16 steps so the entry
# qualifies for prizes.
#
# The bot mirrors the ledger itself: a decision fills at the next step's open,
# which is only known when that asset's next candle arrives. History is
# indexed by step (from candle timestamps); a missing candle is filled with
# the asset's last close so momentum windows stay aligned. No randomness, no
# wall clock: two runs on the same candles decide identically.
import json
import math
import sys

PBTC = 10 ** 12
QTY = 10 ** 12
STEP_MS = 900_000
ASSETS = ("ETH", "SOL", "RAY")
HOLD = {"action": "hold"}

LOOKBACK = 56          # 14 hours of 15-minute steps
ENTRY_MOM = 0.016      # +1.6% over the lookback
EXIT_MOM = -0.007      # leave when lookback momentum falls below -0.7%
BASE_SIZE = 40         # entry size (percent) at neutral volatility
NEUTRAL_VOL = 0.0035   # per-step log-return stdev that earns BASE_SIZE
SIZE_MIN = 20          # protocol minimum for a buy
SIZE_MAX = 65          # cap so one candle cannot spend the drawdown budget
STOP_LOSS = 0.025      # -2.5% position stop
DD_HALT = 0.02         # 2% equity drawdown: exit and pause
DD_COOLDOWN = 24       # steps paused after a drawdown exit
COOLDOWN = 8           # steps between an exit and the next entry
MAX_TRADES = 18        # filled trades after which no new entries
LATE_STEP = 240        # from here the entry bar rises
LATE_MULT = 1.8
NO_ENTRY_STEP = 268    # no new entries at or after this step
FALLBACK_STEP = 200    # qualifying-trade deadline
FALLBACK_SIZE = 20
FALLBACK_HOLD = 16


def after_fee(x):
    return x * 9970 // 10000


def value(q, p):
    return q * p // QTY


class Bot:
    def __init__(self):
        self.t0 = None
        self.closes = {a: {} for a in ASSETS}   # asset -> step -> close (pBTC int)
        self.latest = {}                        # asset -> last close
        self.btc = PBTC
        self.qty = {a: 0 for a in ASSETS}
        self.pending = []                       # dicts: asset, side, amount, step
        self.entry = {}                         # asset -> {"price": float, "step": int}
        self.eq_peak = 1.0
        self.eq_dd = 0.0
        self.last_exit_step = -10 ** 9
        self.trades = 0
        self.halt_until = -1
        self.fallback_asset = None

    # ---------- history / signals ----------
    def _series(self, a, step):
        """Closes for steps 0..step with gaps filled by the last close."""
        d = self.closes[a]
        out = []
        last = None
        for s in range(step + 1):
            if s in d:
                last = d[s]
            if last is not None:
                out.append(last)
        return out

    def mom(self, a, step, n):
        cs = self._series(a, step)
        if len(cs) <= n:
            return None
        return cs[-1] / cs[-1 - n] - 1.0

    def sma(self, a, step, n):
        cs = self._series(a, step)
        if len(cs) < n:
            return None
        return sum(cs[-n:]) / n

    def realized_vol(self, a, step, n=LOOKBACK):
        """Population stdev of the last n per-step log returns."""
        cs = self._series(a, step)
        if len(cs) < n + 1:
            return None
        rets = [math.log(cs[i] / cs[i - 1]) for i in range(len(cs) - n, len(cs))]
        mean = sum(rets) / n
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / n)

    def entry_size(self, a, step):
        """Volatility-scaled entry size: constant risk per step, clamped."""
        vol = self.realized_vol(a, step)
        if vol is None or vol <= 0:
            return BASE_SIZE
        size = int(round(BASE_SIZE * NEUTRAL_VOL / vol))
        return max(SIZE_MIN, min(SIZE_MAX, size))

    # ---------- ledger mirror ----------
    def equity(self):
        e = float(self.btc)
        for a, q in self.qty.items():
            if q > 0 and a in self.latest:
                e += value(q, self.latest[a])
        return e / PBTC

    def _process_fill(self, asset, step, o):
        keep = []
        for p in self.pending:
            if p["asset"] != asset:
                keep.append(p)
                continue
            if step > p["step"] + 1:
                continue  # no candle at the next step: the order died
            if step == p["step"] + 1:
                if p["side"] == "buy":
                    q = after_fee(p["amount"]) * QTY // o
                    if q > 0:
                        self.btc -= p["amount"]
                        old = self.qty[asset]
                        if old > 0 and asset in self.entry:
                            ep = self.entry[asset]
                            ep["price"] = (ep["price"] * old + o * q) / (old + q)
                        else:
                            self.entry[asset] = {"price": float(o), "step": step}
                        self.qty[asset] += q
                        self.trades += 1
                else:
                    self.btc += after_fee(value(p["amount"], o))
                    self.qty[asset] -= p["amount"]
                    self.trades += 1
                    if self.qty[asset] <= 0:
                        self.qty[asset] = 0
                        self.entry.pop(asset, None)
                continue
            keep.append(p)
        self.pending = keep

    def _buy(self, asset, step, pct_desired):
        eq = self.equity() * PBTC
        if eq <= 0:
            return None
        waiting = sum(p["amount"] for p in self.pending if p["side"] == "buy")
        afford = int((self.btc - waiting) * 100 // eq)
        pct = min(int(pct_desired), afford)
        if pct < 20:
            return None
        want = int(eq) * pct // 100
        self.pending.append({"asset": asset, "side": "buy", "amount": want, "step": step})
        return {"action": "buy", "pct": pct}

    def _sell_all(self, asset, step, c):
        left = self.qty[asset] - sum(
            p["amount"] for p in self.pending
            if p["side"] == "sell" and p["asset"] == asset)
        if left <= 0:
            return None
        want = int(self.equity() * PBTC)
        q = want * QTY // c
        if q == 0:
            return None
        self.pending.append({"asset": asset, "side": "sell",
                             "amount": min(q, left), "step": step})
        self.last_exit_step = step
        return {"action": "sell", "pct": 100}

    def held_asset(self):
        for a in ASSETS:
            if self.qty[a] > 0:
                return a
        return None

    # ---------- strategy ----------
    def _qualifies(self, a, step):
        m = self.mom(a, step, LOOKBACK)
        m8 = self.mom(a, step, 8)
        s = self.sma(a, step, LOOKBACK)
        if m is None or m8 is None or s is None:
            return None
        need = ENTRY_MOM * (LATE_MULT if step >= LATE_STEP else 1.0)
        if m >= need and m8 > 0 and self.latest[a] >= s:
            return m
        return None

    def logic(self, a, step, c):
        held = self.held_asset()
        if held == a:
            ep = self.entry.get(a)
            if ep is None:
                return None
            if self.eq_dd >= DD_HALT:
                self.halt_until = step + DD_COOLDOWN
                return self._sell_all(a, step, c)
            gain = c / ep["price"] - 1.0
            if gain <= -STOP_LOSS:
                return self._sell_all(a, step, c)
            m = self.mom(a, step, LOOKBACK)
            if m is not None and m < EXIT_MOM:
                return self._sell_all(a, step, c)
            if self.fallback_asset == a and step - ep["step"] >= FALLBACK_HOLD:
                self.fallback_asset = None
                return self._sell_all(a, step, c)
            return None
        if held is not None:
            return None
        if step >= NO_ENTRY_STEP:
            return None
        if self.trades == 0 and step >= FALLBACK_STEP and step >= self.halt_until:
            ms = {b: self.mom(b, step, LOOKBACK) for b in ASSETS}
            ms = {b: v for b, v in ms.items() if v is not None}
            if ms and max(ms, key=ms.get) == a:
                d = self._buy(a, step, FALLBACK_SIZE)
                if d:
                    self.fallback_asset = a
                    return d
            return None
        if step < self.halt_until:
            return None
        if self.trades >= MAX_TRADES:
            return None
        if step - self.last_exit_step < COOLDOWN:
            return None
        ma = self._qualifies(a, step)
        if ma is None:
            return None
        for b in ASSETS:
            if b == a:
                continue
            mb = self._qualifies(b, step)
            if mb is not None and mb > ma:
                return None
        return self._buy(a, step, self.entry_size(a, step))

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        a, t = c.get("asset"), c.get("t")
        o_s, c_s = c.get("open"), c.get("close")
        if a not in ASSETS or type(t) is not int:
            return HOLD
        if not (isinstance(o_s, str) and o_s.isdigit()
                and isinstance(c_s, str) and c_s.isdigit()):
            return HOLD
        if len(o_s) > 20 or len(c_s) > 20:
            return HOLD
        o = int(o_s)
        px = int(c_s)
        if o <= 0 or px <= 0:
            return HOLD
        if self.t0 is None:
            self.t0 = t
        step = (t - self.t0) // STEP_MS
        if step < 0:
            return HOLD
        self._process_fill(a, step, o)
        self.closes[a][step] = px
        self.latest[a] = px
        eq = self.equity()
        if eq > self.eq_peak:
            self.eq_peak = eq
        self.eq_dd = 1 - eq / self.eq_peak if self.eq_peak > 0 else 0.0
        d = self.logic(a, step, px)
        return d if d else HOLD


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()

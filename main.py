# BTC Ledger bot: drawdown-budget momentum rotation.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle per line on stdin
# ({"asset":"ETH","t":<close ms>,"open":"...","high":"...","low":"...","close":"...","volume":"0"},
# prices in pBTC per unit), answered with exactly one decision line on stdout
# ({"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}, N a whole
# number 20..100), flushed before the next line is read. Decisions fill at the asset's
# next candle open with a 0.3% fee. The score is final BTC x (1 - worst drawdown), so
# the bot trades rarely, sizes by proven trend, and defends equity drawdown first.
#
# Strategy in one paragraph: hold at most one asset (the cross-sectional strongest of
# ETH/SOL/RAY versus BTC). Enter on a confirmed uptrend (EMA alignment, volatility-
# scaled 4h momentum, 12h momentum positive, trend-efficiency gate, near a rolling
# high) or on an uptrend dip that reclaims the fast EMA. Start at 35% of holdings,
# pyramid +30/+35 only as the position gains. Exit on a 2.2% hard stop, a gain-
# activated trailing stop, a sustained slow-EMA break, a dead-trade time stop, or an
# equity drawdown budget breach (which also pauses and tightens the next episode).
# If nothing ever triggers, one small late trade keeps the entry prize-eligible.
# No randomness: two runs on the same candles decide identically.

import json
import math
import sys

STEP_MS = 900000
ASSETS = ("ETH", "SOL", "RAY")
HOLD = {"action": "hold"}

EMA_FAST = 8
EMA_SLOW = 32
MOM_A = 16
MOM_B = 48
VOL_LOOK = 24
ENTRY_ZA = 1.0
ENTRY_MOM_A = 0.005
ENTRY_MOM_B = 0.004
ENTRY_ER = 0.25
DIP_DD_LO = 0.018
DIP_DD_HI = 0.055
DIP_M4 = 0.003
DIP_MOM_B_FLOOR = -0.005
W_INIT = 35
ADD1_GAIN = 0.010
ADD1 = 30
ADD2_GAIN = 0.025
ADD2 = 35
HARD_STOP = 0.022
TRAIL_ACT_GAIN = 0.015
TRAIL_K = 5.0
TRAIL_MIN = 0.020
TRAIL_MAX = 0.035
LOCK_GAIN = 0.05
LOCK_K = 3.0
LOCK_MIN = 0.014
TIME_STOP_STEPS = 28
TIME_STOP_GAIN = 0.003
DD_NO_ADD = 0.012
DD_EXIT = 0.02
DD_COOLDOWN = 20
COOLDOWN = 8
BEAR_MOM_B = -0.012
BEAR_ZA_MULT = 1.5
BEAR_W_CAP = 40
MAX_TRADES_SOFT = 30
FALLBACK_STEP = 175
FALLBACK_HOLD = 12
NO_BUY_AFTER = 260
LATE_STEP = 240
LATE_ZA_MULT = 1.4


class Bot:
    def __init__(self):
        self.hist = {a: [] for a in ASSETS}
        self.qty = {a: 0.0 for a in ASSETS}
        self.btc = 1.0
        self.pending = {}
        self.pos = {a: None for a in ASSETS}
        self.cool_until = {a: -1 for a in ASSETS}
        self.dd_cool_until = -1
        self.step = -1
        self.last_t = None
        self.trades = 0
        self.budget_peak = 1.0
        self.dd_exit_cur = DD_EXIT
        self.fallback_done = False
        self.fallback_exit_step = None

    # Ledger mirror: an order decided on an asset's line fills at that asset's next
    # candle open when it closes exactly one step later; otherwise it was rejected.
    # Fills of a step land before its lines, so at a new step every pending order is
    # first applied provisionally at the asset's latest close, then corrected to the
    # true open when that asset's own line arrives.
    def _prov(self):
        for a, pd in self.pending.items():
            if pd.get("prov") or not self.hist[a]:
                continue
            ref = self.hist[a][-1]
            if pd["side"] == "buy":
                self.btc -= pd["spend"]
                pd["qty"] = pd["spend"] * 0.997 / ref
                self.qty[a] += pd["qty"]
            else:
                pd["proceeds"] = pd["qty"] * ref * 0.997
                self.btc += pd["proceeds"]
                self.qty[a] -= pd["qty"]
            pd["prov"] = True
            self.trades += 1

    def _correct(self, a, o, t):
        pd = self.pending.get(a)
        if pd is None:
            return
        if t == pd["t"] + STEP_MS:
            if pd.get("prov"):
                if pd["side"] == "buy":
                    self.qty[a] += pd["spend"] * 0.997 / o - pd["qty"]
                else:
                    self.btc += pd["qty"] * o * 0.997 - pd["proceeds"]
            else:
                if pd["side"] == "buy":
                    self.btc -= pd["spend"]
                    self.qty[a] += pd["spend"] * 0.997 / o
                else:
                    self.btc += pd["qty"] * o * 0.997
                    self.qty[a] -= pd["qty"]
                self.trades += 1
            if pd["side"] == "buy" and self.pos[a] is None:
                self.pos[a] = {"entry_px": o, "peak": o, "entry_step": self.step, "adds": 0, "below": 0}
            if pd["side"] == "sell" and self.qty[a] <= 1e-12:
                self.qty[a] = 0.0
                self.pos[a] = None
            del self.pending[a]
        elif t > pd["t"] + STEP_MS:
            if pd.get("prov"):
                if pd["side"] == "buy":
                    self.btc += pd["spend"]
                    self.qty[a] -= pd["qty"]
                else:
                    self.btc -= pd["proceeds"]
                    self.qty[a] += pd["qty"]
                self.trades -= 1
            del self.pending[a]

    def equity(self):
        e = self.btc
        for a in ASSETS:
            if self.qty[a] > 0 and self.hist[a]:
                e += self.qty[a] * self.hist[a][-1]
        return e

    def _ema(self, xs, n):
        k = 2.0 / (n + 1)
        e = xs[0]
        for x in xs[1:]:
            e = x * k + e * (1 - k)
        return e

    def _mom(self, xs, n):
        return xs[-1] / xs[-1 - n] - 1.0 if len(xs) > n else None

    def _vol(self, xs):
        if len(xs) < 6:
            return 0.003
        rets = [math.log(xs[i] / xs[i - 1]) for i in range(max(1, len(xs) - VOL_LOOK), len(xs))]
        m = sum(rets) / len(rets)
        return math.sqrt(sum((r - m) ** 2 for r in rets) / len(rets)) or 0.003

    def _score(self, a):
        xs = self.hist[a]
        if len(xs) < MOM_B + 2:
            return None
        ma = self._mom(xs, MOM_A)
        mb = self._mom(xs, MOM_B)
        v = self._vol(xs)
        za = ma / (v * math.sqrt(MOM_A))
        zb = mb / (v * math.sqrt(MOM_B))
        seg = xs[-32:]
        path = sum(abs(seg[i] - seg[i - 1]) for i in range(1, len(seg)))
        er = abs(seg[-1] - seg[0]) / path if path > 0 else 0.0
        return {"ma": ma, "mb": mb, "vol": v, "za": za, "z": 0.65 * za + 0.35 * zb, "er": er,
                "ema_f": self._ema(xs, EMA_FAST), "ema_s": self._ema(xs, EMA_SLOW),
                "hi32": max(xs[-32:]), "hi16": max(xs[-16:]), "px": xs[-1], "m4": self._mom(xs, 4)}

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
        if not (isinstance(o_s, str) and o_s.isdigit() and isinstance(c_s, str) and c_s.isdigit()):
            return HOLD
        if len(o_s) > 20 or len(c_s) > 20:
            return HOLD
        o = int(o_s) / 1e12
        px = int(c_s) / 1e12
        if o <= 0 or px <= 0:
            return HOLD
        if self.last_t is None or t != self.last_t:
            self.step += 1
            self.last_t = t
            self._prov()
        self._correct(a, o, t)
        self.hist[a].append(px)
        pos = self.pos[a]
        if pos is not None:
            pos["peak"] = max(pos["peak"], px)
        eq = self.equity()
        self.budget_peak = max(self.budget_peak, eq)
        dd = 1 - eq / self.budget_peak
        sc = self._score(a)
        held = self.qty[a] > 1e-12

        if held and pos is not None:
            gain = px / pos["entry_px"] - 1.0
            if self.fallback_exit_step is not None and self.step >= self.fallback_exit_step:
                return self._sell(a, 100, eq)
            if dd >= self.dd_exit_cur and gain < 0:
                self.dd_cool_until = self.step + DD_COOLDOWN
                self.budget_peak = eq
                self.dd_exit_cur = max(0.012, self.dd_exit_cur * 0.8)
                return self._exit(a, eq)
            if gain <= -HARD_STOP:
                return self._exit(a, eq)
            if sc is not None:
                pos["below"] = pos["below"] + 1 if px < sc["ema_s"] else 0
                if pos["below"] >= 2 and sc["ma"] < 0:
                    return self._exit(a, eq)
                if gain >= TRAIL_ACT_GAIN:
                    if gain >= LOCK_GAIN:
                        trail = min(TRAIL_MAX, max(LOCK_MIN, LOCK_K * sc["vol"]))
                    else:
                        trail = min(TRAIL_MAX, max(TRAIL_MIN, TRAIL_K * sc["vol"]))
                    if px < pos["peak"] * (1 - trail):
                        return self._exit(a, eq)
                if self.step - pos["entry_step"] >= TIME_STOP_STEPS and gain < TIME_STOP_GAIN and sc["ma"] < 0:
                    return self._exit(a, eq)
                if dd < DD_NO_ADD and self.step < NO_BUY_AFTER:
                    if pos["adds"] == 0 and gain >= ADD1_GAIN and sc["za"] > 0.5:
                        pos["adds"] = 1
                        return self._buy(a, ADD1, eq)
                    if pos["adds"] == 1 and gain >= ADD2_GAIN and sc["za"] > 0.5:
                        pos["adds"] = 2
                        return self._buy(a, ADD2, eq)
            return HOLD

        # Flat here: keep a single position across the book (a pending buy commits).
        if any(self.qty[b] > 1e-12 or (b in self.pending and self.pending[b]["side"] == "buy") for b in ASSETS):
            return HOLD
        if sc is None or self.step >= NO_BUY_AFTER:
            return HOLD
        if dd >= DD_NO_ADD and self.step >= self.dd_cool_until:
            self.budget_peak = eq
            self.dd_exit_cur = max(0.012, self.dd_exit_cur * 0.85)
            self.dd_cool_until = self.step + 8
            dd = 0.0
        if self.step < self.cool_until[a] or self.step < self.dd_cool_until or dd >= DD_NO_ADD:
            return HOLD
        scores = {}
        for b in ASSETS:
            sb = self._score(b)
            if sb:
                scores[b] = sb
        if scores:
            best = max(scores, key=lambda b: scores[b]["z"])
            if best != a and scores[best]["z"] > sc["z"] + 0.25:
                return HOLD
        bear = bool(scores) and (sum(s["mb"] for s in scores.values()) / len(scores) < BEAR_MOM_B)
        kind = self._entry(a, sc, bear)
        if kind:
            w = W_INIT
            if kind == "dip":
                w = min(w, 40)
            if bear:
                w = min(w, BEAR_W_CAP)
            return self._buy(a, w, eq)
        if not self.fallback_done and self.trades == 0 and self.step >= FALLBACK_STEP:
            if scores and max(scores, key=lambda b: scores[b]["mb"]) == a:
                self.fallback_done = True
                self.fallback_exit_step = self.step + FALLBACK_HOLD
                return self._buy(a, 20, eq)
        return HOLD

    def _entry(self, a, sc, bear):
        za_req = ENTRY_ZA * (BEAR_ZA_MULT if bear else 1.0)
        if self.step >= LATE_STEP:
            za_req *= LATE_ZA_MULT
        aligned = sc["px"] > sc["ema_f"] > sc["ema_s"]
        breakout = sc["px"] >= sc["hi16"] * 0.999 or sc["px"] >= sc["hi32"] * 0.998
        if (aligned and breakout and sc["za"] >= za_req and sc["ma"] >= ENTRY_MOM_A
                and sc["mb"] >= ENTRY_MOM_B and sc["er"] >= ENTRY_ER):
            if self.trades >= MAX_TRADES_SOFT and sc["za"] < za_req * 1.6:
                return None
            return "trend"
        xs = self.hist[a]
        dd_hi = 1 - sc["px"] / sc["hi32"]
        crossed = len(xs) >= 2 and xs[-2] <= sc["ema_f"] * 1.002 and sc["px"] > sc["ema_f"]
        if (not bear and sc["ema_f"] > sc["ema_s"] and DIP_DD_LO <= dd_hi <= DIP_DD_HI and crossed
                and sc["m4"] is not None and sc["m4"] > DIP_M4 and sc["mb"] > DIP_MOM_B_FLOOR):
            return "dip"
        return None

    def _exit(self, a, eq):
        self.cool_until[a] = self.step + COOLDOWN
        return self._sell(a, 100, eq)

    def _buy(self, a, pct, eq):
        pct = max(20, min(100, int(pct)))
        spend = eq * pct / 100.0
        waiting = sum(pd["spend"] for pd in self.pending.values() if pd["side"] == "buy")
        avail = self.btc - waiting
        if spend > avail:
            pct = int(avail / eq * 100)
            if pct < 20:
                return HOLD
            spend = eq * pct / 100.0
        self.pending[a] = {"side": "buy", "t": self.last_t, "spend": spend}
        return {"action": "buy", "pct": pct}

    def _sell(self, a, pct, eq):
        pct = max(20, min(100, int(pct)))
        px = self.hist[a][-1]
        q = min(eq * pct / 100.0 / px, self.qty[a])
        if q <= 0:
            return HOLD
        self.pending[a] = {"side": "sell", "t": self.last_t, "qty": q}
        return {"action": "sell", "pct": pct}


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


main()

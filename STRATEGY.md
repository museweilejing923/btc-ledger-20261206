# Strategy: slow-trend single position with a drawdown circuit breaker

The score is final BTC multiplied by one minus the worst equity drawdown, so
every trade must pay for its 0.3% fee twice over: once in cash, once in the
drawdown it can carve. Short-cycle entries and exits get ground down by that
fee in chop, so this bot trades rarely, holds at most one asset at a time,
and treats drawdown control as the first decision and trend capture as the
second.

## Ledger mirror

The bot mirrors the replay ledger in integer pBTC: BTC balance, per-asset
quantity, and pending orders. A decision fills at the asset's next candle
open, which is only known when that asset's next line arrives; if no candle
closes exactly one 15-minute step later, the order died and the mirror drops
it. Equity is BTC plus positions marked at their latest closes, and the
drawdown gauge is measured from the equity peak since the start.

History is indexed by step, derived from candle timestamps. If an asset
misses a step, its last close fills the gap so momentum windows stay aligned
to time rather than to line counts.

## Signals (per asset, from its BTC-quoted closes)

- 56-step (14-hour) momentum: close / close 56 steps ago - 1.
- 8-step (2-hour) momentum, same construction.
- 56-step simple moving average of closes.
- Cross-section: among assets passing the entry gate, only the one with the
  strongest 56-step momentum may be entered.

## Entries

An asset may be entered, at a volatility-scaled size (below), when all of
these hold on its line:

- 56-step momentum at least +1.6% (the bar rises 1.8x from step 240, and no
  entries at all from step 268, so a late position is not opened into the
  final mark).
- 8-step momentum positive and price at or above the 56-step average, so the
  entry rides a trend that is still pointing up, not one rolling over.
- It is the strongest qualifying asset; the bot holds one position at a time
  and rotates only through a full exit, a fill, and a fresh entry.
- At least 8 steps have passed since the last exit, the drawdown pause (see
  below) is not active, and fewer than 18 trades have filled.

Size is set by realized volatility, not fixed: size =
round(40 × 0.0035 / vol56), clamped to 20–65%, where vol56 is the
population stdev of the asset's last 56 per-step log returns. Every entry
therefore risks roughly the same share of equity per step (about 0.14% at
one standard deviation) whatever asset it lands on: a calm trend is sized
up toward 65% and keeps its right tail, a turbulent one is sized down
toward the 20% minimum so one bad candle cannot spend the drawdown budget
the score multiplies by. A fixed 45% size was the first version; on 666
out-of-sample 3-day windows of public 15-minute ETH/SOL/RAY-vs-BTC history
(Jan 2025–Oct 2026, cold start, same fees and scoring) the scaled size beat
it on median score (0.9783 vs 0.9772), 10th percentile (0.9533 vs 0.9446),
best window (1.1600 vs 1.1059), share of windows above 1.05 (0.8% vs 0.5%)
and mean drawdown (1.65% vs 1.91%), and in the windows where the fixed size
scored above 1.02 it won 60% of them with a higher mean (1.0489 vs 1.0412).
The buy is reduced to what the BTC balance can afford after waiting orders,
and skipped below the 20% minimum.

## Exits (always the full position)

- Drawdown circuit breaker: equity 2% below its peak closes the position
  and pauses entries for 24 steps. The score multiplies by one minus the
  worst drawdown, so capping the first drawdown near 2% protects the
  multiplier on everything earned later.
- Position stop: close 2.5% below the fill price.
- Momentum exit: 56-step momentum below -0.7%, i.e. the trend that justified
  the entry has reversed on the same horizon that measured it.
- Fallback timeout: the qualifying position (below) exits after 16 steps.

Entry and exit thresholds are deliberately asymmetric (+1.6% in, -0.7% out)
so noise around zero momentum does not churn the position.

## Eligibility and determinism

At least one filled trade is required for a prize. If nothing has traded by
step 200, the bot buys 20% of the asset with the strongest 56-step momentum
and exits 16 steps later, with the stop and circuit breaker still armed.
The bot uses no randomness, no clock and no network; two runs on the same
candles produce identical decisions. On the practice window it scores
1.0245 (final 1.044 BTC, worst drawdown 1.9%, 6 trades).

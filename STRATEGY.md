# Strategy: drawdown-budget momentum rotation

The score is final BTC multiplied by one minus the worst equity drawdown, so a
trade must pay for both its 0.3% fee and the drawdown it can carve. This bot
therefore trades rarely, holds at most one asset at a time, and treats drawdown
control as the first decision and trend capture as the second.

## Ledger mirror

The bot mirrors the replay ledger in floats: BTC balance, per-asset quantity,
and pending orders. An order decided on an asset's line fills at that asset's
next candle open when it closes exactly one 15-minute step later; a later line
means the order was rejected. Fills land before a step's lines, so at each new
step pending orders are first applied provisionally at the asset's latest close
and then corrected to the true open when that asset's own line arrives. Equity
is BTC plus positions marked at their latest closes; the drawdown budget is
measured from the equity peak of the current episode.

## Signals (per asset, from its BTC-quoted closes)

- EMA(8) and EMA(32); 4-hour (16-step) and 12-hour (48-step) momentum.
- Realised volatility: standard deviation of the last 24 log returns.
- Momentum z-scores: momentum divided by volatility times sqrt(horizon).
- Trend efficiency over 32 steps: net move divided by path length. Chop has
  low efficiency and is filtered out.
- Cross-sectional score: 0.65 * z(4h) + 0.35 * z(12h); only the strongest
  asset may be entered.

## Entries

- Trend entry: price above EMA(8) above EMA(32), near the 16- or 32-step high,
  z(4h) at least 1.0, 4h momentum at least 0.5%, 12h momentum at least 0.4%,
  efficiency at least 0.25. Initial size 35% of holdings.
- Dip entry: inside an uptrend (EMA(8) above EMA(32)), price 1.8%-5.5% below
  the 32-step high, reclaiming EMA(8) with 1-hour momentum above 0.3% and 12h
  momentum above -0.5%. Size capped at 40%.
- Bearish alt regime (average 12h momentum below -1.2%): the z bar rises 1.5x
  and size is capped at 40%. Late entries (step 240+) face a 1.4x z bar, and no
  new buys after step 260.
- Pyramiding: add 30% after a 1.0% gain and 35% after a 2.5% gain, only while
  momentum stays positive and equity drawdown is under 1.2%.

## Exits

- Hard stop: close 2.2% below the fill price.
- Trailing stop, armed after a 1.5% gain: exit below the position's peak close
  by max(2.0%, 5x volatility), capped at 3.5%; after a 5% gain the trail
  tightens to max(1.4%, 3x volatility) to lock profit.
- Trend break: two consecutive closes below EMA(32) with 4h momentum negative.
- Time stop: 28 steps held with under 0.3% gain and negative 4h momentum.
- Drawdown brake: a losing position is closed when episode equity drawdown
  reaches 2%; trading then pauses 20 steps and the next episode's budget
  tightens. A spent budget while flat likewise resets tighter after a pause.
- Per-asset cooldown of 8 steps after any exit.

## Eligibility and determinism

At least one filled trade is required for a prize. If no setup has triggered
by step 175 and no trade has filled, the bot buys 20% of the asset with the
best 12h momentum and exits 12 steps later (stops still apply). The bot uses
no randomness, no clock and no network; two runs on the same candles produce
identical decisions.

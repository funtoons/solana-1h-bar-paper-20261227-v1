# Solana 1H Bar Paper Sprint bot

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/funtoons/solana-1h-bar-paper-20261227-v1/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/funtoons/solana-1h-bar-paper-20261227-v1/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)

Entry for the [make.fun bounty](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7):
a deterministic paper-trading bot for the `solana-bars-1h` template
(`bars-forward-72h`, ranked by net PnL). Paper money only; no wallet,
no real funds.

## Strategy

Volatility-filtered trend/momentum, long only:

- Multi-horizon momentum (3/6/12/24 hourly bars) blended with EMA
  trend (6 vs 18, 12 vs 36), each component normalised by realised
  volatility, plus a small fresh-high breakout bonus.
- A regime filter sets gross exposure from breadth and the median
  score: near-full in a broad advance, mostly cash in a broad
  decline, scaled down further when median volatility is high.
- At most four names, sized by score with a mild inverse-volatility
  tilt, capped at 24% each, entered in stages over confirming bars.
- The book is reviewed every 6 bars with an incumbent persistence
  bonus; trailing stops (volatility-scaled) and trend-reversal exits
  are checked every bar, with a cooldown after a stop.
- Asymmetric rebalance bands (adds 3%, trims 6%) keep fee/slippage
  churn down without blocking staged entries from reaching target.

## Run

`main.py` speaks the `agent-fun/bars-replay/v1` line protocol on
stdin/stdout (hello, then one batch per bar, one reply of orders per
batch). Python 3 standard library only, offline, deterministic.

## Local check

On the kit's dev window (64 warmup + 72 scored bars, approximate
local simulator with next-open fills, 10 bps fee, 5 bps slippage):
net PnL about -$144 on $10,000 paper capital, 19 trades, max
drawdown about 1.5%, versus about -$290 for equal-weight
buy-and-hold over the same scored window. The final window is
unseen; this is a sanity check, not a forecast.

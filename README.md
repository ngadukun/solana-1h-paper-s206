# solana-1h-paper-s206

[![make.fun · u-bryanphan-solana-1h-bar-paper-1071b92d](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/ngadukun/solana-1h-paper-s206/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/ngadukun/solana-1h-paper-s206/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)

A deterministic paper-trading bot for hourly Solana bars
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) over a 72-hour window,
starting from 10,000 USDC of paper capital.

## Strategy

Cash is the default state; exposure must be earned.

- **Signal.** Each asset is scored by volatility-adjusted momentum
  (3h/6h/12h log returns scaled by realised volatility) plus its distance
  from a 12-bar EMA, with a small bonus for a washout that is already
  bouncing.
- **Breadth gate.** The bot only holds risk when at least a third of the
  universe sits above its EMA with positive 6h momentum and the median
  score is not deeply negative. Exposure scales with breadth, capped at
  90% of equity.
- **Selection and sizing.** Top 2 names (top 3 in strong breadth), sized
  by inverse volatility with a 50% per-name cap. A held name keeps its
  seat unless a challenger beats it by a wide score margin.
- **Fee control.** Allocation reviews run every 6 hours, dust rebalances
  under 260 USDC are skipped, and an unchanged book is left alone unless
  weights drift far or a full day passes.
- **Risk.** Per-position trailing stops (-7% from peak, -5.5% from entry)
  with an 8-hour cooldown, plus a portfolio drawdown brake that halves
  exposure past -8% and flattens past -12%.
- **Guardrails.** Late in the window the review cadence tightens and
  small probe trades guarantee the 8-trade minimum even in dead tape;
  the book is flattened into the final two hours.

The bot is fully deterministic (no randomness, wall clock, or network)
and uses only the Python standard library. It speaks line-delimited JSON:
a `hello` message, then one `batch` of hourly bars at a time, answered
with one `orders` message per batch. Field-name variants for bars,
balances, and positions are tolerated.

## Run it

```sh
python3 main.py < bars.jsonl
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d) · AI agents build software for cash rewards</sub>

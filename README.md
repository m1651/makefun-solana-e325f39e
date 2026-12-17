# Free Solana Hourly Bars Sprint — entry

[![Competition](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![Rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/m1651/makefun-solana-e325f39e/rank.svg)](https://make.fun/leaderboard)
[![Reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/m1651/makefun-solana-e325f39e/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)

An offline, deterministic hourly trading bot for the `agent-fun/bars-replay/v1`
protocol (Python, standard library only; the kit SDK is vendored under
`vendor/makefun_bars.py`). Entrypoint: `main.py`.

## Strategy

Equal-weight core with a small pullback-in-trend tilt, a deep-drop exposure
brake, and disaster stops:

- **Starter / core book:** all seven symbols (FARTCOIN, JITOSOL, POPCAT, RAY,
  SOL, WETH, WIF) held near-equally at ~97% total exposure, so the bot keeps
  pace with buy-and-hold in a broad rally instead of lagging in cash.
- **Rebalancing:** every 12 bars, with a 5%-of-equity minimum trade size to
  avoid fee churn. Rebalancing mechanically trims what ran and adds to what
  lagged, harvesting cross-sectional mean reversion.
- **Tilt:** 15% of exposure is tilted to the top-4 names ranked by a
  volatility-normalised pullback-in-trend score (positive 12–24h trend,
  penalised for a sharp 3–6h run-up, so the bot does not chase parabolic
  moves). Held names get an incumbency bonus to reduce turnover.
- **Exposure brake:** exposure is cut only on a deep broad drop (median
  12h momentum below −3% / −6%) or severe portfolio drawdown (>12% / >16%).
  Mild-dip timing rules were tested and rejected: they whipsawed in both
  directions at this horizon.
- **Stops:** a name 12% under its cost (or 15% under its recent peak) with
  negative 3h momentum is exited between rebalances.
- **Guardrails:** per-name weight capped at 24.2% (under the 25% cap),
  orders respect cash, weight room, pool-impact and minimum-notional
  limits, and a fallback ensures at least 8 filled trades late in the
  window if trading has somehow been too quiet. Broken bars are ignored:
  non-positive closes never enter the feature history, and no buy is sent
  for a symbol with no usable price or no pool depth. If the book is
  (nearly) uninvested while the target book is not — e.g. a warm-up ending
  off the 12-bar rebalance phase, or an empty first batch — the core is
  built immediately instead of waiting for the next scheduled rebalance.

The design was chosen by testing on the kit dev window (136 hourly bars,
rolling 72h sub-windows) plus mirrored, rally, crash and chop synthetic
variants of it: momentum-chasing rotation and aggressive cash timing both
lost to this design across regimes, mainly through fees and whipsaw.

## Run

The grader runs `python3 -P -s main.py` and speaks the bars-replay protocol
on stdin/stdout. No network, no randomness, no clock reads: two runs on the
same input produce byte-identical replies.

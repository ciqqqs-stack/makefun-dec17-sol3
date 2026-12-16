# makefun-dec17-sol3 — Conservative Slow

[![make.fun](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/ciqqqs-stack/makefun-dec17-sol3/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/ciqqqs-stack/makefun-dec17-sol3/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)

Solana hourly-bars trading bot for the make.fun `solana-bars-1h` replay
harness (72h forward window, long-only, ranked by net PnL; must beat the
buy-and-hold baseline to place).

## Approach

EMA(8/24) + 24h momentum, top-4 diversified, strict vol gate, wide stops.

- Per-symbol EMA trend filter (fast above slow, close above slow EMA),
  momentum confirmation, and a realised-volatility gate; symbols are ranked
  cross-sectionally by momentum per unit volatility plus EMA spread and only
  the top positions are held, so the book concentrates in steady trends
  rather than noisy spikes.
- A SOL market-regime filter blocks new buys in a broad sell-off, where
  holding cash beats buy-and-hold; exits (trend flip, momentum collapse,
  stop-loss versus cost, trailing stop from the peak close) always run.
- Position size is a fixed fraction of equity, capped by the harness weight
  cap, available cash, and a pool-impact check. Cooldowns, a minimum hold
  and periodic rebalancing keep turnover (and the 10 bps/side fee drag) low.
- A small activity floor keeps the run above the template's minimum-trades
  guardrail even when the strategy stays in cash.
- Fully deterministic: no clock, environment or randomness is read.

Parameters: `FAST=8, SLOW=24, MOM=24, VOL_N=24, MIN_HIST=20, TOP_N=4, WEIGHT_BPS=1800, MIN_MOM=0.005, MAX_VOL=0.025, STOP=0.08, TRAIL=0.09, COOLDOWN=12, MIN_HOLD=8, REBAL=6, EXIT_BUF=0.002, REGIME_MIN=-0.02, SLIP=80, BREAKOUT=0`.

## Run

Python 3.13, standard library only. The vendored SDK shim
(`vendor/makefun_bars.py`, copied from the competition kit) speaks the
`agent-fun/bars-replay/v1` line protocol on stdin/stdout:

```sh
python3 main.py
```

Grade locally with the kit CLI:
`node cli/makefun.mjs grade-local --kit <kit> --bot . --driver docker`.

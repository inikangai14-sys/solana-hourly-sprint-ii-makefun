# Solana Hourly Sprint II — adaptive rebalancing basket

[![make.fun bounty](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/inikangai14-sys/solana-hourly-sprint-ii-makefun/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/inikangai14-sys/solana-hourly-sprint-ii-makefun/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)

Entry for the [Free Solana Hourly Bars Sprint II](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)
on make.fun: a long-only Python bot for the `agent-fun/bars-replay/v1`
protocol, scored on net PnL over 72 forward hourly bars of FARTCOIN,
JITOSOL, POPCAT, RAY, SOL, WETH and WIF, with a prize only for beating the
house buy-and-hold baseline, at least 8 trades, and max drawdown at most 25%.

## Strategy

The final window does not exist when entries close, so the bot does not try
to forecast a winner. It holds a diversified basket of the whole universe at
roughly buy-and-hold exposure and earns its margin from three small,
regime-symmetric effects:

- **Trend-scaled exposure.** Base exposure is 93% of equity. A multi-horizon
  market trend score (6h/12h/24h log returns, each scaled per sqrt-hour)
  raises exposure toward 97% in an uptrend and cuts it toward a 35% floor in
  a persistent downtrend. The downside gain is deliberately moderate
  (5.0, slightly below the 6.0 upside gain): cutting exposure too eagerly on
  every downtick whipsaws the basket in choppy markets and pays the modelled
  costs twice, so turnover control is left to the wide drift band below
  rather than to an aggressive exposure response. A drawdown
  overlay caps exposure at 60% (40%) once equity is down more than 10% (16%)
  from its peak, purely as insurance for the drawdown guardrail.
- **Periodic rebalancing.** Every 12 bars the basket is traded back to target
  weights, subject to a wide drift band (4.5% of equity or 18% of the
  position), so only material drift is traded,
  which systematically trims whatever just ran and tops up whatever just
  lagged while keeping turnover — and therefore the 15 bps/side modelled
  costs plus pool impact — contained.
- **Mild defensive tilts.** Target weights tilt slightly toward
  lower-volatility symbols (inverse-volatility power 0.20) and slightly away
  from the strongest recent movers (contrarian tilt -0.10), capped at 22.5%
  per symbol against the harness's 25% limit. The basket's beta sits a little
  below the equal-weight baseline without giving up upside participation.

Cold start is handled explicitly: with no warm-up bars the bot deploys on the
first bar using that bar's open-to-close move as a weak signal, then refines
as history accumulates. Because sell proceeds cannot fund buys in the same
reply, rotation buys that cash cannot cover are deferred one bar. The bot
counts its own fills and forces a small rotation late in the window if a
quiet market would otherwise leave it under the 8-trade guardrail.

## Implementation

- `main.py` — the strategy, Python standard library only, fully
  deterministic (no clock, environment, or randomness; sorted symbol
  iteration everywhere), so the two grader executions produce byte-identical
  action logs.
- `vendor/makefun_bars.py` — the make.fun kit SDK for the bars-replay
  protocol, vendored unmodified as the kit prescribes.
- `LICENSE` — MIT.

Orders use a 300 bps max-slippage bound on buys and 1200 bps on sells, so
exits still fill through a gap down while entries refuse to chase a spike.

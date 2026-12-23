# makefun-solana-1h-paper-2

[![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![make.fun bounty rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/xsrazy/makefun-solana-1h-paper-2/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![make.fun bounty reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/xsrazy/makefun-solana-1h-paper-2/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)

Entry for the make.fun Solana 1H Bar Paper Sprint bounty: a deterministic
paper-trading bot for the bars-replay/v1 protocol over the universe
FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, and WIF.

## Strategy: AURORA 72

AURORA 72 (Adaptive Upside Regime & Risk Allocation) sizes exposure from a
market regime classified by breadth across the universe (share of symbols
with positive 6-bar and 12-bar returns and positive EMA trend, plus median
returns): surge, bull, mixed, defensive, bear, or cold. Target exposure
ranges from 0.94 in a surge down to 0.16 in defensive conditions, and bear
regimes liquidate all holdings.

Within a regime, symbols are ranked by a score combining multi-horizon
momentum (3, 6, 12, and 24 bars), an EMA trend term (price vs EMA12, EMA6 vs
EMA12, EMA12 vs EMA24), 12-bar breakout, trend efficiency, and a volatility
penalty. Selected symbols are weighted by score and inverse volatility,
capped at 23.5% of equity per symbol.

Risk controls include per-position trailing stops scaled by volatility, a
-6.5% stop-loss, a portfolio drawdown brake that progressively cuts
exposure at 4%, 6%, and 8% drawdown, a risk pause after an 8% drawdown, and
a hard stop that liquidates everything at 12% drawdown. Rebalances run on a
12-bar cadence (8 bars in a surge, faster when the regime improves), with
minimum order and adjustment sizes to avoid churn. An anti-zero-trade
fallback opens a small 4% position across the top four ranked symbols if
nothing has traded by bar 36, so the bot never sits out the whole window.

The bot is fully deterministic: no randomness, no wall-clock dependence, and
no network access. It speaks the bars-replay/v1 protocol through the
vendored shim in `vendor/makefun_bars.py`.

## Provenance

The AURORA 72 concept (regime plus breadth gating, multi-horizon momentum
ranking, volatility-aware sizing, trailing exits) won a head-to-head duel
between two candidate designs under a fair order-based backtest over 11
rolling 72-hour windows from the dev kit dataset: mean net PnL -108.6 USDC
for the winning design versus -144.3 USDC for the other candidate
(buy-and-hold baseline mean -284.9 USDC). The `main.py` in this repo is a
fresh implementation of that winning concept, written for this submission.

## Run

```bash
python3 main.py
```

The bot reads bars-replay/v1 messages on stdin and writes order replies as
JSON lines on stdout, via the vendored `vendor/makefun_bars.py` shim.

## License

MIT. See [LICENSE](LICENSE).

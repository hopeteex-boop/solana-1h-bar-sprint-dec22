# Solana 1H Bar Sprint Bot (Dec 22)

[![make.fun · u-bryanphan-solana-1h-bar-paper-8d67937f](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/hopeteex-boop/solana-1h-bar-sprint-dec22/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/hopeteex-boop/solana-1h-bar-sprint-dec22/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f)

A deterministic Python paper-trading bot for the make.fun
[Solana 1H Bar Paper Sprint (Dec 22)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f):
net PnL over 72 forward hourly bars of FARTCOIN, JITOSOL, POPCAT, RAY, SOL,
WETH and WIF, long only, $10,000 starting capital, 25% max weight per symbol.
It must beat the house equal-weight buy-and-hold baseline to place.
Paper money only; no real funds are traded.

## Strategy

12h trend timing with concentrated leaders and a volatility cap, chosen by
backtesting on the kit dev window (136 hourly bars) with next-open fills,
the 10bps fee, 5bps slippage and pool-depth price impact, then checked on
rolling 72h windows, a mirrored (sign-flipped) version of the same bars,
and drift-neutral block-bootstrap 72h paths.

1. **Initial basket (bar 0):** buy every symbol equally with 10% of capital —
   some participation if the market rips immediately, limited risk before
   any signal exists, and the 8-trade guardrail is covered early.
2. **Regime checks every 12 bars**, reading the equal-weight mean 12-bar
   return across the universe:
   - **Trend up** (> +0.15%): ~fully invested, concentrated in the top 5
     symbols by trailing 12-bar return at ~19.6% of equity each.
     Concentration in leaders is how it beats equal-weight buy-and-hold
     in an up market.
   - **Trend down** (< −0.15%): sell everything, sit in cash. With no
     shorts in a 72h window, dodging the downtrend entirely beat keeping
     a residual exposure in every robustness check.
   - **In between:** keep the current exposure (hysteresis vs whipsaw).
3. **Volatility filter:** if the median symbol's 24-bar hourly volatility
   exceeds 1.0%, cap exposure at 40% equally spread, whatever the trend
   says — high-vol bars are where trend signals whipsaw.
4. Sells are listed first; buys in the same reply use only cash already on
   hand, and unreached targets retry on the next bars once sell proceeds
   land. Positions within 10% of target are left alone to save fees.
   Fallback: small buys late in the window if fewer than 8 fills happened.

Shorter lookbacks (6h) and faster checks (4–8 bars) were tested and
rejected: round-trip cost is roughly 30–70bps, so churn destroyed the
edge, especially on mirrored paths. The 12h signal with 12h checks was
the robust plateau, not a single-window optimum.

## Run

The bot speaks the `agent-fun/bars-replay/v1` line protocol: `hello`,
`batch` and `done` JSON lines on stdin, one `reply` line per batch on
stdout. Python 3 standard library only, no dependencies, no
clock/random/environment reads, so two runs on the same bars produce
identical orders.

```bash
python3 -P -s main.py < harness-input.ndjson
```

With the competition kit, grade it locally as the server does:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

## Files

- `main.py` — the whole bot (protocol handling + strategy).
- `LICENSE` — MIT.
- `.makefun/owner.json` — wallet claim file for the entry.

<sub>Entered on [make.fun](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f?ref=atsjrtvt) with ref=atsjrtvt.</sub>

# CONVEX SPRINT — small probes, fast stops, runners trailed wide: prior-system dev +0.98 SOL PnL, 68 coins, 2.8% max drawdown

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/kimikuman12/pump-sprint-dec17-v1/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/kimikuman12/pump-sprint-dec17-v1/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2`
sprint, ranked by net PnL on an unseen 6-hour forward replay: 10 SOL
paper capital, at most 5 open positions, one buy at most 1% of a
curve's real SOL reserve, 2-slot latency, guardrails of round trips
of at least 0.01 SOL on at least 20 coins and maximum drawdown at
most 50%. Caps, fees and capital are read from the harness hello
message at runtime. Entry point is `main.py`, self-contained: it
implements the replay/v2 wire protocol itself (hello/batch/done JSON
lines on stdin, one `{"type":"reply","seq":...,"orders":[...]}`
line per batch on stdout; buy orders carry `quote_lamports`, sells
`token_amount`, both decimal strings with `client_id` and
`max_slippage_bps`). Stdlib only, no clock, no randomness, no
network, no writes — byte-identical orders on the same tape.

## Strategy

Convex lottery shape, made selective: small probes across many
mints, size that only arrives after a coin has proven it can run,
losers cut fast, runners trailed wide. One preserved tail winner
pays for a book of stopped probes; safe small gains rank nowhere.
This iterates the proven system from the previous sprint — on that
kit's dev tape it measured +0.98 SOL net PnL over 68 coins with
2.8% max drawdown, after a looser variant regressed to −0.47 SOL —
re-authored self-contained for this sprint. Selectivity is
load-bearing: one fresh main-book entry per 7200 slots after an
opening burst of three, up to three entries per mint with an
800-slot re-entry cooldown.

Three entry lanes, all pure functions of the recorded tape:

- **Dip reversion (primary)** — a deep curve (≥40 SOL real reserve)
  trading 22–38% below its ~4000-slot high while buyers are already
  stepping back in (last trade a buy, at least half of the last six
  trades buys, recent and 35-slot net flow non-negative/positive).
  0.45 SOL probe (usually bound by the 1%-of-reserve cap), banks
  half at +35%, trails the rest wide, never averages down.
- **Breakout momentum** — a matured curve with accelerating broad
  inflow (≥ max(2 SOL, reserve/15) over 35 slots) from ≥7 distinct
  buyers, no wallet over 45% of gross buying, sells at most 30% of
  buys, price up 12–100% across the window and pinned near its high.
  0.45 SOL probe.
- **Launch ignition** — a young curve (8–200 slots) with broad,
  heavy early inflow (≥2.5 SOL over 18 slots from ≥8 buyers, sells
  at most 25% of buys) and the creator has not sold. Smallest probe,
  0.12 SOL: the most fragile lane risks the least per mint.

Pyramiding is earned-only: adds of up to 0.50 SOL inside the first
100 slots, only while already up at least 8%, only on a fresh 4%
price step-up since the last buy with 35-slot net flow over 0.5 SOL,
capped at 1.6 SOL per coin and 6 SOL committed; the dip lane never
adds. Exits: 9% hard stop, 10% trailing stop armed at +5% (22% wide
after banking), bank 40% at +45% on momentum lanes, flow-collapse
exit, and staged time exits at 180/450/1200 slots that only proven
runners survive. Guardrail probes (0.02 SOL round trips on liquid
curves, sold as soon as they land) keep the ≥20-coin round-trip bar
cleared with margin, paced against elapsed slots so the bar is met
early; an equity-drawdown brake scales stakes to 60%/35% past
−18%/−30% from peak equity and stops fresh entries past −42%.

## Measured results

Prior system (same lanes, sizing, pacing and exits) on the previous
sprint kit's frozen dev tape, local simulator ported from that kit's
engine model: **+0.977 SOL net PnL (+9.8%), 170 fills, 68 coins,
72 round trips, 2.8% max drawdown** (previous looser variant
−0.468 SOL; the version before that +0.072 SOL).

This entry additionally ships `backtest.py`, a seeded synthetic-tape
simulator (constant-product curves, 1.25% curve fee, 0.000105 SOL tx
fee, 2-slot latency, flatten at end; 300 synthetic mints over
54,000 slots). It is **not** the kit dev tape and its PnL is not
comparable — synthetic runners persist far more than real ones. It
verifies behaviour and guardrails deterministically (identical
output on repeat runs):

| Seed | Synthetic PnL | Fills | Mints bought/sold | Max drawdown |
|---|---|---|---|---|
| 17 | +19.034 SOL | 186 | 29/29 | 7.3% |
| 18 | +12.188 SOL | 168 | 29/29 | 8.1% |
| 19 | +0.844 SOL | 77 | 28/28 | 2.6% |

The synthetic run caught a real bug before submission: guardrail
probes never fired on a tape starting at slot 0 (truthiness check on
`first_slot`); fixed, after which 28–29 mints round-trip, clearing
the 20-coin bar. Protocol smoke test (hello → batch → done) passes
with a well-formed empty reply.

## Run

The grader runs the entrypoint directly:

```bash
PYTHONHASHSEED=0 python3 -P -s main.py   # speaks replay/v2 on stdin/stdout
python3 backtest.py                      # synthetic-tape backtest, seeds 17-19
```

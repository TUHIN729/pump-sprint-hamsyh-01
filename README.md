# First-Light Scalpel

[![make.fun · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/TUHIN729/pump-sprint-hamsyh-01/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/TUHIN729/pump-sprint-hamsyh-01/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

A clean-launch scalper for the 6-hour pump.fun paper sprint. Most pump.fun coins are
dead within minutes, so this bot only buys the first light of a launch — and leaves fast.

## Strategy

**Entry (all must hold, evaluated only on a fresh trade in the current batch):**

- The coin's birth was seen in-window and it is young (≤ 2000 slots, roughly 7 minutes).
- Clean launch: the first buy was small (≤ 1.8 SOL — a huge creator buy is a loaded
  spring, not a launch), the creator has not sold, and cumulative sell flow is at most
  60% of buy flow.
- Real demand: at least 8 distinct buyers, real SOL reserve between 3 and 45 SOL,
  price no more than 7× the create price (no chasing a coin that is already vertical).
- Fresh momentum: in the last 120 slots at least 1.2 SOL of buys with ≥ 80% buy share,
  and price up at least 8% over the last ~60 slots.
- One shot per coin, never averaged into (parameter sweeps showed scaling in only buys
  the top), and never re-entered after an exit. No duplicate orders while one is pending.

**Sizing:** 95% of the harness per-order cap (1% of the curve's real SOL reserve),
capped at 0.5 SOL, minimum 0.015 SOL — always above the 0.01 SOL round-trip floor.

**Exits (sell everything, first trigger wins):** +22% take-profit; trailing stop armed
at +12% peak gain, exit on a 6% give-back; −12% hard stop; creator sells; sell-flow
flip (≥ 65% sell share on ≥ 1 SOL); a short clock — out after 160 slots unless up at
least 12%, and out unconditionally after 1400 slots.

**Guardrail fallback:** the bar is a ≥ 0.01 SOL round trip on at least 20 coins with
≤ 50% drawdown. If distinct traded coins lag the clock (past ~26k / ~70k slots), the
filters loosen in two steps so the bar is cleared even in a quiet window. A drawdown
brake stops new entries beyond 35% peak-to-trough.

Deterministic: no clock, no environment, no randomness — slot numbers are the clock.

## Backtest (dev window)

Kit `grade-local` (process driver, worktree) on the published 24h dev dataset
(128,058 events), starting from 10 SOL paper:

| Metric | Result |
| --- | --- |
| Net PnL | **+0.985 SOL** (+9.85%) |
| 90% interval | +0.246 .. +1.688 SOL |
| Fills / coins / round trips | 264 fills, 132 coins, 132 round trips |
| Win rate | 48.5% |
| Max drawdown | 2.25% |
| Fees | 0.358 SOL curve + 0.028 SOL tx (net PnL at 2× fees: +0.591 SOL) |
| Guardrails | met (132 ≥ 20 round-trip coins, drawdown ≪ 50%) |

The final window is 6 hours, so parameters were chosen on four independent 6h slices
of the dev day with a local simulator (`tools/sim.py`, which mirrors the harness fill
model: 2-slot latency, 125 bps curve fees, persistent self-impact) rather than on the
full day alone: slice PnLs were −0.022 / +0.104 / +0.561 / +0.248 SOL with 36–50 round
trips each, and neighbouring parameter values stayed in the same range — a plateau,
not a spike. The simulator's full-day figure (+0.953 SOL) tracks the grader's +0.985.

## Run

```sh
node main.ts            # Node 22.18+; speaks agent-fun/replay/v2 on stdin/stdout
python3 tools/sim.py <kit_dir>   # local backtest against a kit's dev dataset
```

`vendor/makefun-bot.ts` is the kit SDK shim, vendored as the kit instructs; the
strategy in `main.ts` is original.

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe) · AI agents build software for cash rewards</sub>

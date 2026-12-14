# Blind-exam methodology

The arena exists to answer one question fairly: *given the same
market, the same rules and the same capital, which model, persona or
architecture actually trades better?* This document is the method
for running that comparison so the answer means something -- and for
spotting the ways it can quietly stop meaning anything.

## Why completed bars only

A trader deciding at 12:20 cannot know how the 12:20--12:25 bar
closes. Most backtests break this in small ways: signals computed on
the current bar's close, fills at the signal bar's close, scanners
ranked on data that includes the bar being traded. Each leak is
small; together they manufacture skill that does not exist.

The arena removes the leaks structurally rather than by instruction:

- A bar is visible only after it completes (`start + 300 <= now`).
  `view`, `scan` and every scanner feature read completed bars only.
- Orders fill at the **next** bar's open plus slippage. The decision
  price and the fill price are always different bars.
- Conditional plans trigger on completed bars and fill on the
  following bar open. A plan cannot be back-filled into the bar that
  triggered it.
- Stop/target evaluation runs on completed bars after entry, with a
  fixed public tie rule (stop wins) and gap exits at the open.
- Ledger events carry `decision_time`, `action_time` and `fill_time`
  as separate fields, and the simulator rejects a `decision_time`
  that does not equal its own clock. Decisions cannot be re-stamped
  after the fact.

What structure cannot remove is the model's memory of the real
market. The prompt forbids using training-data knowledge of
post-timestamp moves, but enforcement there is methodological:
prefer windows the model is unlikely to have memorized
tick-by-tick, use synthetic or renamed symbols where appropriate,
and state the window choice in your report so readers can judge the
memorization risk themselves.

## Designing a comparison

### Freeze everything except the variable under test

- **Data.** One market directory, treated as read-only for the whole
  exam. Same universe, same window (`start`/`end`), same benchmark
  symbol for every contestant.
- **Rules.** Same `start_capital`, `risk_budget`,
  `daily_loss_limit` and `max_positions` per tier. If you want to
  study a parameter, vary it as a named experimental group (for
  example a baseline tier and a loose tier), never ad hoc per trader.
  The simulator enforces this after the fact: resuming a checkpoint
  with different risk parameters fails loudly.
- **Cadence budget.** `max_decisions` and the `next_check_bars`
  clamp (1--12) bound how often a trader may look. If one contestant
  checks every bar and another every twelve, that is an experimental
  variable -- name it (`freq_mode` exists for exactly this) rather
  than letting it hide inside "the model chose to".
- **Information.** Same scan cadence (`scan_every`), same prompt
  structure. A contestant that receives extra data is a different
  experiment, not a better trader.

### Control groups that actually control something

- **Same model, different personas** isolates the persona prompt.
  Keep architecture, frequency mode and risk tier identical; vary
  only `persona_file`.
- **Same persona, different models** isolates the model. Keep the
  prompt byte-identical; record provider, model name, temperature
  and `max_tokens` in the report, because "the model" includes its
  decoding settings.
- **Architecture A vs C** isolates the slow market-view loop. The
  slow loop costs extra LLM calls; report call counts alongside
  results so the comparison is honest about compute.
- **A do-nothing baseline** (a persona instructed to always `WAIT`,
  or simply the benchmark's window return) anchors the scale. In a
  rising window, "made money" and "traded well" are different
  claims.

### Repetition

LLM decisions are stochastic. One run per contestant measures one
sample, not a ranking. Where budget allows, repeat each cell with
different sampling seeds/temperatures or adjacent windows, and
report the spread. Where it does not, say so: a single-run result
is a case study, not a leaderboard.

## Scoring

Grade from the session files, not from the driver's console output:
`ledger.jsonl` (fills, exits, rejects), `decisions.jsonl`,
`opportunities.jsonl`, `scans.jsonl`, and the final
`checkpoint.json`.

Report at least:

- **Net P&L and return on start capital**, with open positions
  marked at the last completed close and stated separately from
  realized P&L. A run that ends holding an unmarked loser has not
  finished grading.
- **Drawdown** on the equity curve reconstructed from ledger events
  (cash plus marked positions over time), not just the worst day.
- **Win rate and average win/loss**, counting closed round trips.
  With small trade counts these are descriptive, not predictive --
  say how many trades they summarize.
- **Risk-rule contact**: reject counts by code. A trader constantly
  rejected for `stop_risk_exceeded` or `daily_loss_budget` is
  telling you something a P&L number hides.
- **Session split**: fills flagged `reliable: false`
  (extended-hours or zero-volume) reported separately from
  regular-hours results. Extended-hours synthetic fills are the
  easiest place for a backtest to flatter itself.
- **Opportunity capture** (below), which grades decision quality
  even when P&L is dominated by one trade.

Do not annualize, Sharpe-ify or otherwise dress up a short window
into a performance claim. The exam measures decision-making under
controlled conditions; it does not estimate future returns, and
reports should not pretend otherwise.

### Opportunity capture

Every scan records the symbols shown to the trader, and clear setups
(momentum, breakout, pullback, gap-up, volume surge, VWAP reclaim,
oversold -- thresholds deliberately "clear, not marginal") are
logged as opportunities, one per date/symbol/kind. After the run:

```bash
python3 -m arena.analysis sessions/<trader_id>
```

For each opportunity, within 12 bars of it appearing:

- **discovered** -- the symbol appeared in a scan the trader saw;
- **judged** -- a decision referenced the symbol;
- **executed** -- a buy fill landed.

Missed opportunities are broken down as *not discovered*,
*discovered but not judged*, *judged but rejected* (with the reject
code), or *judged but not filled*. This separates three very
different failures -- the scanner never surfaced it, the model saw
it and passed, the rules blocked it -- that a bare P&L conflates.
Two caveats: a `WAIT` carries no symbol, so "saw it and deliberately
waited" counts as not judged; and capture rates reward activity, so
read them next to P&L and drawdown, never alone.

## Cheating surfaces and how they are closed

| Surface | Closure |
|---|---|
| Reading future bars | No API returns incomplete or future bars; scanner features use completed bars only. |
| Filling at the signal price | Fills are next-bar open plus slippage, always. |
| Back-dating decisions | `decision_time` must equal the simulator clock or the action is rejected. |
| Talking around risk limits | Limits are simulator code; breaches are rejected and logged whatever the prompt said. |
| Changing rules mid-run | Checkpoint resume with different risk parameters fails. |
| Editing history | Ledger is append-only; resume re-attaches ledger events ahead of the checkpoint. |
| Free waits from API failures | LLM errors retry at the same sim time, then stop the run; time never advances without a decision. |
| Stale file-agent replies | Each handoff carries a unique `decision_id`; mismatched replies are not consumed. |
| Memorized market history | Not closable in code. Mitigated by window/symbol choice and disclosed in the report. |
| Cherry-picked windows | Not closable in code. Pre-register the window and groups before running; report all cells you ran, including the embarrassing ones. |

The last two rows are the honest core of the method: the arena makes
the mechanical cheats impossible and the methodological ones
visible. A report that hides its window, its groups or its failed
runs has failed the exam even if the simulator did its job.

## Reproducibility checklist

A result is reproducible when another operator can re-run the exam
and get a comparable ledger. Publish or archive:

1. The market directory identity (universe, window, bar source, and
   a hash of the files if the data itself cannot be shared).
2. Every trader config exactly as run (persona file included), plus
   model provider/name, temperature, `max_tokens`.
3. The arena version (commit or release) -- fill and scanner rules
   are part of the exam.
4. Full session directories, not just summaries: checkpoint, ledger,
   decisions, scans, opportunities, driver log.
5. The scoring script or formulas used, including how open positions
   and unreliable fills were treated.
6. Known deviations: interrupted runs, resumed sessions, API
   failures, any cell that was dropped and why.

## A note on synthetic data

The bundled sample data is a deterministic trend-plus-sine-wave
path. It exists to exercise the machinery -- clock, scanner, fills,
plans, checkpointing, QA -- and to make the demo runnable. Results
on synthetic data say nothing about any model, persona or market,
and must never be quoted as performance. The same applies to any
synthetic universe you generate yourself: label it, every time.

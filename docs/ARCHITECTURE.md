# Architecture

This document describes how the arena is put together: which module
owns what, how data moves through a decision round, what state is
persisted, and where the extension points are. It is a map for
contributors and for anyone auditing whether the exam is fair.

## Design invariants

Three invariants drive every structural choice:

1. **The simulator is the only source of truth about time and money.**
   The model never sees a bar that has not completed, never sets its
   own fill price, and never grades its own homework.
2. **Risk rules live in code, not in prompts.** A prompt can ask the
   model to be careful; only the simulator can reject an order.
3. **Every event is reconstructable.** Decisions, fills, rejects,
   scans and opportunities are appended to JSONL files with explicit
   timestamps, so a finished run can be re-graded without trusting
   the driver.

## Modules

```
arena/
  simulator.py   continuous clock, scanner, fills, hard risk rules,
                 conditional plans, checkpoint/resume (JSON-lines REPL)
  driver.py      prompt assembly, LLM backends, decision parsing,
                 sizing requests, failure handling
  analysis.py    opportunity-capture analysis over a finished session
examples/
  personas/      starter persona prompts + trader configs
sample_data/     synthetic bars so everything runs immediately
tests/
  qa_arena.py    QA suite against the synthetic sample data
```

### `arena/simulator.py`

The simulator is deliberately dependency-free (standard library only)
and exposes a JSON-lines REPL on stdin/stdout: one JSON action per
line in, one JSON result per line out, checkpoint after every action.
Keeping it a separate process from the driver is what makes the
boundary auditable -- the driver can only learn about the market
through the same actions an external auditor can replay.

Key components inside the file:

| Component | Responsibility |
|---|---|
| `MarketData` | Lazy per-symbol bar loading. Scan path parses each file once and drops it; the view/position path uses a capped LRU cache (`SCAN_CACHE_MAX = 96`) so a large universe cannot pin unbounded memory. |
| `scan_features` | Per-symbol screener features from completed bars only: momentum (5/20-bar), relative volume, gap vs previous RTH close, VWAP position, day range position, relative strength vs the benchmark. |
| `Scanner` | Full-universe screen into categories: `momentum`, `rel_strength`, `volume_surge`, `gap_up`, `gap_down`, `vwap_reclaim`, `reversal`, `oversold`, plus a deduped `top_combined`. |
| `ArenaSimulator` | Clock, cash, positions, plans, memory, ledger, daily P&L; order validation and fills; stop/target/DAY-close processing; checkpoint and resume. |
| `run_repl` | Action dispatch (`view`, `scan`, `buy`, `sell`, `plan`, `cancel_plan`, `advance`, `wait_until`, `memory_get/set`, `decision`, `status`, `stats`, `qty_calc`, `inject_candidates`, `checkpoint`, `exit`), reject recording, state summary merged into every response. |

### `arena/driver.py`

The driver owns everything model-facing:

- **Backends.** `openai-compatible` (any `POST {base_url}/chat/completions`
  provider) and `file-agent` (writes `pending_decision.json`, polls
  for `decision.json` with a matching `decision_id`, so stale replies
  are never consumed).
- **Prompt assembly** (`build_prompt`, `build_slow_prompt`): persona,
  cash/positions, the trader's persistent memory, scan summary,
  recent bars for held symbols, activity-level hint, and feedback on
  the previous action.
- **Decision parsing** (`parse_decision`): tolerant extraction of one
  JSON object (markdown fences and surrounding text are stripped),
  with one re-ask on parse failure.
- **Execution**: translates a decision into simulator actions,
  including the `qty_calc` sizing request for `qty: "d_qty"`.
- **Failure handling**: an LLM error never advances the clock. The
  driver retries once at the same simulator time; a second
  consecutive failure records an `LLM_ERROR` decision and stops for
  operator review.

Architecture `"C"` adds a slow-cadence market-view loop (a separate
LLM call every `slow_every` steps, default 6) whose JSON view is
stored in memory and shown to the fast decision loop. Architecture
`"A"` is the single decision loop. `freq_mode` (`F0`--`F3`) only
shapes prompt expectations; it never forces a trade.

### `arena/analysis.py`

Post-run, read-only analysis. It joins four session files --
`opportunities.jsonl`, `scans.jsonl`, `decisions.jsonl`,
`ledger.jsonl` -- and reports, for each clear setup the scanner
recorded, whether the trader was shown it (**discovered**), made a
decision referencing it (**judged**) and got a fill (**executed**)
within 12 bars, with a missed-reason breakdown. See
[BLIND_EXAM_METHODOLOGY.md](BLIND_EXAM_METHODOLOGY.md) for how to
use these numbers.

## Data flow of one decision round

```
 market data files                session directory
 <SYMBOL>.json.gz                 checkpoint.json / ledger.jsonl
        |                         decisions.jsonl / scans.jsonl
        | completed bars only     opportunities.jsonl / driver.log
        v                                ^            ^
 +-------------+   scan / view   +-------+-----+      |
 |  simulator  | <-------------- |   driver    | -----+
 |             |   state, fills, |             |
 |  clock      |   rejects       |  prompt     |
 |  scanner    |                 |  assembly   |
 |  risk rules |                 +------+------+
 |  plans      |                        | one JSON decision
 |  ledger     |                        v
 +-------------+                 +-------------+
        ^                        |     LLM     |
        | buy / sell / plan /    |  (API or    |
        | advance / memory_set   |  file-agent)|
        +------------------------+-------------+
```

Step by step:

1. The driver asks the simulator for `status` and `memory_get`.
2. On a schedule (`scan_every`, plus extra scans while flat or when
   the cached scan is from a previous session) it requests `scan`.
   The simulator screens the whole universe on completed bars,
   records the shown symbols in `scans.jsonl`, and records any clear
   setups in `opportunities.jsonl` (one record per date/symbol/kind).
3. For each held symbol the driver requests `view` (last 24 bars) so
   position management is based on fresh completed bars.
4. The driver assembles the prompt and calls the LLM. The model
   replies with exactly one JSON decision object (see
   [DECISION_CONTRACT.md](DECISION_CONTRACT.md)).
5. The decision is recorded first (`decision` action, with the
   driver's `decision_time`, which the simulator validates against
   its own clock), then `memory_update` is applied via `memory_set`.
6. The action executes: `BUY` (with a `qty_calc` sizing request when
   `qty` is `"d_qty"`), `SELL`, `PLAN`, `CANCEL_PLAN`, or nothing for
   `WAIT`. Rejects come back with a machine-readable code and are
   written to the ledger; the reject reason is fed into the next
   prompt as feedback.
7. The driver advances the clock by `next_check_bars` (clamped to
   1--12). During the advance the simulator processes, bar by bar,
   stop/target hits, DAY auto-closes and conditional plan triggers
   for bars that complete in the interval.
8. Every simulator action ends with a checkpoint write, so the run
   can resume after a crash or a suspended host.

## Time and bar semantics

- Bars are 5-minute, stamped by **start** time:
  `[start_unix_utc, open, high, low, close, volume]`.
- A bar is visible only when `start + 300 <= now`. There is no API
  that returns a partial or future bar.
- `advance` moves along the benchmark symbol's bar grid (default
  `QQQ`, configurable) and lands on the start of the next
  uncompleted bar, so every advanced bar is complete.
- Sessions are derived from the timestamp in `America/New_York`:
  `PRE` 04:00--09:30, `RTH` 09:30--16:00, `ATH` 16:00--20:00,
  `OVN` otherwise.
- An order placed at time `T` fills at the open of the first bar
  with `start >= T`, plus slippage (see
  [RISK_MODEL.md](RISK_MODEL.md)). The model decides on completed
  bars and fills on a bar it has not seen -- the same information
  asymmetry a real trader faces.

## State and checkpoint format

All state for one trader lives in `sessions/<trader_id>/`:

| File | Contents |
|---|---|
| `checkpoint.json` | Full simulator state, format tag `arena-sim-1`: clock, cash, positions, ledger, daily P&L, plans, memory, counters, and the exam parameters (risk budget, daily loss limit, max positions, start capital, benchmark, window). Written atomically (temp file + rename) after every action. |
| `ledger.jsonl` | Append-only audit trail: session start, fills, exits, rejects, plan lifecycle, advances. Each event carries `seq`, `action_time`, and where relevant `decision_time` and `fill_time` as separate fields. |
| `decisions.jsonl` | One record per model decision, as recorded by the driver, with `decision_time` validated by the simulator. |
| `scans.jsonl` | Which symbols each scan showed the trader, and when. |
| `opportunities.jsonl` | Clear setups the scanner recorded, for capture analysis. |
| `driver.log` | Human-readable driver log (starts, fills, rejects, errors). |

Resume semantics are intentionally strict:

- A checkpoint belongs to its `trader_id`; resuming with a different
  id fails instead of silently loading another trader's state.
- Resuming with a different `risk_budget`, `daily_loss_limit` or
  `max_positions` than the checkpoint fails with
  `resume_param_mismatch`. The exam rules cannot change mid-run.
- If the process crashed between appending a fill to `ledger.jsonl`
  and checkpointing, resume re-attaches ledger events whose `seq` is
  ahead of the checkpoint. The append-only ledger is the audit
  authority; the checkpoint is a cache of it.

## Extension points

- **New scanner categories.** Add the feature to `scan_features`
  (completed bars only -- this is the fairness boundary), rank it in
  `Scanner.scan`, and if it represents a clear setup, add a kind to
  `_opportunity_kinds` so capture analysis can grade it. Keep
  thresholds "clear, not marginal" or the opportunity log fills with
  noise.
- **New LLM backends.** Implement the small interface the driver
  uses (`chat(messages, timeout=..., brain=...) -> str`, plus
  `calls`/`failures` counters) and select it in `run()` by the
  config's `llm.provider`. The backend must return the model's raw
  text; parsing and failure policy stay in the driver.
- **New risk rules.** Enforce them in `ArenaSimulator.buy`/`sell`
  (or in `_process_bar_events` for exit rules), raise `Reject` with
  a stable machine-readable code, and add the code to the analysis
  module's reject-reason table if it can block an opportunity. A
  rule that only exists in the prompt is not a rule.
- **External scanners.** The `inject_candidates` action accepts a
  candidate list from an outside screener. Injected candidates are
  returned under their own `injected` key and appended after the
  simulator's own picks, never presented as simulator scan output,
  so the audit trail keeps the two sources separate.
- **Data adapters.** Anything that produces `<SYMBOL>.json.gz` files
  in the documented format works today (see
  `sample_data/README.md`). A CSV/Parquet importer only needs to
  emit that format; the simulator does not care where bars came
  from, only that they are sorted and start-stamped.

## What is deliberately not here

- No broker connection, no live data feed, no order routing. This is
  an exam, not a trading system.
- No shorting, margin or options in the fill model. A bearish view
  is expressed by buying an inverse ETF and selling to close.
- No partial-bar or tick simulation. Decisions happen on completed
  5-minute bars; intrabar stop/target ordering uses the fixed,
  public rule that the stop wins ties.

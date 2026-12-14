# llm-trader-arena

**A blind-exam arena for autonomous LLM traders.**

Most "AI trading" demos share the same flaws: the model sees data it
shouldn't, risk limits live in the prompt where the model can talk its
way around them, and the audit trail can't tell you when a decision
was actually made. This arena is built the other way around:

- **Completed bars only.** The simulator clock moves bar by bar
  (5-minute bars). A bar is visible only after it completes. There is
  no API that reveals a future bar, so look-ahead is impossible by
  construction, not by instruction.
- **Risk enforced by the simulator, not by prompts.** Cash, position
  limits, per-trade stop-loss risk and daily loss budgets are hard
  rules in code. An order that breaches them is rejected and logged,
  whatever the model said.
- **The scanner discovers, the LLM decides.** A full-universe screener
  surfaces candidates by momentum, relative strength, volume surge,
  gap, VWAP position, reversal and oversold categories. It never
  trades. Every trade is the model's own decision, recorded with the
  simulator time at which it was made.
- **Honest fills.** Orders fill at the next bar's open plus slippage.
  Extended-hours and zero-volume fills are flagged `reliable: false`
  and can be scored separately. Stops win same-bar stop/target ties.
  Gaps exit at the open. Nothing is back-filled.
- **Checkpointed and resumable.** State is checkpointed after every
  action; a crashed or suspended run resumes exactly where it stopped.
  An LLM failure never advances the clock.

The result is an exam you can actually grade: same market, same rules,
same capital -- different models, personas and architectures, compared
on a ledger that doesn't lie.

## Quick start

No dependencies beyond Python 3.10+ (standard library only).

```bash
# 1. Run the QA suite against the bundled synthetic sample data
python3 tests/qa_arena.py

# 2. Talk to the simulator directly (JSON-lines REPL)
printf '%s\n' \
  '{"action":"advance","bars":100}' \
  '{"action":"scan","top_n":5}' \
  '{"action":"view","symbol":"ALPHA","bars":24}' \
  '{"action":"exit"}' \
  | python3 arena/simulator.py --session-dir sessions/demo \
      --trader-id demo --market-dir sample_data

# 3. Run an LLM trader (any OpenAI-compatible provider)
export LLM_BASE_URL=https://api.example.com/v1
export LLM_API_KEY=your-key-here
export LLM_MODEL=your-model-name
python3 -m arena.driver --config examples/personas/momentum.json
```

The bundled `sample_data/` is synthetic (five symbols, two days) so
everything runs out of the box. For a real exam, bring your own
5-minute bar files -- see [sample_data/README.md](sample_data/README.md).

## How it works

```
                ┌────────────────────────────────────────────┐
                │                  driver                    │
                │  prompt assembly · decision parsing ·      │
                │  sizing requests · failure handling        │
                └──────┬───────────────────────▲─────────────┘
              actions  │  (JSON-lines)         │  state, scans,
                       ▼                       │  fills, rejects
                ┌────────────────────────────────────────────┐
                │                 simulator                  │
                │  continuous clock · scanner · fills ·      │
                │  hard risk rules · plans · checkpoint      │
                └──────┬─────────────────────────────────────┘
                       │  reads completed bars only
                       ▼
                market data: <SYMBOL>.json.gz per symbol
```

### The decision loop

1. The driver asks the simulator for state, memory and (on a schedule)
   a full-market scan.
2. It assembles one prompt: persona, cash/positions, the trader's own
   persistent memory, scan candidates, recent bars for held symbols.
3. The model replies with exactly one JSON decision object:

```json
{
  "action": "BUY",
  "symbol": "ALPHA",
  "qty": "d_qty",
  "stop": 39.80,
  "target": 42.50,
  "kind": "DAY",
  "next_check_bars": 6,
  "reason": "Breakout on volume, holding above VWAP.",
  "memory_update": {"watchlist": ["ALPHA", "BETA"]}
}
```

Actions are `BUY`, `SELL`, `WAIT`, `PLAN` (register a conditional
order: breakout/pullback entry, stop/target exit, cancel-on-
invalidation) and `CANCEL_PLAN`. `next_check_bars` (1-12) lets the
trader choose its own observation cadence -- every completed bar is a
potential decision point, with no fixed checks-per-day grid.

### Position sizing: the D formula

```
qty = floor(min(cash / expected_price,
                risk_budget / (expected_price - stop)))
```

The trader picks the structural stop; the formula picks the size.
There is no per-share stop-distance cap and no forced minimum of one
share: a stop too far away for the risk budget simply yields
`qty = 0`, and the trade doesn't happen. The driver sizes with an
estimated budget that leaves slippage headroom under the simulator's
hard cap, and the simulator re-checks whole-position risk at fill.

### Backends

- **`openai-compatible`** (default): any provider exposing
  `POST {base_url}/chat/completions`. Configure via the config's `llm`
  section and/or `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY`
  environment variables (environment wins). Keys can also live in a
  `keys.env` file -- see `examples/keys.env.example`. Never commit a
  real key.
- **`file-agent`**: the driver writes `pending_decision.json` into the
  session directory and polls for `decision.json`
  (`{"decision_id": ..., "content": "<JSON decision as text>"}`). Use
  this when the "model" is an agent harness rather than an API. Each
  decision carries a unique id, so stale replies are never consumed.

### Architectures and activity levels

Two experiment axes are built in as config labels:

- `architecture: "A"` -- a single decision loop.
  `architecture: "C"` -- adds a slow-cadence market-view loop (a
  separate LLM call that judges environment/direction/opportunities
  and writes its view into the trader's memory for the fast loop).
- `freq_mode: "F0".."F3"` -- activity expectations from natural pace
  to a high-frequency stress test. These shape the prompt only; they
  never force a trade.

### Opportunity-capture analysis

Every scan records which symbols the trader was shown, and clear
setups (momentum, breakout, pullback, gap, volume surge, VWAP reclaim,
oversold) are logged as opportunities. After a run:

```bash
python3 -m arena.analysis sessions/momentum_01
```

reports, per opportunity, whether the trader **discovered** it (was
shown the symbol), **judged** it (made a decision referencing it) and
**executed** it (got a fill) within 12 bars -- plus a missed-reason
breakdown (not discovered / not judged / rejected by the simulator /
judged but not filled). This separates "the model never saw it" from
"the model saw it and passed" from "the rules blocked it", which a
bare P&L number cannot.

## Configuration

Trader configs are JSON; see `examples/personas/*.json` for three
starter personas (momentum, mean-reversion, trend). Key fields:

| Field | Meaning |
|---|---|
| `trader_id` | Session name; state lives in `sessions/<trader_id>/` |
| `persona_file` | Persona prompt (Markdown), resolved relative to the config |
| `risk_budget` | Max planned stop-loss risk per trade, in dollars |
| `daily_loss_limit` | Max realized loss per day before buys are blocked |
| `check_interval_bars` | Default bars between decisions |
| `scan_every` | Scan cadence, in decision steps |
| `max_decisions` | Decision budget for the run |
| `start` / `end` | Exam window (ISO-8601), or `ARENA_START` / `ARENA_END` |
| `start_capital` | Starting cash (default 500) |
| `benchmark` | Bar-grid / relative-strength symbol (default `QQQ`) |
| `llm` | `provider`, `base_url`, `model`, `temperature`, `max_tokens` |

Environment variables: `ARENA_MARKET_DIR`, `ARENA_SESSION_DIR`,
`ARENA_KEYS_ENV`, `ARENA_PERSONA_DIR`, `ARENA_START`, `ARENA_END`,
`ARENA_BENCHMARK`, plus `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`.

## Blind-exam methodology

Running a fair comparison takes more discipline than running a demo:

1. **Freeze the data.** One market directory, read-only during the
   exam. Every contestant gets the same universe and window.
2. **Freeze the rules.** Same capital, risk budget and daily loss
   limit per tier. If you vary a parameter, vary it as a named
   experimental group, not ad hoc per trader.
3. **No future information.** The simulator enforces completed-bars-
   only, and the prompt forbids using training-data knowledge of
   post-timestamp moves. Prefer windows a model is unlikely to have
   memorized, and say so in your report.
4. **Failures don't move time.** A model error is retried once at the
   same sim time, then recorded as `LLM_ERROR` and the run stops for
   review. A flaky API must not become a free WAIT.
5. **Grade from the ledger.** `ledger.jsonl` (fills, rejects, exits,
   with decision/action/fill timestamps), `decisions.jsonl`,
   `opportunities.jsonl` and `scans.jsonl` are the audit trail.
   Report extended-hours/unreliable fills separately from regular-
   hours results.
6. **Resume, don't restart.** Checkpoint/resume preserves cash,
   positions, memory and sequence numbers. A resumed run with
   different risk parameters fails loudly instead of silently
   changing the exam.

## Project layout

```
arena/
  simulator.py   continuous-clock simulator + scanner (JSON-lines REPL)
  driver.py      LLM trader driver (API and file-agent backends)
  analysis.py    opportunity-capture analysis for a finished session
examples/
  personas/      momentum / mean-reversion / trend starter personas + configs
  keys.env.example
sample_data/     synthetic 5-symbol dataset + format documentation
tests/
  qa_arena.py    63-check QA suite against the sample data
docs/
  ARCHITECTURE.md            module map, data flow, checkpoint format
  DECISION_CONTRACT.md       the LLM decision JSON contract in full
  BLIND_EXAM_METHODOLOGY.md  how to run a fair blind exam
  RISK_MODEL.md              sizing formula, fill model, risk enforcement
```

Start with [examples/demo_run.md](examples/demo_run.md) for a recorded
end-to-end run on the synthetic sample data, then the
[blind-exam methodology](docs/BLIND_EXAM_METHODOLOGY.md) for designing
your own evaluation.

## Roadmap

- Multi-trader leaderboard runner (parallel sessions, one report)
- Pluggable data adapters (CSV/Parquet importers for common vendors)
- Short-selling and options behind explicit simulator flags
- Richer post-run analytics: equity curves, per-session attribution,
  decision-quality scoring against the opportunity log
- Deterministic replay mode for auditing a recorded run

## Disclaimer

This is research software for evaluating LLM decision-making in a
simulated market. It is **not financial advice**, not a trading
system, and not connected to any broker. Simulated fills, slippage and
risk rules are approximations. Nothing here should be used to make
real investment decisions.

## License

MIT -- see [LICENSE](LICENSE).

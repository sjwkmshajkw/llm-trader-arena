# Changelog

All notable changes to this project are documented here. The format
follows Keep a Changelog, and versions follow semantic versioning
once the project passes 1.0; 0.x releases may still adjust
interfaces, with breaking changes called out explicitly.

## [0.1.0] - 2026-12-14

Initial public release.

### Added

- Continuous-clock market simulator (`arena/simulator.py`):
  5-minute bars, completed-bars-only visibility, JSON-lines REPL,
  checkpoint after every action, strict resume semantics (mismatched
  trader id or risk parameters fail loudly).
- Full-universe scanner over completed bars with momentum, relative
  strength, volume surge, gap, VWAP reclaim, reversal and oversold
  categories, plus externally injected candidates kept separate in
  the audit trail.
- Hard risk rules enforced by the simulator: whole shares, cash
  never negative, per-position planned stop-loss risk budget, daily
  realized-loss limit, maximum open positions, one position per
  symbol with same-stop/same-kind adds.
- D-formula position sizing (`qty = floor(min(cash/price,
  budget/(price-stop)))`) with an estimated sizing budget that
  leaves slippage headroom under the hard cap; no per-share
  stop-distance cap, no forced minimum share.
- Honest fill model: next-bar open plus slippage (5 bps regular
  hours, 20 bps extended), session / zero-volume / reliable flags on
  every fill, stop-wins same-bar ties, gap exits at the open, DAY
  auto-close and SWING overnight handling.
- Conditional plans (`buy_breakout`, `buy_pullback`, `sell_stop`,
  `sell_target`, `cancel_if`) evaluated on completed bars, filled
  through the normal order path, with full lifecycle ledger events.
- Trader memory persisted in the checkpoint and handed to the model
  every round; decision/action/fill timestamps recorded separately,
  with stale decision times rejected.
- LLM driver (`arena/driver.py`) with two backends:
  OpenAI-compatible chat-completions APIs, and a file-agent handoff
  with per-decision ids. Single-loop (architecture A) and
  slow-cadence market-view (architecture C) modes; activity levels
  F0--F3 as prompt-only experiment labels.
- Failure policy: LLM errors retry once at the same simulator time,
  then record `LLM_ERROR` and stop. Time never advances without a
  decision.
- Opportunity-capture recording (shown symbols, clear setups) and
  post-run analysis (`arena/analysis.py`): discovered / judged /
  executed within 12 bars, with a missed-reason breakdown.
- Starter personas and configs (momentum, mean-reversion, trend),
  a keys file example with placeholders only, and bundled synthetic
  sample data (five symbols, two days) with a documented bar format
  for bringing your own data.
- QA suite (`tests/qa_arena.py`, 63 checks) covering the REPL,
  sizing, fills, stop/target, plans, memory, checkpoint/resume,
  timestamp recording, extended-hours flags and driver failure
  behavior.
- Documentation: architecture, decision contract, blind-exam
  methodology, risk model, and a recorded synthetic-data demo run.

### Notes

- Research software only: no broker connection, no live data, not
  financial advice. Simulated results -- especially on the bundled
  synthetic data -- are not performance evidence.

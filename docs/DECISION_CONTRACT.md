# Decision contract

The model communicates with the arena through exactly one JSON object
per decision round. This document is the full contract: fields per
action, examples, validation, and what happens when a decision is
rejected. It describes the behavior implemented in `arena/driver.py`
(parsing and execution) and `arena/simulator.py` (validation and
fills); if this document and the code ever disagree, the code wins
and the document is a bug.

## Ground rules

- Reply with **exactly one JSON object**, no other text. The parser
  tolerates a markdown fence and strips surrounding text, and the
  driver re-asks once on unparseable output -- but a clean object is
  the contract, and tolerant parsing is a safety net, not a feature
  to rely on.
- Prices in the decision (entry reference, `stop`, `target`,
  plan `trigger`) must be based on the scan table and held-symbol
  bars in the prompt. The scan price is the symbol's latest
  completed-bar close.
- `reason` is one or two short sentences. The driver truncates it to
  60 characters before recording, so write the point first.
- Every decision is recorded to `decisions.jsonl` **before** it
  executes, with the simulator time at which the model decided.
  Rejected and skipped decisions are part of the record.

## Common fields

| Field | Type | Meaning |
|---|---|---|
| `action` | string, required | `BUY`, `SELL`, `WAIT`, `PLAN` or `CANCEL_PLAN` (case-insensitive; stored upper-cased). Missing or unknown actions are treated as `WAIT`. |
| `symbol` | string | Required for `BUY`/`SELL`. For `PLAN`, the symbol lives inside the `plan` object. |
| `next_check_bars` | int | Bars until the next decision. Clamped to 1--12; defaults to the config's `check_interval_bars` when omitted or falsy. Applies to every action, including `BUY`/`SELL` -- after acting, the clock advances this many bars before the next decision. |
| `reason` | string | Short justification, recorded with the decision (truncated to 60 chars). |
| `memory_update` | object | Partial patch merged into the trader's persistent memory (shallow merge, top-level keys replaced). Applied on every action when present and non-empty. See "Memory" below. |

## BUY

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

| Field | Type | Meaning |
|---|---|---|
| `qty` | `"d_qty"` or int | `"d_qty"` (the default when omitted) asks the simulator to size the trade with the D formula at an estimated budget that leaves slippage headroom under the hard risk cap ($3.20 at the $3.50 baseline tier, $6.50 at the $7.00 loose tier). An explicit integer is used as-is but still subject to every simulator rule. Integer-valued floats (`5.0`) and digit strings (`"5"`) are accepted and converted. |
| `stop` | number, required | Structural stop below the current price. There is no cap on stop distance; a wider stop simply yields fewer shares, and a stop so wide that even one share breaches the budget yields `qty = 0` and no trade. |
| `target` | number, optional | Profit target above the current price. Omit or `null` for no target. |
| `kind` | `DAY` or `SWING` | `DAY` positions auto-close at the last regular-hours bar close (16:00 ET) of the entry day. `SWING` positions may hold overnight; the overnight gap is handled at the next regular-hours open. Any other value is normalized to `DAY`. |

Semantics:

- The fill is at the open of the first bar starting at or after the
  decision time, plus slippage (5 bps regular hours, 20 bps
  extended hours). The model does not get the scan price.
- Whole shares only; cash must cover the fill cost; planned
  stop-loss risk on the **whole position** at the fill price must
  fit `risk_budget`.
- One position per symbol. Buying more of a held symbol is an
  add-to-position and must use the **same stop and same kind** as
  the existing position; it does not count against `max_positions`.
- If `qty` resolves to 0 (stop too far for the budget, or cash too
  low), the buy is skipped, logged, and the next prompt carries
  feedback explaining why. This is a sizing outcome, not an error.

## SELL

```json
{
  "action": "SELL",
  "symbol": "ALPHA",
  "qty": "all",
  "next_check_bars": 3,
  "reason": "Momentum stalled below VWAP; exit and reassess."
}
```

| Field | Type | Meaning |
|---|---|---|
| `qty` | int or `"all"` | Shares to sell. `"all"` or omitted sells the whole position. Partial sells are supported; the remainder keeps its stop, target and kind. |

Semantics:

- Fills at the next bar open minus slippage, same as buys.
- Realized P&L is booked to the fill bar's ET date and counts toward
  that day's `daily_loss_limit` accounting.
- Selling frees cash immediately; there is no settlement wait.
- Selling a symbol with no open position is skipped by the driver
  and logged; it does not reach the simulator as an order.

## WAIT

```json
{
  "action": "WAIT",
  "next_check_bars": 6,
  "reason": "No setup clears the bar; let the scan refresh.",
  "memory_update": {"market_view": "range-bound, leaders stalling"}
}
```

`WAIT` executes nothing and advances the clock by `next_check_bars`.
It is a first-class decision, recorded like any other. Note for
grading: a `WAIT` carries no symbol, so opportunity analysis counts
"saw the setup and waited" as *discovered but not judged* -- see
[BLIND_EXAM_METHODOLOGY.md](BLIND_EXAM_METHODOLOGY.md).

## PLAN

Register a conditional order that the simulator evaluates bar by bar
as time advances. Plans fill on bars that complete after creation;
they are never back-filled from data the trader had not seen.

```json
{
  "action": "PLAN",
  "plan": {
    "kind": "buy_breakout",
    "symbol": "ALPHA",
    "trigger": 41.00,
    "qty": "d_qty",
    "stop": 40.40,
    "target": 42.50,
    "pos_kind": "DAY",
    "note": "Breakout over the morning high on volume."
  },
  "next_check_bars": 6,
  "reason": "Let the breakout trigger decide; no chasing."
}
```

Plan object fields:

| Field | Type | Meaning |
|---|---|---|
| `kind` | string, required | `buy_breakout`, `buy_pullback`, `sell_stop`, `sell_target` or `cancel_if`. |
| `symbol` | string, required | Must be a symbol in the market directory. |
| `trigger` | number, required | Trigger price. Breakout/target plans fire when a completed bar's high reaches it; pullback/stop plans when the low reaches it. |
| `qty` | int, `"d_qty"`, `"all"` | Buy plans: integer or `"d_qty"` (sized at trigger time with the estimated budget). Sell plans: integer, `"all"` or omitted for the whole position. |
| `stop` / `target` | number | For buy plans, the resulting position's stop/target. A buy plan's stop must be below the trigger. |
| `pos_kind` | `DAY` or `SWING` | Kind of the resulting position (buy plans). Validated at creation. |
| `condition` | string | `cancel_if` only: `close_below` (default) or `close_above`, evaluated on completed bar closes. |
| `expires` | unix timestamp | Optional. The plan expires when simulator time passes it. |
| `note` | string | Free text, recorded with the plan. |

Semantics:

- Creation returns a `plan_id` (`plan_1`, `plan_2`, ...). The driver
  logs it and the next prompt's feedback reports success or the
  reject code.
- When a buy/sell plan triggers on a bar, the fill happens through
  the normal order path at the **next** bar open -- the trigger bar
  is information, not a fill price. All hard risk rules apply at
  fill; a plan that breaches them is marked `rejected` with the
  reason recorded in the ledger.
- A sell plan whose position is already gone at trigger time is
  recorded as `plan_rejected` (`no_position_at_trigger`), never
  silently dropped.
- Plan lifecycle events (`plan_created`, `plan_filled`,
  `plan_rejected`, `plan_cancelled`, `plan_expired`) are ledger
  events, so conditional behavior is fully auditable.

## CANCEL_PLAN

```json
{
  "action": "CANCEL_PLAN",
  "plan_id": "plan_3",
  "next_check_bars": 6,
  "reason": "Setup invalidated by the midday reversal."
}
```

Cancels an active plan by id. Cancelling an unknown or already
finished plan returns `plan_not_found` and changes nothing.

## Memory

`memory_update` is a shallow-merged patch into a per-trader JSON
object persisted in the checkpoint and shown in every subsequent
prompt. It is the trader's notebook: market view, watchlist, lessons,
avoid list, pending hypotheses. Rules of thumb:

- Top-level keys are replaced wholesale; there is no deep merge.
  Send the complete new value for any key you update.
- Keep it small and current. Everything in memory is re-sent on
  every decision round, so stale bulk costs context and attention.
- Memory is part of the exam record. What the trader chose to
  remember -- and what it forgot to write down -- is gradeable
  behavior, not private scratch space.
- Under architecture `"C"`, the driver stores the slow loop's market
  view under the `slow_view` key; do not overwrite it from the fast
  loop.

## Validation and reject codes

Two layers validate a decision. The driver handles shape (JSON
parsing, action normalization, qty conversion, `next_check_bars`
clamping). The simulator handles market and risk truth, and rejects
with stable machine-readable codes. A reject is recorded in the
ledger with the original request, returned to the driver, and fed
back into the next prompt -- the model learns the boundary from
feedback, but the boundary does not move.

Order rejects (BUY/SELL):

| Code | Meaning |
|---|---|
| `bad_symbol` / `unknown_symbol` | Missing symbol, or no bar file for it in the market directory. |
| `bad_qty` | Qty is not a positive integer. |
| `bad_stop` / `bad_target` | Stop/target is not a number. |
| `stop_not_below_entry` | Stop is at or above the current completed-bar close. |
| `target_not_above_entry` | Target is at or below the current close. |
| `max_positions` | Already holding the configured maximum (default 5) distinct symbols. |
| `daily_loss_budget` | Today's realized P&L has reached `-daily_loss_limit`; buys are blocked for the rest of the day. |
| `stop_mismatch` / `kind_mismatch` | Add-to-position with a different stop or kind than the open position. |
| `insufficient_cash` | Estimated cost at the current price exceeds cash. |
| `insufficient_cash_at_fill` | Cost at the actual fill price (next open plus slippage) exceeds cash. |
| `stop_risk_exceeded` | Whole-position planned stop-loss risk at the fill price exceeds `risk_budget`. |
| `no_price` | No completed bar yet for the symbol. |
| `no_next_bar` | No future bar to fill on (end of data). |
| `no_position` / `qty_exceeds_position` | SELL without a position, or for more shares than held. |
| `bad_decision_time` | The supplied `decision_time` does not equal the simulator clock. Decisions cannot be back-dated or forward-dated. |

Plan rejects (creation):

| Code | Meaning |
|---|---|
| `bad_plan_kind` | Unknown plan kind, or `pos_kind` not `DAY`/`SWING`. |
| `unknown_symbol` | Plan symbol not in the market directory. |
| `bad_plan_trigger` | Trigger missing or not a number. |
| `bad_plan_stop` | Buy plan stop not a number, or not below the trigger. |

Clock rejects: `bad_bars` (advance by a non-positive number of bars),
`end_of_data` (no bars left), `time_in_past` (`wait_until` before the
current clock). The driver treats `end_of_data` as a clean finish.

## Failure behavior

- Unparseable reply: the driver re-asks once for the same decision
  in the same format. The clock does not move.
- LLM/API failure: retry once at the same simulator time; a second
  consecutive failure records an `LLM_ERROR` decision and stops the
  run for operator review. A flaky API never becomes a free `WAIT`,
  and stop/target processing never happens "while the model was
  down" without a decision boundary.
- The slow loop (architecture `"C"`) is advisory: its failure keeps
  the previous market view and never stops the run.

# Risk model

Risk in the arena is not advice in a prompt; it is arithmetic the
simulator enforces on every order. This document derives the sizing
formula, states exactly when orders are rejected, and defines the
fill and session-flagging model, so results can be interpreted --
and challenged -- on the numbers.

## Parameters

| Parameter | Default | Meaning |
|---|---|---|
| `start_capital` | 500 | Starting cash, in dollars. Whole shares only; no margin, no borrowing, cash never goes negative. |
| `risk_budget` | 3.50 | Maximum planned stop-loss risk per position, in dollars, checked on the whole position at the fill price. |
| `daily_loss_limit` | 12.00 | Maximum realized loss per ET day; once reached, buys are blocked for the rest of that day. |
| `max_positions` | 5 | Maximum distinct symbols held at once. Adding to an existing position does not count as new. |

Two named tiers are used in the examples and prompts: **baseline**
(`risk_budget` 3.50, `daily_loss_limit` 12) and **loose** (7.00 /
24). The tier is recorded explicitly in state (`risk_tier`); any
custom budget is allowed, and a budget at or above 7.00 is treated
as the loose tier for estimated-sizing purposes. Whatever values a
run starts with are frozen into its checkpoint -- resuming with
different values fails rather than quietly changing the exam.

## The D formula (position sizing)

The trader chooses the structural stop; the formula chooses the
size:

```
qty = floor(min(cash / expected_price,
                risk_budget / (expected_price - stop)))
```

Derivation: two independent constraints must both hold.

1. **Cash constraint.** `qty * price <= cash`, so
   `qty <= cash / expected_price`. No margin means the position
   must be fully paid for.
2. **Risk constraint.** If the stop is hit, the planned loss is
   `qty * (expected_price - stop)`, and it must fit the budget:
   `qty <= risk_budget / (expected_price - stop)`.

The binding constraint is whichever is smaller; `floor` keeps whole
shares and guarantees neither constraint is rounded through. There
is deliberately **no per-share stop-distance cap** and **no forced
minimum of one share**: a wide structural stop is a legitimate
choice that simply buys fewer shares, and a stop too wide for the
budget buys zero. Forcing one share "to participate" would break
the risk budget exactly when the setup is worst.

### Worked examples

Baseline tier, cash $500 throughout.

**Risk constraint binds.** Expected price 40.612, stop 40.30,
sizing budget 3.20 (see "estimated budget" below):

```
by_cash = 500 / 40.612        = 12.31
by_risk = 3.20 / (40.612-40.30) = 3.20 / 0.312 = 10.26
qty = floor(min(12.31, 10.26)) = 10
planned risk = 10 * 0.312 = $3.12
```

This is the exact calculation in
[examples/demo_run.md](../examples/demo_run.md), where the fill then
landed at 40.6323 (next-bar open plus 5 bps), for a whole-position
planned risk of `10 * (40.6323 - 40.30) = $3.32`, still inside the
$3.50 hard cap.

**Cash constraint binds.** Expected price 180, stop 179, budget 3.50:

```
by_cash = 500 / 180 = 2.78
by_risk = 3.50 / 1  = 3.50
qty = floor(2.78) = 2        planned risk = $2.00
```

Expensive symbols are cash-limited long before they are
risk-limited at this account size. That is a property of the exam's
capital, not a bug: it is why the scanner's default price filter
caps candidates at $500 and why cheap, liquid symbols dominate
small-account opportunity sets.

**Stop too wide: qty = 0.** Expected price 100, stop 90, budget 3.50:

```
by_risk = 3.50 / 10 = 0.35   qty = floor(0.35) = 0
```

No trade. The correct responses are a tighter *structural* stop (a
real nearer invalidation level, not an arbitrary narrowing to make
the trade fit) or a different symbol. The driver feeds this outcome
back into the next prompt so the model learns the boundary.

**Invalid inputs yield 0, not exceptions.** A stop at or above the
expected price, a non-positive price, or insufficient cash for one
share all return `qty = 0` from the sizing function. Order-level
validation (below) separately rejects malformed orders with explicit
codes.

### Estimated budget vs hard cap

Sizing happens before the fill, at the last completed close; the
fill happens at the next bar's open plus slippage, which is usually
a little higher for a buy. Sizing at the full hard budget would
therefore breach the cap at fill whenever the next open gaps up.
So sizing uses an **estimated budget** with slippage headroom:

- Driver `qty: "d_qty"` sizing: $3.20 at the baseline tier, $6.50
  at the loose tier (for a custom budget below baseline, the budget
  itself).
- Conditional-plan fills: sized at trigger time with the
  simulator's estimated budget -- $6.50 at or above the loose tier,
  otherwise `risk_budget - 0.30` (so $3.20 at baseline).

The **hard cap is always `risk_budget`**, re-checked at the actual
fill price on the whole position. The estimated budget only decides
how many shares to ask for; it never authorizes risk above the cap.
An explicitly sized order (integer `qty`) skips the estimate and is
checked directly against the cap at fill.

## Order validation, in order

A `BUY` is checked against, in sequence: symbol shape and existence;
qty a positive integer; `decision_time` equals the simulator clock;
position-count limit (for a new symbol); daily loss budget; stop and
target numeric, stop below and target above the current close;
add-to-position stop/kind match; estimated cost within cash; a next
bar exists; fill cost within cash; whole-position planned risk
within `risk_budget`. The first failure rejects the order with a
stable code (full table in
[DECISION_CONTRACT.md](DECISION_CONTRACT.md)) and the reject is
written to the ledger with the original request.

Two consequences worth internalizing:

- **Risk is checked at the fill price, not the decision price.** A
  gap-up open can turn a compliant plan into a
  `stop_risk_exceeded` reject. That is the honest outcome: the
  trader does not get yesterday's price for today's decision.
- **Adds are re-risked as a whole.** Adding shares recomputes
  average entry and requires
  `total_qty * (avg_entry - stop) <= risk_budget`. Pyramiding into
  a winner is allowed only while total planned risk stays in
  budget, with the same stop and kind as the original position.

`SELL` validation is lighter -- position exists, qty within the
position, next bar exists -- because exits reduce risk. There is no
short selling: a sell can only close shares actually held.

## Daily loss limit

Realized P&L is booked by ET date of the fill/exit bar. Before any
buy, the simulator checks today's realized P&L: if it is at or below
`-daily_loss_limit`, buys reject with `daily_loss_budget` for the
rest of the day. Sells and exits are never blocked -- the limit
stops new risk, not risk reduction.

Note what this does **not** do: unrealized losses on open positions
do not count toward the limit until realized, and a position opened
today and stopped out tomorrow books its loss tomorrow. The limit
is a realized-loss circuit breaker, not a mark-to-market one, and
reports should describe it that way.

## Fill model

- **Timing.** An order decided at time `T` fills at the open of the
  first bar with `start >= T`. Decisions are made on completed
  bars; fills happen on a bar the trader has not seen.
- **Slippage.** Buys pay `open * (1 + slippage)`, sells receive
  `open * (1 - slippage)`, with slippage 5 bps in regular hours and
  20 bps in extended hours. Example: a regular-hours buy filling on
  a 40.612 open pays `40.612 * 1.0005 = 40.6323`; the same open in
  extended hours would pay `40.612 * 1.002 = 40.6932`.
- **No volume-based partial fills.** The full qty fills at that one
  price. At exam account sizes this is a reasonable simplification,
  but it means the model says nothing about market impact -- do not
  extrapolate fill quality to large size.
- **Zero-volume bars still fill** at their open, flagged (below).
  Extended-hours data from real vendors is full of zero-volume bars;
  banning those fills outright would change the exam, so they are
  flagged and scored separately instead.

## Stop, target and day-close exits

Exits are processed bar by bar as the clock advances, on completed
bars after the entry bar:

- **Stop hit** (bar low at or below stop): exit at the stop, or at
  the bar open if the bar gapped below the stop. Gap risk is real
  and is charged to the trader.
- **Target hit** (bar high at or above target): exit at the target,
  or at the open if the bar gapped above it.
- **Same-bar tie** (low hits stop and high hits target in one bar):
  the stop wins. Intrabar order is unknowable from 5-minute bars;
  the fixed, public, pessimistic rule keeps grading honest.
- **DAY auto-close**: `DAY` positions exit at the last
  regular-hours bar close of the entry day, minus 5 bps slippage.
  `SWING` positions hold overnight; there are no fabricated
  overnight fills, and the next session's gap is handled by the
  normal stop/target logic at real bar prices.

Exit events record reason (`exit_stop`, `exit_target`,
`exit_day_close`), price, session, realized P&L and the position's
entry/stop/target/kind, so every exit can be audited against the
decision that created the position.

## Session flags and reliability

Every fill records:

| Field | Meaning |
|---|---|
| `session` | `PRE` (04:00--09:30 ET), `RTH` (09:30--16:00), `ATH` (16:00--20:00), derived from the fill bar's start time. |
| `slippage_bps` | 5 for `RTH`, 20 otherwise. |
| `zero_volume` | True when the fill bar reported zero volume. |
| `reliable` | True only for regular-hours fills with volume > 0. |

Extended-hours trading is allowed -- some strategies live there --
but `reliable: false` fills must be reported separately from
regular-hours results. A strategy whose edge exists only in
zero-volume extended-hours fills has demonstrated an artifact of
the data, not an edge. The `stats` REPL action summarizes fill
counts by session, zero-volume count and reliable count for exactly
this audit.

## What the risk model does not cover

- **Correlation and concentration** beyond the position-count cap:
  five positions in five highly correlated symbols are five
  separate budgets. Exam designers who care should constrain the
  universe or the persona, and say so.
- **Liquidity and impact**: no partial fills, no spread beyond the
  fixed slippage, no borrow or corporate-action handling.
- **Overnight and halt risk** beyond gap-at-open exits on real bars.
- **Model risk**: the budget bounds planned loss per position, not
  the number of losing positions in a row. The daily loss limit is
  the only aggregate brake, and it is realized-only.

These are stated plainly so that nobody mistakes a controlled exam
for a production risk system. Within its stated scope -- completed
bars, next-open fills, hard per-position and per-day budgets -- the
model is exact, and every number in a report can be traced to a
ledger event.

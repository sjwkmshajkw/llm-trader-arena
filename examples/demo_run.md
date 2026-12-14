# Demo run on synthetic data

A real, recorded run of the simulator REPL against the bundled
sample data, so you can see the exact shapes of requests and
responses before wiring up a model.

> **Synthetic data.** The five sample symbols (`QQQ`, `ALPHA`,
> `BETA`, `GAMMA`, `DELTA`) are deterministic trend-plus-sine-wave
> paths generated for this repository. They are not real securities,
> not real market data, and the P&L below is an arithmetic
> consequence of a made-up price path. It demonstrates mechanics
> only and is **not** evidence about any strategy, model or market,
> and not a promise of returns.

## Command

From the repository root:

```bash
printf '%s\n' \
  '{"action":"advance","bars":100}' \
  '{"action":"scan","top_n":5}' \
  '{"action":"view","symbol":"ALPHA","bars":6}' \
  '{"action":"qty_calc","symbol":"ALPHA","stop":40.30,"risk_budget":3.2}' \
  '{"action":"buy","symbol":"ALPHA","qty":10,"stop":40.30,"target":41.20,"kind":"DAY"}' \
  '{"action":"advance","bars":12}' \
  '{"action":"sell","symbol":"ALPHA","qty":10}' \
  '{"action":"status"}' \
  '{"action":"stats"}' \
  '{"action":"exit"}' \
  | python3 arena/simulator.py --session-dir sessions/demo \
      --trader-id demo --market-dir sample_data
```

The simulator answers with one JSON object per line: a `ready`
banner, then one response per action, each merged with the current
state summary (`now_et`, `cash`, `open_positions`, risk parameters,
and so on). The excerpts below are trimmed to the fields that
matter; values are exactly as returned.

## What happened

**Start.** The clock opens at the sample window start with the
default $500 capital:

```json
{"ok": true, "event": "ready", "now_et": "2024-01-02 04:00:00 EST",
 "cash": 500.0, "open_positions": 0, "risk_budget": 3.5,
 "daily_loss_limit": 12.0, "start_capital": 500.0, "benchmark": "QQQ"}
```

**Advance 100 bars.** Each bar is 5 minutes; 100 bars from 04:00 ET
lands at 12:20 ET, regular hours, with every advanced bar complete:

```json
{"ok": true, "action": "advance", "events": [],
 "now_et": "2024-01-02 12:20:00 EST", "cash": 500.0}
```

**Scan.** The full synthetic universe is five symbols. Categories
rank the same features different ways; note the scanner only
surfaces candidates, it does not recommend a trade:

```json
{"ok": true, "action": "scan", "universe_scanned": 5,
 "asof_et": "2024-01-02 12:20:00 EST",
 "categories": {
   "momentum":     ["DELTA 14.8869 mom5 +0.91%", "QQQ 402.2096 +0.12%",
                    "BETA 24.8132 +0.10%", "GAMMA 61.4225 -0.01%",
                    "ALPHA 40.6120 -0.06%"],
   "rel_strength": ["GAMMA day +1.20%", "DELTA +0.90%", "ALPHA +0.65%",
                    "QQQ +0.11%", "BETA -0.47%"],
   "vwap_reclaim": ["GAMMA", "BETA", "DELTA", "QQQ"],
   "reversal": [], "oversold": []},
 "top_combined": ["DELTA", "QQQ", "BETA", "GAMMA", "ALPHA"]}
```

(Each category entry in the real response is a full feature object
-- price, day return, relative strength, momentum, relative volume,
gap, VWAP position, day range position, day high/low, volume, bar
time. They are abbreviated to one line each here.)

**View ALPHA.** Last 6 completed bars, plus the full-day
regular-hours high/low computed from completed bars only:

```json
{"ok": true, "action": "view", "symbol": "ALPHA", "bar_count": 6,
 "today_rth_high": 40.8983, "today_rth_low": 40.2859,
 "bars": ["... [1704215700, 40.6067, 40.677, 40.5417, 40.612, 374997]"]}
```

Bars are `[start_unix_utc, open, high, low, close, volume]`. The
latest completed close is 40.612 -- the price any stop/target
decision must be based on.

**Size the trade.** With a structural stop at 40.30 and the
estimated sizing budget of $3.20 (slippage headroom under the $3.50
hard cap), the D formula gives:

```json
{"ok": true, "action": "qty_calc", "symbol": "ALPHA",
 "expected_price": 40.612, "stop": 40.3, "per_share_risk": 0.312,
 "qty": 10, "planned_risk": 3.12, "cash": 500.0}
```

`floor(min(500/40.612, 3.20/0.312)) = floor(min(12.31, 10.26)) = 10`
shares, $3.12 planned risk. See
[docs/RISK_MODEL.md](../docs/RISK_MODEL.md) for the derivation.

**Buy 10 ALPHA, DAY, stop 40.30, target 41.20.** The fill is the
next bar's open plus 5 bps regular-hours slippage -- not the scan
price:

```json
{"ok": true, "action": "buy",
 "fill": {"type": "fill_buy", "symbol": "ALPHA", "qty": 10,
          "price": 40.6323, "fill_time_et": "2024-01-02 12:20:00 EST",
          "session": "RTH", "slippage_bps": 5, "zero_volume": false,
          "reliable": true, "cost": 406.3231, "stop": 40.3,
          "target": 41.2, "kind": "DAY", "cash_after": 93.6769}}
```

Whole-position planned risk at the fill price is
`10 * (40.6323 - 40.30) = $3.32`, inside the $3.50 cap, so the
order fills. Had the next open gapped far enough to push planned
risk over $3.50, the same order would have rejected with
`stop_risk_exceeded`.

**Advance 12 bars** (one hour, to 13:20 ET). No stop, target or
plan events fire on the synthetic path:

```json
{"ok": true, "action": "advance", "events": [],
 "now_et": "2024-01-02 13:20:00 EST", "cash": 93.6769,
 "open_positions": 1}
```

**Sell all 10.** Next-bar open minus 5 bps:

```json
{"ok": true, "action": "sell",
 "fill": {"type": "fill_sell", "symbol": "ALPHA", "qty": 10,
          "price": 40.9575, "fill_time_et": "2024-01-02 13:20:00 EST",
          "session": "RTH", "slippage_bps": 5, "zero_volume": false,
          "reliable": true, "proceeds": 409.5751,
          "realized_pnl": 3.2521, "closed": true,
          "remaining_qty": 0, "cash_after": 503.2521}}
```

**Status and stats.** The round trip is in the ledger, both fills
are regular-hours and reliable, and the day's realized P&L is
booked:

```json
{"ok": true, "action": "status", "cash": 503.2521,
 "open_positions": 0, "daily_pnl": {"2024-01-02": 3.2521},
 "fills": 2,
 "ledger_tail": ["session_start", "advance", "fill_buy",
                 "advance", "fill_sell"]}
{"ok": true, "action": "stats", "fill_events": 2,
 "zero_volume_fills": 0, "reliable_fills": 2,
 "by_session": {"RTH": 2}}
```

## Files the run leaves behind

Under `sessions/demo/`:

- `checkpoint.json` -- full state (format `arena-sim-1`), written
  after every action; re-running with `--resume` continues from
  13:20 ET with the same cash, ledger and risk parameters.
- `ledger.jsonl` -- session start, advances and both fills, each
  with sequence number and action/fill timestamps.
- `scans.jsonl` -- the symbols the scan showed, and when.
- `opportunities.jsonl` -- clear setups recorded during the scan,
  ready for `python3 -m arena.analysis sessions/demo`.

## Reading this demo honestly

The synthetic ALPHA path drifts upward by construction, so a long
position held for an hour "made" $3.25. On a differently-seeded
sine wave the same actions lose money. Nothing here validates a
strategy; what it validates is the machinery -- completed-bar
visibility, scanner categories, D-formula sizing, next-open fills
with slippage, session/reliability flags, and an audit trail that
reconstructs every step. For methodology on running a comparison
that means something, see
[docs/BLIND_EXAM_METHODOLOGY.md](../docs/BLIND_EXAM_METHODOLOGY.md).

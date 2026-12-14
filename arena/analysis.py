#!/usr/bin/env python3
"""Opportunity-capture analysis for one trader session.

Reads opportunities.jsonl, scans.jsonl, decisions.jsonl and
ledger.jsonl (falling back to checkpoint.json's ledger) from a session
dir and reports whether the trader discovered, judged and executed
each clear setup the scanner recorded, with a missed-reason breakdown.

Window: an opportunity counts as discovered / judged / executed if the
corresponding event happens within 12 bars (1 hour) after it appears.
- discovered: the symbol appears in a scan the trader was shown.
- judged: a decision references the symbol (BUY / SELL / PLAN on it).
  A WAIT carries no symbol, so it cannot be attributed to a setup;
  "discovered but not judged" therefore also covers "saw it and waited".
- executed: a fill_buy for the symbol in the window.
- missed reasons: not discovered / discovered but not judged /
  judged but rejected by the simulator (with the reject code) /
  judged but not filled (no reject record; e.g. a plan that never
  triggered or a qty=0 skip).

Usage: python3 -m arena.analysis <session_dir> [--json]
Prints a human summary; with --json also writes
opportunity_report.json into the session dir and prints the JSON.
"""

import bisect
import json
import os
import sys
from collections import Counter, defaultdict

WINDOW_BARS = 12
BAR_SECONDS = 300
WINDOW_SECS = WINDOW_BARS * BAR_SECONDS

REJECT_REASON = {
    "insufficient_cash": "insufficient cash / capital tied up in positions",
    "insufficient_cash_at_fill": "insufficient cash / capital tied up in positions",
    "daily_loss_budget": "daily loss budget exhausted",
    "max_positions": "max open positions reached",
    "stop_risk_exceeded": "per-trade risk budget exceeded",
    "no_next_bar": "no next bar available",
}


def load_jsonl(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def analyze(session_dir):
    opps = load_jsonl(os.path.join(session_dir, "opportunities.jsonl"))
    scans = load_jsonl(os.path.join(session_dir, "scans.jsonl"))
    decisions = load_jsonl(os.path.join(session_dir, "decisions.jsonl"))
    ledger = load_jsonl(os.path.join(session_dir, "ledger.jsonl"))
    if not ledger:
        cp = os.path.join(session_dir, "checkpoint.json")
        if os.path.exists(cp):
            with open(cp) as f:
                ledger = json.load(f).get("ledger", [])

    # Index scans by symbol -> sorted times shown.
    scan_times = defaultdict(list)
    for s in scans:
        t = s.get("time")
        if t is None:
            continue
        for sym in s.get("symbols", []) or []:
            scan_times[sym].append(t)
    for v in scan_times.values():
        v.sort()

    # Decisions by symbol -> sorted decision times.
    dec_times = defaultdict(list)
    for d in decisions:
        sym = d.get("symbol")
        t = d.get("decision_time")
        if sym and isinstance(t, (int, float)):
            dec_times[sym].append(t)
    for v in dec_times.values():
        v.sort()

    # Fills by symbol -> sorted fill times.
    fill_times = defaultdict(list)
    for e in ledger:
        if e.get("type") == "fill_buy":
            sym = e.get("symbol")
            t = e.get("fill_time")
            if sym and isinstance(t, (int, float)):
                fill_times[sym].append(t)
    for v in fill_times.values():
        v.sort()

    # Rejects by symbol -> [(time, code, detail)].
    rejects = defaultdict(list)
    for e in ledger:
        if e.get("type") == "reject":
            req = e.get("request") or {}
            sym = req.get("symbol")
            t = e.get("action_time")
            if sym and isinstance(t, (int, float)):
                rejects[sym].append((t, e.get("code"), e.get("detail", "")))
    for v in rejects.values():
        v.sort()

    def in_window(times, t0):
        i = bisect.bisect_left(times, t0)
        return i < len(times) and times[i] <= t0 + WINDOW_SECS

    rows = []
    for o in opps:
        t0 = o.get("time")
        sym = o.get("symbol")
        kind = o.get("kind")
        if t0 is None or not sym:
            continue
        discovered = in_window(scan_times.get(sym, []), t0)
        judged = in_window(dec_times.get(sym, []), t0)
        executed = in_window(fill_times.get(sym, []), t0)
        reason = None
        if not executed:
            if not discovered:
                reason = "not discovered"
            elif not judged:
                reason = "discovered but not judged"
            else:
                rej = [r for r in rejects.get(sym, [])
                       if t0 <= r[0] <= t0 + WINDOW_SECS]
                if rej:
                    code = rej[0][1]
                    reason = "rejected: %s (%s)" % (code, REJECT_REASON.get(code, ""))
                else:
                    reason = "judged but not filled (no reject record; plan may not have triggered, or qty=0 skip)"
        rows.append({
            "time_et": o.get("time_et"), "date": o.get("date"),
            "symbol": sym, "kind": kind, "price": o.get("price"),
            "strength": o.get("strength"),
            "discovered": discovered, "judged": judged,
            "executed": executed, "missed_reason": reason,
        })

    total = len(rows)
    n_disc = sum(1 for r in rows if r["discovered"])
    n_judged = sum(1 for r in rows if r["judged"])
    n_exec = sum(1 for r in rows if r["executed"])
    by_kind = Counter(r["kind"] for r in rows)
    exec_by_kind = Counter(r["kind"] for r in rows if r["executed"])
    missed = Counter(r["missed_reason"] for r in rows if r["missed_reason"])
    missed_list = [r for r in rows if r["missed_reason"]]

    return {
        "session_dir": session_dir,
        "window_bars": WINDOW_BARS,
        "total_opportunities": total,
        "discovered": n_disc, "judged": n_judged, "executed": n_exec,
        "discovered_rate": (round(n_disc / total, 3) if total else None),
        "judge_rate": (round(n_judged / total, 3) if total else None),
        "execution_rate": (round(n_exec / total, 3) if total else None),
        "by_kind": dict(by_kind),
        "executed_by_kind": dict(exec_by_kind),
        "missed_reasons": dict(missed),
        "missed": missed_list,
    }


def main():
    if len(sys.argv) < 2:
        print("usage: python3 -m arena.analysis <session_dir> [--json]", file=sys.stderr)
        return 2
    session_dir = sys.argv[1]
    as_json = "--json" in sys.argv[2:]
    rep = analyze(session_dir)
    t = rep["total_opportunities"]
    print("Opportunity-capture analysis: %s" % session_dir)
    print("opportunities %d, discovered %d (%.0f%%), judged %d (%.0f%%), executed %d (%.0f%%)" % (
        t, rep["discovered"], (rep["discovered_rate"] or 0) * 100,
        rep["judged"], (rep["judge_rate"] or 0) * 100,
        rep["executed"], (rep["execution_rate"] or 0) * 100))
    if rep["by_kind"]:
        print("by kind: %s" % ", ".join(
            "%s %d (executed %d)" % (k, v, rep["executed_by_kind"].get(k, 0))
            for k, v in sorted(rep["by_kind"].items())))
    if rep["missed_reasons"]:
        print("missed reasons:")
        for reason, n in rep["missed_reasons"].most_common():
            print("  %s: %d" % (reason, n))
    if as_json:
        out = os.path.join(session_dir, "opportunity_report.json")
        with open(out, "w") as f:
            json.dump(rep, f, ensure_ascii=False, indent=2)
        print("report written to %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

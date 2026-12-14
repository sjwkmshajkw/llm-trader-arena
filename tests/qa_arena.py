#!/usr/bin/env python3
"""QA for the arena simulator, run against the bundled sample_data.

Tests: REPL start, view, D-formula qty_calc, buy/sell, advance,
stop/target, scan, plans, memory, checkpoint/resume, timestamp
recording, extended-hours fill flags, driver prompt formatting, and
the driver's no-advance-on-LLM-error rule.
Prints PASS/FAIL per check and a summary. Exits 0 iff all pass.

Usage: python3 tests/qa_arena.py   (from the repository root)
"""
import json
import subprocess
import sys
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIM = os.path.join(_ROOT, "arena", "simulator.py")
DRIVER = os.path.join(_ROOT, "arena", "driver.py")
SESS = os.path.join(_ROOT, "sessions", "qa_arena")
MARKET = os.environ.get("ARENA_MARKET_DIR",
                        os.path.join(_ROOT, "sample_data"))

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(detail) if detail else ""))


class Repl:
    def __init__(self, trader_id, extra_args=None):
        cmd = [sys.executable, SIM, "--session-dir", os.path.join(SESS, trader_id),
               "--trader-id", trader_id, "--market-dir", MARKET]
        if extra_args:
            cmd += extra_args
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.ready = self._read()

    def _read(self):
        line = self.p.stdout.readline()
        return json.loads(line) if line else {}

    def send(self, obj):
        self.p.stdin.write(json.dumps(obj) + "\n")
        self.p.stdin.flush()
        return self._read()

    def close(self):
        try:
            self.send({"action": "exit"})
        except Exception:
            pass
        self.p.wait(timeout=10)


def main():
    import shutil
    if os.path.exists(SESS):
        shutil.rmtree(SESS)

    # 1. Start session
    r = Repl("qa1")
    check("repl ready", r.ready.get("ok") is True, r.ready.get("event"))
    check("start cash 500", abs(r.ready.get("cash", 0) - 500.0) < 1e-9, r.ready.get("cash"))
    check("risk_budget default 3.5", r.ready.get("risk_budget") == 3.5)
    check("risk_tier baseline", r.ready.get("risk_tier") == "baseline" and r.ready.get("loose") is False)
    check("freq_mode F0", r.ready.get("freq_mode") == "F0")

    # 1b. Advance 100 bars to mid-RTH day 1 so completed bars exist
    # (at the 04:00 window start no bar has completed yet).
    adv0 = r.send({"action": "advance", "bars": 100})
    check("advance to midday ok", adv0.get("ok") is True, adv0.get("now_et"))

    # 2. View QQQ (120 bars default)
    v = r.send({"action": "view", "symbol": "QQQ", "bars": 24})
    check("view ok", v.get("ok") is True, v.get("bar_count"))
    check("view has today_rth fields", "today_rth_high" in v and "prev_rth_close" in v)
    check("view bars <= 24", v.get("bar_count", 999) <= 24)

    # 3. D qty_calc: QQQ sample price (~400) is unaffordable on $500
    # with a $10 stop distance -> qty 0
    q = r.send({"action": "qty_calc", "symbol": "QQQ", "stop": 390.0})
    check("qty_calc ok", q.get("ok") is True, q)
    check("QQQ qty 0 (unaffordable at sample price)", q.get("qty") == 0, q.get("qty"))

    # 4. D qty_calc on a cheaper symbol (ALPHA, sample price ~40).
    # stop $0.50 below the price so D qty is non-zero.
    q2 = r.send({"action": "view", "symbol": "ALPHA", "bars": 1})
    alpha_px = q2["bars"][-1][4] if q2.get("ok") and q2.get("bars") else None
    check("ALPHA view ok", alpha_px is not None, alpha_px)
    alpha_stop = round(alpha_px - 0.50, 2) if alpha_px else 10.0
    # Use the $3.20 estimated budget for sizing (per task brief: $3.20
    # estimated, $3.50 hard cap; the $0.30 headroom absorbs fill slippage).
    q2 = r.send({"action": "qty_calc", "symbol": "ALPHA", "stop": alpha_stop,
                 "risk_budget": 3.20})
    check("ALPHA qty_calc ok", q2.get("ok") is True, q2)
    if q2.get("ok"):
        # qty = floor(min(500/price, 3.20/(price-stop)))
        px = q2["expected_price"]
        expect = int(min(500.0 / px, 3.20 / (px - alpha_stop))) if px > alpha_stop else 0
        check("D formula qty correct", q2["qty"] == expect,
              "got %s expect %s px %s stop %s" % (q2["qty"], expect, px, alpha_stop))
        check("D qty non-zero", q2["qty"] > 0, q2["qty"])

    # 5. Buy with qty from D formula; reject qty that breaches risk.
    # decision_time must be the CURRENT sim time ; an earlier version passed r.ready["now"] (04:00) for a midday fill, which the sim
    # now rightly rejects with bad_decision_time.
    now_now = r.send({"action": "status"})["now"]
    if q2.get("ok") and q2["qty"] > 0:
        b = r.send({"action": "buy", "symbol": "ALPHA", "qty": q2["qty"],
                    "stop": alpha_stop, "target": 9999.0, "kind": "DAY",
                    "decision_time": now_now})
        check("buy ok", b.get("ok") is True, b.get("error", ""))
        if b.get("ok"):
            f = b["fill"]
            check("fill has decision_time", "decision_time" in f, sorted(f.keys()))
            check("fill has reliable flag", "reliable" in f, f.get("reliable"))
            check("fill session present", f.get("session") in ("PRE", "RTH", "ATH"))
            # Sell it back
            s = r.send({"action": "sell", "symbol": "ALPHA", "qty": q2["qty"],
                        "decision_time": now_now})
            check("sell ok", s.get("ok") is True, s.get("error", ""))
    else:
        check("buy skipped (qty 0)", False, "ALPHA qty was 0, cannot test buy/sell")

    # 6. Risk rejection: qty affordable in cash but breaching the $3.50
    # risk budget must be rejected with stop_risk_exceeded.
    # With stop $0.50 below price, qty 8 risks 8*0.50=$4.00 > $3.50
    # and costs 8*px (~$320) < $500, so the risk check (not cash) fires.
    bad = r.send({"action": "buy", "symbol": "ALPHA", "qty": 8, "stop": alpha_stop, "kind": "DAY"})
    check("oversize buy rejected", bad.get("ok") is False and bad.get("error") == "stop_risk_exceeded",
          bad.get("error"))

    # 6b. NO per-share stop-distance cap.
    # Distance $3.30 is over the old $3.20 cap, but the total risk for
    # qty 1 is $3.30 <= $3.50, so qty_calc gives 1 and the buy succeeds.
    # The $3.50 total-risk cap still governs (see the oversize test above).
    qcap = r.send({"action": "qty_calc", "symbol": "ALPHA", "stop": round(alpha_px - 3.30, 2)})
    check("no per-share cap: qty 1", qcap.get("ok") is True and qcap.get("qty") == 1, qcap)
    bcap = r.send({"action": "buy", "symbol": "ALPHA", "qty": 1,
                   "stop": round(alpha_px - 3.30, 2), "kind": "DAY"})
    check("no per-share cap: buy ok", bcap.get("ok") is True, bcap.get("error"))
    if bcap.get("ok"):
        s_cap = r.send({"action": "sell", "symbol": "ALPHA", "qty": 1})
        check("sell after cap-test buy", s_cap.get("ok") is True, s_cap.get("error", ""))

    # 6c. PRE buys are ALLOWED (the PRE
    # buy ban was removed). The fill is flagged PRE + unreliable.
    rpre = Repl("qa_pre")
    rpre.send({"action": "advance", "bars": 2})
    vpre = rpre.send({"action": "view", "symbol": "ALPHA", "bars": 1})
    pre_px = vpre["bars"][-1][4] if vpre.get("ok") and vpre.get("bars") else None
    if pre_px is not None:
        bpre = rpre.send({"action": "buy", "symbol": "ALPHA", "qty": 1,
                          "stop": round(pre_px - 0.50, 2), "kind": "DAY"})
        check("PRE buy allowed, flagged PRE + unreliable",
              bpre.get("ok") is True and bpre.get("fill", {}).get("session") == "PRE"
              and bpre.get("fill", {}).get("reliable") is False,
              bpre.get("error") or bpre.get("fill"))
    else:
        check("PRE buy allowed, flagged PRE + unreliable", False, "no PRE bar for ALPHA")
    rpre.close()

    # 6d. driver fmt_bars must label bars in ET, not UTC.
    try:
        import importlib.util
        _spec = importlib.util.spec_from_file_location(
            "arena_driver_qa", DRIVER)
        _drv = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_drv)
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI
        _ts = int(_dt(2024, 1, 2, 9, 30, tzinfo=_ZI("America/New_York")).timestamp())
        _out = _drv.fmt_bars([[_ts, 40.0, 41.0, 39.0, 40.0, 1000]])
        check("fmt_bars is ET", _out.startswith("01-02 09:30"), _out)
    except Exception as _e:
        check("fmt_bars is ET", False, str(_e))

    # 6e. driver must not advance the clock on LLM error.
    _src = open(DRIVER).read()
    _i = _src.find("LLM error #")
    _seg = _src[_i:_i + 1500] if _i >= 0 else ""
    check("LLM-error block has no advance()",
          'sim.send({"action": "advance"' not in _seg and _i >= 0, "")
    check("LLM-error block records LLM_ERROR",
          "LLM_ERROR" in _seg, "")

    # 6f. Kind normalization sinks into the simulator: an
    # invalid kind ("buy") must be treated as DAY, not rejected.
    now_now = r.send({"action": "status"})["now"]
    kb = r.send({"action": "buy", "symbol": "ALPHA", "qty": 1,
                 "stop": round(alpha_px - 0.50, 2), "target": 9999.0,
                 "kind": "buy", "decision_time": now_now})
    check("kind normalized to DAY", kb.get("ok") is True and kb.get("fill", {}).get("kind") == "DAY",
          kb.get("error", ""))
    if kb.get("ok"):
        s2 = r.send({"action": "sell", "symbol": "ALPHA", "qty": 1,
                     "decision_time": r.send({"action": "status"})["now"]})
        check("sell after kind-normalized buy", s2.get("ok") is True, s2.get("error", ""))

    # 6g. A buy_breakout plan fires on the next completed bar
    # whose high crosses the trigger and fills at the NEXT bar open.
    vq = r.send({"action": "view", "symbol": "ALPHA", "bars": 1})
    trig_px = vq["bars"][-1][4] if vq.get("ok") and vq.get("bars") else None
    if trig_px is not None:
        trig = round(trig_px - 1.00, 2)  # far below the next bar's high
        pl2 = r.send({"action": "plan", "plan": {"kind": "buy_breakout", "symbol": "ALPHA",
                                                 "trigger": trig, "qty": 1,
                                                 "stop": round(trig - 0.50, 2), "target": 9999.0,
                                                 "pos_kind": "DAY", "note": "qa fires"}})
        check("plan for trigger test created", pl2.get("ok") is True, pl2.get("error", ""))
        r.send({"action": "advance", "bars": 2})
        pls2 = r.send({"action": "plans"})
        st2 = r.send({"action": "status"})
        check("plan fired and filled", pls2.get("ok") is True and len(pls2.get("plans", [])) == 0
              and "ALPHA" in st2.get("positions", {}), st2.get("positions", {}))
        if "ALPHA" in st2.get("positions", {}):
            s3 = r.send({"action": "sell", "symbol": "ALPHA", "qty": st2["positions"]["ALPHA"]["qty"],
                         "decision_time": st2["now"]})
            check("sell after plan fill", s3.get("ok") is True, s3.get("error", ""))
    else:
        check("plan fired and filled", False, "no ALPHA bar")

    # 6h. DAY positions auto-close at 16:00 ET on the last RTH
    # bar close. Buy a DAY position with a wide stop (distance $3.00,
    # total risk $3.00 inside the $3.50 budget) so it survives until the close.
    now_now = r.send({"action": "status"})["now"]
    vq2 = r.send({"action": "view", "symbol": "ALPHA", "bars": 1})
    day_px = vq2["bars"][-1][4] if vq2.get("ok") and vq2.get("bars") else None
    if day_px is not None:
        bd = r.send({"action": "buy", "symbol": "ALPHA", "qty": 1,
                     "stop": round(day_px - 3.00, 2), "target": 9999.0, "kind": "DAY",
                     "decision_time": now_now})
        check("DAY buy ok", bd.get("ok") is True, bd.get("error", ""))
        r.send({"action": "advance", "bars": 60})
        st3 = r.send({"action": "status"})
        tail = st3.get("ledger_tail", [])
        check("DAY closed at 16:00", "ALPHA" not in st3.get("positions", {}) and
              any(e.get("type") == "exit_day_close" for e in tail), st3.get("positions", {}))
    else:
        check("DAY closed at 16:00", False, "no ALPHA bar")

    # 6i. wait_until / stats / inject_candidates (, ).
    st4 = r.send({"action": "status"})
    wu = r.send({"action": "wait_until", "time": st4["now"] + 1800})
    check("wait_until moves clock", wu.get("ok") is True and wu.get("now", 0) == st4["now"] + 1800,
          wu.get("now_et"))
    st5 = r.send({"action": "stats"})
    check("stats ok", st5.get("ok") is True and isinstance(st5.get("fill_events"), int) and st5.get("fill_events", 0) >= 1,
          st5)
    inj = r.send({"action": "inject_candidates", "candidates": [{"symbol": "ALPHA", "price": 40.0}]})
    check("inject_candidates ok", inj.get("ok") is True and inj.get("count") == 1, inj)

    # 7. Advance 6 bars (30 min)
    a = r.send({"action": "advance", "bars": 6})
    check("advance ok", a.get("ok") is True, a.get("error", ""))
    check("advance moved clock", a.get("now", 0) > r.ready["now"], a.get("now_et"))

    # 8. Memory set/get
    m = r.send({"action": "memory_set", "memory": {"view": "bullish", "watch": ["QQQ", "TQQQ"]}})
    check("memory_set ok", m.get("ok") is True and m["memory"].get("view") == "bullish")
    m2 = r.send({"action": "memory_get"})
    check("memory_get ok", m2.get("memory", {}).get("watch") == ["QQQ", "TQQQ"])

    # 9. Plan: buy_breakout on QQQ above a high trigger (should not fire immediately)
    # Stop 0.50 below the trigger, so the plan is valid but never fires.
    pl = r.send({"action": "plan", "plan": {"kind": "buy_breakout", "symbol": "QQQ",
                                            "trigger": 999999.0, "qty": "d_qty",
                                            "stop": 999998.5, "note": "qa never fires"}})
    check("plan created", pl.get("ok") is True and pl.get("plan_id"), pl)
    pls = r.send({"action": "plans"})
    check("plans list", pls.get("ok") is True and len(pls.get("plans", [])) == 1)
    if pl.get("plan_id"):
        c = r.send({"action": "cancel_plan", "plan_id": pl["plan_id"]})
        check("plan cancelled", c.get("ok") is True)

    # 10. Decision record with driver-supplied decision_time (must be
    # the CURRENT sim time) and a stale one must be rejected.
    now10 = r.send({"action": "status"})["now"]
    d = r.send({"action": "decision", "record": {"trader_id": "qa1", "action": "WAIT",
                                                 "reason": "qa wait", "decision_time": now10}})
    check("decision recorded", d.get("ok") is True and d.get("decisions") == 1, d)
    dw = r.send({"action": "decision", "record": {"trader_id": "qa1", "action": "WAIT",
                                                  "reason": "qa stale", "decision_time": r.ready["now"]}})
    check("stale decision_time rejected", dw.get("ok") is False and dw.get("error") == "bad_decision_time",
          dw.get("error", ""))
    cash_before_resume = r.send({"action": "status"})["cash"]
    r.close()

    # 11. Checkpoint/resume
    r2 = Repl("qa1", extra_args=["--resume"])
    check("resume ok", r2.ready.get("ok") is True, r2.ready.get("event"))
    # cash after resume must equal the cash before close to the
    # cent (the old < $50 tolerance against $500 proved nothing).
    check("resume cash preserved", abs(r2.ready.get("cash", -1) - cash_before_resume) < 0.01,
          (r2.ready.get("cash"), cash_before_resume))
    m3 = r2.send({"action": "memory_get"})
    check("memory survives resume", m3.get("memory", {}).get("view") == "bullish", m3.get("memory"))
    r2.close()

    # 11b. --resume with a different risk budget must fail
    # loudly instead of silently ignoring the new flag.
    r2b = Repl("qa1", extra_args=["--resume", "--risk-budget", "7.0"])
    check("resume param mismatch errors",
          r2b.ready.get("ok") is False and r2b.ready.get("error") == "resume_param_mismatch",
          r2b.ready)
    r2b.close()

    # 12. Loose risk budget config
    r3 = Repl("qa_loose", extra_args=["--risk-budget", "7.0", "--daily-loss-limit", "24.0",
                                       "--freq-mode", "F2", "--architecture", "A"])
    check("loose config", r3.ready.get("risk_budget") == 7.0 and r3.ready.get("daily_loss_limit") == 24.0)
    check("loose risk_tier", r3.ready.get("risk_tier") == "loose" and r3.ready.get("loose") is True)
    # Advance the loose REPL to midday too (it starts at 04:00 with no bars).
    r3.send({"action": "advance", "bars": 100})
    q3 = r3.send({"action": "qty_calc", "symbol": "ALPHA", "stop": alpha_stop})
    if q3.get("ok"):
        px = q3["expected_price"]
        expect = int(min(500.0 / px, 7.0 / (px - alpha_stop))) if px > alpha_stop else 0
        check("loose D qty uses 7.0", q3["qty"] == expect,
              "got %s expect %s px %s" % (q3["qty"], expect, px))
    r3.close()

    # 13. Scan over the sample universe.
    # Advance to midday first so completed bars exist.
    r4 = Repl("qa_scan")
    adv4 = r4.send({"action": "advance", "bars": 100})
    check("scan repl advanced", adv4.get("ok") is True, adv4.get("now_et"))
    import time
    t0 = time.time()
    s = r4.send({"action": "scan", "top_n": 10})
    dt = time.time() - t0
    check("scan ok", s.get("ok") is True, "%.1fs" % dt)
    if s.get("ok"):
        check("scan universe == sample symbols", s.get("universe_scanned", 0) >= 3, s.get("universe_scanned"))
        cats = s.get("categories", {})
        check("scan has momentum cat", len(cats.get("momentum", [])) > 0)
        check("scan top_combined", len(s.get("top_combined", [])) > 0)
        m0 = cats["momentum"][0]
        check("scan feature fields", all(k in m0 for k in ("mom5_pct", "rvol", "rel_strength_pct", "gap_pct")))
    r4.close()

    # 14. Verify ledger has decision_time/action_time/fill_time on fills
    led_path = os.path.join(SESS, "qa1", "ledger.jsonl")
    fills = []
    if os.path.exists(led_path):
        with open(led_path) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if e.get("type") in ("fill_buy", "fill_sell"):
                    fills.append(e)
    if fills:
        f0 = fills[0]
        check("ledger fill has decision_time", "decision_time" in f0, sorted(f0.keys()))
        check("ledger fill has action_time", "action_time" in f0)
        check("ledger fill has fill_time", "fill_time" in f0)
    else:
        check("ledger has fills", False, "no fills recorded")

    n_pass = sum(1 for _, ok, _ in results if ok)
    print("\n=== QA arena: %d/%d passed ===" % (n_pass, len(results)))
    for name, ok, detail in results:
        if not ok:
            print("  FAILED: %s | %s" % (name, detail))
    return 0 if n_pass == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

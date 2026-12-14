#!/usr/bin/env python3
"""Continuous-clock market simulator for autonomous LLM traders.

Design goals:

- Continuous market observation: the `advance` action moves the clock
  forward bar by bar (5 minutes each). The trader decides WHEN to check
  next; every completed bar is a potential decision point. There is no
  fixed checks-per-day grid.
- Full-market dynamic scanner: the `scan` action screens the whole
  symbol universe on completed bars only and returns the top candidates
  by category (momentum, relative strength, volume surge, gap, VWAP,
  reversal). The scanner only discovers candidates; the trader decides
  whether to trade.
- Continuous trading memory: a per-trader memory blob persisted in the
  checkpoint (`memory_get` / `memory_set`). The driver hands it to the
  model on every call so the trader never forgets positions, entry
  reasons, watchlists, failed hypotheses or pending plans.
- Conditional plans: `plan` registers a conditional order (buy on
  breakout above a trigger, buy on pullback to a trigger, sell on
  target/stop, cancel on invalidation). Plans are evaluated on real
  bars as time advances; they cannot be back-filled from future data.
- Risk-based position sizing (the "D formula"):
  qty = floor(min(cash / expected_price,
                  risk_budget / (expected_price - stop))).
  No forced minimum of 1 share. Per-trader risk_budget and
  daily_loss_limit are enforced by the simulator, not by prompts.
- Honest timestamps: every ledger event records decision_time /
  action_time / fill_time separately. The driver must pass the
  simulator time at which the model decided; the simulator never
  re-stamps a decision with a later time, and rejects a stale one.
- Extended-hours fills are flagged `session` + `zero_volume` +
  `reliable` (reliable is True only for regular-hours fills with
  volume > 0), so results can be reported separately by session.

Bar semantics: each bar is [start_unix_utc, O, H, L, C, V] where
start_unix_utc is the bar START time. A bar is complete and visible
only when start + 300 <= now. The simulator never reveals a future bar.

Sessions (America/New_York): PRE 04:00-09:30, RTH 09:30-16:00,
ATH 16:00-20:00. No overnight data is assumed.

Fill rule: an order placed at time T fills at the open of the first
bar with start >= T, plus slippage (5 bps RTH, 20 bps PRE/ATH).
A BUY pays open * (1 + slippage); a SELL receives open * (1 - slippage).
If the fill bar reports zero volume the fill still happens at its open
but is flagged zero_volume and reliable=False in the ledger.

Hard risk rules (enforced here, not in the prompt):
- Whole shares only. Cash must never go negative.
- Single-trade planned stop-loss risk <= per-trader risk_budget
  (enforced on the whole position at fill). There is no per-share
  stop-distance cap: the trader chooses the structural stop freely,
  and a wider stop simply yields fewer shares through the D formula.
- Daily realized-loss budget = per-trader daily_loss_limit.
- Max open positions is configurable (default 5). One position per
  symbol; adding to an existing position (BUY the same symbol with
  the SAME stop and kind) is allowed and does not count as new.
- No shorting, no margin/borrow, no options. A bearish view is
  expressed only by buying an inverse ETF, then selling to close.
- Selling frees buying power immediately (no settlement wait).

Positions: DAY (auto-closed at the last RTH bar close, 16:00 ET) and
SWING (held across days; overnight gap handled at next RTH open, no
fabricated overnight fills). Partial SELL is supported.

Same-bar stop/target tie: if a bar's low hits the stop AND its high
hits the target, the stop wins (fixed, public order). Gap moves exit
at the open.

Model failures (empty reply, error, rate limit) must NOT auto-advance
the clock or become WAIT. The driver records the failure and stops
for operator review; the simulator itself never advances time on
its own.

Interface: JSON-lines REPL on stdin/stdout. One JSON action per line
in, one JSON result per line out, checkpoint to disk after every
action.
"""

import bisect
import gzip
import json
import math
import os
import sys
from collections import OrderedDict
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")

START_CAPITAL = 500.0
DEFAULT_RISK_BUDGET = 3.50
DEFAULT_DAILY_LOSS = 12.0
LOOSE_RISK_BUDGET = 7.00
LOOSE_DAILY_LOSS = 24.0
# Estimated D-formula sizing budget for plan fills (at trigger time):
# $3.20 at the $3.50 hard budget, $6.50 at $7.00 (the $0.30/$0.50
# slippage headroom). This is a SIZING budget only, NOT a per-share
# stop-distance cap: no per-share cap exists (design: the AI picks
# the structural stop; the D formula sizes qty). The per-share cap
EST_BUDGET_BASELINE = 3.20
EST_BUDGET_LOOSE = 6.50


def est_budget(risk_budget):
    """Estimated D-formula sizing budget for a risk budget."""
    if risk_budget is None:
        return EST_BUDGET_BASELINE
    if risk_budget >= LOOSE_RISK_BUDGET:
        return EST_BUDGET_LOOSE
    return risk_budget - 0.30
MAX_POSITIONS = 5
SLIPPAGE_RTH_BPS = 5
SLIPPAGE_EXT_BPS = 20
BAR_SECONDS = 300

# Default window matches the bundled synthetic sample_data. Override
# with --start/--end or ARENA_START/ARENA_END for your own data.
SIM_START = os.environ.get("ARENA_START", "2024-01-02T04:00:00-05:00")
SIM_END = os.environ.get("ARENA_END", "2024-01-03T20:00:00-05:00")
# Symbol whose bar grid drives `advance` and relative-strength scans.
BENCHMARK = os.environ.get("ARENA_BENCHMARK", "QQQ")

# Scanner cache: cap the number of fully-loaded symbols retained by
# the position/view path. One symbol can hold thousands of 5-minute
# bars (~1.4 MB as Python objects), so hundreds of retained symbols
# would pin hundreds of MB per simulator process and exhaust
# memory. Scans do NOT use this cache at all (see MarketData.read):
# each scanned symbol is parsed once and dropped. 96 retained
# symbols ~= 135 MB per process.
SCAN_CACHE_MAX = 96
# Bars kept per symbol for feature computation.
SCAN_LOOKBACK = 120


def parse_time(value):
    """Parse an ISO-8601 string or a Unix timestamp into an int Unix time."""
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s.lstrip("-").isdigit():
            return int(s)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp())
    raise ValueError("bad time value: %r" % (value,))


def session_of(ts):
    """Return PRE, RTH, ATH or OVN for a Unix timestamp (bar start)."""
    dt = datetime.fromtimestamp(ts, tz=ET)
    minutes = dt.hour * 60 + dt.minute
    if 240 <= minutes < 570:
        return "PRE"
    if 570 <= minutes < 960:
        return "RTH"
    if 960 <= minutes < 1200:
        return "ATH"
    return "OVN"


def slippage_bps(session):
    return SLIPPAGE_RTH_BPS if session == "RTH" else SLIPPAGE_EXT_BPS


def et_date_str(ts):
    return datetime.fromtimestamp(ts, tz=ET).strftime("%Y-%m-%d")


def et_time_str(ts):
    return datetime.fromtimestamp(ts, tz=ET).strftime("%Y-%m-%d %H:%M:%S %Z")


def rth_close_ts(et_date):
    """Unix time of 16:00 ET on the given ET date string (YYYY-MM-DD)."""
    y, m, d = map(int, et_date.split("-"))
    return int(datetime(y, m, d, 16, 0, tzinfo=ET).timestamp())


def d_qty(cash, expected_price, stop, risk_budget):
    """D formula: qty = floor(min(cash/price, budget/(price-stop))).

    Returns 0 when the stop is not below the price, the per-share risk
    is zero, or the trader cannot afford even one share. The caller
    must NOT force qty to 1.
    """
    if expected_price is None or expected_price <= 0:
        return 0
    if stop is None or stop >= expected_price:
        return 0
    per_share_risk = expected_price - stop
    if per_share_risk <= 0:
        return 0
    by_cash = cash / expected_price
    by_risk = risk_budget / per_share_risk
    return max(0, int(math.floor(min(by_cash, by_risk))))


class MarketData:
    """Lazy loader for per-symbol 5-min bar files (LRU, capped)."""

    def __init__(self, market_dir, cache_max=SCAN_CACHE_MAX):
        self.market_dir = market_dir
        self.cache_max = cache_max
        self._cache = OrderedDict()
        self._symbols = None

    def symbols(self):
        if self._symbols is None:
            names = []
            for fn in os.listdir(self.market_dir):
                if fn.endswith(".json.gz"):
                    names.append(fn[:-8])
            names.sort()
            self._symbols = names
        return self._symbols

    def has_symbol(self, symbol):
        return os.path.exists(os.path.join(self.market_dir, symbol + ".json.gz"))

    def read(self, symbol):
        """Parse one symbol file WITHOUT touching the cache.

        Used by the scan path: a full-universe scan parses every
        symbol once and drops it, so a scan retains nothing. Never
        use read() for held/watched symbols; use load() for those.
        """
        path = os.path.join(self.market_dir, symbol + ".json.gz")
        with gzip.open(path, "rt") as f:
            d = json.load(f)
        bars = d["bars"]
        starts = [b[0] for b in bars]
        meta = {
            "symbol": d.get("symbol", symbol),
            "listing_name": d.get("listing_name", ""),
            "listed_kind": d.get("listed_kind", ""),
        }
        return (starts, bars, meta)

    def load(self, symbol):
        """Return (starts, bars, meta), cached (LRU, capped). Bars are [start, O, H, L, C, V]."""
        if symbol in self._cache:
            self._cache.move_to_end(symbol)
            return self._cache[symbol]
        entry = self.read(symbol)
        self._cache[symbol] = entry
        while len(self._cache) > self.cache_max:
            self._cache.popitem(last=False)
        return entry

    def bars_up_to(self, symbol, now, lookback=None, _entry=None):
        """Completed bars (start+300 <= now), optionally the last N."""
        starts, bars, meta = _entry if _entry is not None else self.load(symbol)
        idx = bisect.bisect_right(starts, now - BAR_SECONDS)
        sel = bars[:idx]
        if lookback is not None:
            sel = sel[-lookback:]
        return sel, meta

    def current_price(self, symbol, now):
        """Close of the last completed bar, or None if none completed yet."""
        sel, _ = self.bars_up_to(symbol, now, lookback=1)
        if not sel:
            return None
        return sel[0][4]

    def next_bar(self, symbol, now):
        """First bar with start >= now. Returns (bar, session, meta) or None."""
        starts, bars, meta = self.load(symbol)
        idx = bisect.bisect_left(starts, now)
        if idx >= len(bars):
            return None, None, meta
        bar = bars[idx]
        return bar, session_of(bar[0]), meta

    def bars_in_range(self, symbol, start_ts, end_ts, _entry=None):
        """Bars with start in [start_ts, end_ts)."""
        starts, bars, meta = _entry if _entry is not None else self.load(symbol)
        i = bisect.bisect_left(starts, start_ts)
        j = bisect.bisect_left(starts, end_ts)
        return bars[i:j], meta

    def last_rth_bar(self, symbol, et_date):
        """Last RTH bar for an ET date, or None if the symbol has none that day."""
        starts, bars, meta = self.load(symbol)
        day_start = int(datetime.fromisoformat(et_date + "T04:00:00").replace(tzinfo=ET).timestamp())
        next_day = day_start + 86400
        i = bisect.bisect_left(starts, day_start)
        j = bisect.bisect_left(starts, next_day)
        last = None
        for bar in bars[i:j]:
            if session_of(bar[0]) == "RTH":
                last = bar
        return last

    def prev_rth_day_range(self, symbol, et_date, _entry=None):
        """(high, low, close) of the previous trading day's RTH session.

        Finds the last RTH bar strictly before et_date 04:00 ET and walks
        back through that day. Returns None when no prior RTH day exists.
        """
        starts, bars, _ = _entry if _entry is not None else self.load(symbol)
        day_start = int(datetime.fromisoformat(et_date + "T04:00:00").replace(tzinfo=ET).timestamp())
        i = bisect.bisect_left(starts, day_start)
        if i == 0:
            return None
        # Walk back to the start of the previous RTH day.
        j = i - 1
        prev_day = et_date_str(bars[j][0])
        highs, lows = [], []
        close = None
        while j >= 0 and et_date_str(bars[j][0]) == prev_day:
            if session_of(bars[j][0]) == "RTH":
                # Bars are [start, O, H, L, C, V]: high is index 2.
                # (Bug fixed this previously read index 1,
                # the open, so prev_rth_high was max(open), not max(high).)
                highs.append(bars[j][2])
                lows.append(bars[j][3])
                if close is None:
                    close = bars[j][4]
            j -= 1
        if not highs:
            return None
        return (max(highs), min(lows), close)


def _vwap(bars):
    """Volume-weighted average price over the given bars."""
    pv, vv = 0.0, 0.0
    for b in bars:
        # Typical price = (H+L+C)/3 (open is not part of it).
        typ = (b[2] + b[3] + b[4]) / 3.0
        pv += typ * b[5]
        vv += b[5]
    return (pv / vv) if vv > 0 else None


def scan_features(market, symbol, now, qqq_bars=None, entry=None, qqq_entry=None):
    """Compute screener features for one symbol from completed bars only.

    Returns None when the symbol has too little completed data.
    All inputs are completed bars (start+300 <= now); no future data.
    When `entry` is given, the symbol is read once and dropped after
    this call (scan path, no cache retention); when omitted, the file
    is parsed via market.read() the same way. `qqq_entry`, when given,
    is the QQQ entry shared by one whole scan.
    """
    try:
        if entry is None:
            entry = market.read(symbol)
        bars, meta = market.bars_up_to(symbol, now, lookback=SCAN_LOOKBACK, _entry=entry)
    except (FileNotFoundError, OSError, ValueError, KeyError):
        return None
    if len(bars) < 25:
        return None
    closes = [b[4] for b in bars]
    vols = [b[5] for b in bars]
    cur = bars[-1]
    cur_close = cur[4]
    # Day-to-date RTH bars for today's range. Must be the FULL day,
    # not the lookback window: bars_up_to(lookback=120) truncates the
    # morning once the day runs into ATH, which made day_high/day_low/
    # day_open wrong late in the day.
    # Fetch the full ET day and keep completed bars only (no peeking).
    today = et_date_str(now)
    day_start = int(datetime.fromisoformat(today + "T04:00:00").replace(tzinfo=ET).timestamp())
    full_day, _ = market.bars_in_range(symbol, day_start, day_start + 86400, _entry=entry)
    completed_today = [b for b in full_day if b[0] + BAR_SECONDS <= now]
    day_bars = [b for b in completed_today if session_of(b[0]) == "RTH"]
    if not day_bars:
        day_bars = completed_today
    if day_bars:
        day_high = max(b[2] for b in day_bars)
        day_low = min(b[3] for b in day_bars)
        day_open = day_bars[0][1]
        day_range_pos = (cur_close - day_low) / (day_high - day_low) if day_high > day_low else 0.5
    else:
        day_high = day_low = day_open = None
        day_range_pos = 0.5
    # Gap vs the PREVIOUS trading day's RTH close, not the previous bar's close (which intraday
    # is ~5 minutes ago and makes the gap meaningless). Fall back to
    # the previous bar close when no previous RTH day exists.
    prev_close = closes[-2] if len(closes) >= 2 else None
    try:
        prev_day = market.prev_rth_day_range(symbol, et_date_str(now), _entry=entry)
        if prev_day and prev_day[2]:
            prev_close = prev_day[2]
    except Exception:
        pass
    gap_pct = ((day_open - prev_close) / prev_close * 100.0) if (day_open is not None and prev_close) else 0.0
    # Momentum: 5-bar and 20-bar returns.
    mom5 = ((closes[-1] - closes[-6]) / closes[-6] * 100.0) if len(closes) >= 6 and closes[-6] else 0.0
    mom20 = ((closes[-1] - closes[-21]) / closes[-21] * 100.0) if len(closes) >= 21 and closes[-21] else 0.0
    # Relative volume: last bar volume vs mean of prior 20 completed bars.
    if len(vols) >= 21:
        mean_vol = sum(vols[-21:-1]) / 20.0
        rvol = (vols[-1] / mean_vol) if mean_vol > 0 else 0.0
    else:
        rvol = 0.0
    # Day return vs QQQ day return (relative strength).
    day_ret = ((cur_close - day_open) / day_open * 100.0) if day_open else 0.0
    rel_strength = None
    if qqq_bars and len(qqq_bars) >= 1:
        # Same full-day fix as day_bars above: the passed QQQ bars are
        # lookback-truncated, so fetch the full ET day for the open.
        try:
            if qqq_entry is not None:
                q_full, _ = market.bars_in_range(BENCHMARK, day_start, day_start + 86400, _entry=qqq_entry)
            else:
                q_full, _ = market.bars_in_range(BENCHMARK, day_start, day_start + 86400)
            q_completed = [b for b in q_full if b[0] + BAR_SECONDS <= now]
        except Exception:
            q_completed = qqq_bars
        q_today = [b for b in q_completed if et_date_str(b[0]) == today and session_of(b[0]) == "RTH"]
        if q_today:
            q_open = q_today[0][1]
            q_close = q_today[-1][4]
            q_ret = (q_close - q_open) / q_open * 100.0 if q_open else 0.0
            rel_strength = day_ret - q_ret
    vwap = _vwap(day_bars) if day_bars else None
    vwap_pos = ((cur_close - vwap) / vwap * 100.0) if vwap else 0.0
    return {
        "symbol": symbol,
        "listing_name": meta["listing_name"],
        "listed_kind": meta["listed_kind"],
        "price": round(cur_close, 4),
        "day_return_pct": round(day_ret, 2),
        "rel_strength_pct": (round(rel_strength, 2) if rel_strength is not None else None),
        "mom5_pct": round(mom5, 2),
        "mom20_pct": round(mom20, 2),
        "rvol": round(rvol, 2),
        "gap_pct": round(gap_pct, 2),
        "vwap_pos_pct": round(vwap_pos, 2),
        "day_range_pos": round(day_range_pos, 2),
        "day_high": (round(day_high, 4) if day_high is not None else None),
        "day_low": (round(day_low, 4) if day_low is not None else None),
        "volume": int(cur[5]),
        "bar_time_et": et_time_str(cur[0]),
    }


def _opportunity_kinds(f):
    """Return [(kind, strength)] for the CLEAR setups a feature dict shows.

    Opportunity-capture recording : when the market
    shows a clear momentum / breakout / pullback-reversal / gap /
    volume-surge / VWAP-reclaim / oversold candidate, the simulator
    records it so the run can later answer whether the trader
    discovered, judged and executed it. Thresholds are deliberately
    "clear", not marginal, so the analysis counts real setups, not
    noise. "pullback" covers the pullback/reversal pattern (near the
    day low after a decline); the data cannot tell a pullback from a
    reversal, so they share one kind.
    """
    out = []
    mom5 = f.get("mom5_pct") or 0.0
    mom20 = f.get("mom20_pct") or 0.0
    rvol = f.get("rvol") or 0.0
    gap = f.get("gap_pct") or 0.0
    vwap_pos = f.get("vwap_pos_pct") or 0.0
    day_ret = f.get("day_return_pct") or 0.0
    day_range_pos = f.get("day_range_pos")
    price = f.get("price")
    day_high = f.get("day_high")
    if mom5 >= 2.0:
        out.append(("momentum", round(mom5, 2)))
    if day_high is not None and price is not None and day_ret > 0 and price >= day_high * 0.999:
        out.append(("breakout", round(day_ret, 2)))
    if day_range_pos is not None and day_range_pos <= 0.25 and day_ret <= -1.0:
        out.append(("pullback", round(-day_ret, 2)))
    if gap >= 2.0:
        out.append(("gap_up", round(gap, 2)))
    if rvol >= 2.0:
        out.append(("volume_surge", round(rvol, 2)))
    if 0.0 < vwap_pos < 2.0:
        out.append(("vwap_reclaim", round(vwap_pos, 2)))
    if mom20 <= -5.0:
        out.append(("oversold", round(-mom20, 2)))
    return out


class Scanner:
    """Full-universe screener over completed bars only."""

    def __init__(self, market):
        self.market = market

    def scan(self, now, top_n=40, min_price=1.0, max_price=500.0,
             include_etf=True, qqq_symbol=None):
        """Return categorized top candidates at time `now`.

        Categories: momentum, rel_strength, volume_surge, gap_up,
        gap_down, vwap_reclaim, reversal, oversold. Each list holds up
        to top_n entries. Every feature uses completed bars only.
        """
        qqq_symbol = qqq_symbol or BENCHMARK
        try:
            # The benchmark is read once per scan and shared by every symbol's
            # rel_strength computation; never cached (memory fix).
            qqq_entry = self.market.read(qqq_symbol)
            qqq_bars, _ = self.market.bars_up_to(qqq_symbol, now, lookback=SCAN_LOOKBACK, _entry=qqq_entry)
        except (FileNotFoundError, OSError, ValueError, KeyError):
            qqq_entry = None
            qqq_bars = None
        feats = []
        for sym in self.market.symbols():
            f = scan_features(self.market, sym, now, qqq_bars=qqq_bars, qqq_entry=qqq_entry)
            if f is None:
                continue
            if f["price"] < min_price or f["price"] > max_price:
                continue
            if not include_etf and f["listed_kind"] in ("etf", "etn"):
                continue
            feats.append(f)
        if not feats:
            return {"asof_et": et_time_str(now), "universe_scanned": 0, "categories": {}}
        def top(key, n, reverse=True):
            ranked = sorted(feats, key=lambda x: (x[key] is not None, x[key]), reverse=reverse)
            return [r for r in ranked if r[key] is not None][:n]
        cats = {
            "momentum": top("mom5_pct", top_n),
            "rel_strength": top("rel_strength_pct", top_n),
            "volume_surge": top("rvol", top_n),
            "gap_up": top("gap_pct", top_n),
            "gap_down": top("gap_pct", top_n, reverse=False),
            "vwap_reclaim": [r for r in sorted(feats, key=lambda x: x["vwap_pos_pct"], reverse=True) if 0 < r["vwap_pos_pct"] < 2][:top_n],
            "reversal": [r for r in sorted(feats, key=lambda x: x["day_range_pos"]) if r["day_return_pct"] < -1][:top_n],
            "oversold": [r for r in sorted(feats, key=lambda x: x["mom20_pct"]) if r["mom20_pct"] < -5][:top_n],
        }
        # Flat combined list: union of the category leaders, deduped.
        seen = set()
        combined = []
        for cat in ("momentum", "rel_strength", "volume_surge", "gap_up", "gap_down"):
            for r in cats[cat][:10]:
                if r["symbol"] not in seen:
                    seen.add(r["symbol"])
                    combined.append(r)
        return {
            "asof_et": et_time_str(now),
            "universe_scanned": len(feats),
            "categories": cats,
            "top_combined": combined[:top_n],
        }


class Reject(Exception):
    """An order or action rejected by the simulator rules."""

    def __init__(self, code, detail=""):
        super().__init__(code)
        self.code = code
        self.detail = detail


class ArenaSimulator:
    def __init__(self, session_dir, trader_id, market_dir,
                 start_ts=None, end_ts=None, risk_budget=None,
                 daily_loss_limit=None, max_positions=None,
                 freq_mode="F0", architecture="A", start_capital=None,
                 benchmark=None):
        self.session_dir = session_dir
        self.trader_id = trader_id
        self.market = MarketData(market_dir)
        self.scanner = Scanner(self.market)
        self.start_ts = start_ts if start_ts is not None else parse_time(SIM_START)
        self.end_ts = end_ts if end_ts is not None else parse_time(SIM_END)
        self.risk_budget = risk_budget if risk_budget is not None else DEFAULT_RISK_BUDGET
        self.daily_loss_limit = daily_loss_limit if daily_loss_limit is not None else DEFAULT_DAILY_LOSS
        self.max_positions = max_positions if max_positions is not None else MAX_POSITIONS
        # Explicit risk tier: never infer
        # loose vs baseline from the risk_budget number at summary time.
        self.loose = self.risk_budget >= LOOSE_RISK_BUDGET
        self.risk_tier = "loose" if self.loose else "baseline"
        # Externally injected scan candidates, e.g. from an
        # external scanner; listed separately in scan() output, never passed
        # off as the simulator's own scan.
        self.injected = []
        self.freq_mode = freq_mode
        self.architecture = architecture
        self.benchmark = benchmark or BENCHMARK
        self.start_capital = start_capital if start_capital is not None else START_CAPITAL
        self.now = self.start_ts
        self.cash = self.start_capital
        self.positions = {}
        self.ledger = []
        self.daily_pnl = {}
        self.plans = {}
        self._plan_seq = 0
        self.memory = {}
        self._seq = 0
        self._decisions = 0
        self._trades = 0
        os.makedirs(self.session_dir, exist_ok=True)
        # Opportunity-capture dedupe set : rebuilt from
        # opportunities.jsonl so a resume never re-records the same
        # (ET date, symbol, kind). One record per (date, symbol, kind).
        self._opp_seen = set()
        try:
            opp_path = os.path.join(self.session_dir, "opportunities.jsonl")
            if os.path.exists(opp_path):
                with open(opp_path) as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        r = json.loads(line)
                        self._opp_seen.add((r.get("date"), r.get("symbol"), r.get("kind")))
        except (OSError, ValueError):
            pass

    # -- state helpers -------------------------------------------------
    def _next_seq(self):
        self._seq += 1
        return self._seq

    def _record(self, event, decision_time=None):
        event = dict(event)
        event["seq"] = self._next_seq()
        # Timestamp fix: decision_time is when the model decided (passed
        # by the driver, equal to sim.now at decision time); action_time
        # is when the simulator received the action; fill_time is the
        # fill bar start. Never re-stamp a decision with a later time.
        if decision_time is not None:
            event["decision_time"] = decision_time
            event["decision_time_et"] = et_time_str(decision_time)
        event["action_time"] = self.now
        event["action_time_et"] = et_time_str(self.now)
        # NOTE: ledger events deliberately
        # carry NO "now"/"now_et" fields any more. They duplicated
        # action_time and reused the old V4 misleading field name.
        self.ledger.append(event)
        return event

    def state_summary(self):
        return {
            "now": self.now,
            "now_et": et_time_str(self.now),
            "cash": round(self.cash, 4),
            "positions": {s: dict(p) for s, p in self.positions.items()},
            "daily_pnl": dict(self.daily_pnl),
            "open_positions": len(self.positions),
            "active_plans": len(self.plans),
            "decisions": self._decisions,
            "fills": self._trades,
            "risk_budget": self.risk_budget,
            "daily_loss_limit": self.daily_loss_limit,
            "start_capital": self.start_capital,
            "benchmark": self.benchmark,
            "loose": self.loose,
            "risk_tier": self.risk_tier,
            "freq_mode": self.freq_mode,
            "architecture": self.architecture,
        }

    # -- market views --------------------------------------------------
    def view(self, symbol, lookback=120):
        if not self.market.has_symbol(symbol):
            raise Reject("unknown_symbol", symbol)
        bars, meta = self.market.bars_up_to(symbol, self.now, lookback=lookback)
        # Full-day RTH high/low from completed bars only (not window-only).
        # The bars above are lookback-truncated, so fetch the full ET day
        # separately.
        today = et_date_str(self.now)
        day_start = int(datetime.fromisoformat(today + "T04:00:00").replace(tzinfo=ET).timestamp())
        full_day, _ = self.market.bars_in_range(symbol, day_start, day_start + 86400)
        day_bars = [b for b in full_day
                    if b[0] + BAR_SECONDS <= self.now and session_of(b[0]) == "RTH"]
        if not day_bars:
            day_bars = [b for b in full_day if b[0] + BAR_SECONDS <= self.now]
        prev = self.market.prev_rth_day_range(symbol, today)
        return {
            "symbol": symbol,
            "listing_name": meta["listing_name"],
            "listed_kind": meta["listed_kind"],
            "asof_et": et_time_str(self.now),
            "bars": bars,
            "bar_count": len(bars),
            "today_rth_high": (max(b[2] for b in day_bars) if day_bars else None),
            "today_rth_low": (min(b[3] for b in day_bars) if day_bars else None),
            "prev_rth_high": (prev[0] if prev else None),
            "prev_rth_low": (prev[1] if prev else None),
            "prev_rth_close": (prev[2] if prev else None),
        }

    def scan(self, top_n=40, min_price=1.0, max_price=500.0, include_etf=True):
        out = self.scanner.scan(self.now, top_n=top_n, min_price=min_price,
                                max_price=max_price, include_etf=include_etf,
                                qqq_symbol=self.benchmark)
        # externally injected candidates (from an external scanner)
        # are listed separately under "injected" with their own asof, and
        # appended to top_combined only after the sim's own picks, so the
        # two scan sources never get confused in the audit trail.
        inj = list(self.injected or [])
        out["injected"] = inj
        out["injected_asof_et"] = et_time_str(self.now)
        if inj:
            seen = {r.get("symbol") for r in out.get("top_combined", [])}
            for r in inj:
                if r.get("symbol") not in seen:
                    out.setdefault("top_combined", []).append(r)
        # Opportunity-capture recording : record the
        # scan's shown symbols (so candidate exposure is checkable) and any CLEAR
        # setups the scan shows, so the run can later answer whether the
        # trader discovered, judged and executed each one. Recording
        # must never break the scan itself.
        try:
            shown = set()
            for cat_items in out.get("categories", {}).values():
                for r in cat_items or []:
                    if r.get("symbol"):
                        shown.add(r["symbol"])
            for r in out.get("top_combined", []) or []:
                if r.get("symbol"):
                    shown.add(r["symbol"])
            self.append_scan_file({"time": self.now, "time_et": et_time_str(self.now),
                                   "symbols": sorted(shown)})
            et_date = et_date_str(self.now)
            for cat_items in out.get("categories", {}).values():
                for f in cat_items or []:
                    sym = f.get("symbol")
                    if not sym:
                        continue
                    for kind, strength in _opportunity_kinds(f):
                        key = (et_date, sym, kind)
                        if key in self._opp_seen:
                            continue
                        self._opp_seen.add(key)
                        self.append_opportunity_file({
                            "time": self.now, "time_et": et_time_str(self.now),
                            "date": et_date, "symbol": sym, "kind": kind,
                            "price": f.get("price"), "strength": strength,
                            "mom5_pct": f.get("mom5_pct"), "rvol": f.get("rvol"),
                            "gap_pct": f.get("gap_pct"),
                            "day_return_pct": f.get("day_return_pct"),
                            "rel_strength_pct": f.get("rel_strength_pct")})
        except OSError:
            pass
        return out

    def inject_candidates(self, candidates):
        """Store an external candidate list (external scanner) for scan().

        Each candidate must be a dict with at least "symbol" and
        "price". Stored verbatim; never presented as sim scan output.
        """
        if not isinstance(candidates, list):
            raise Reject("bad_candidates", "candidates must be a list")
        clean = []
        for c in candidates:
            if not isinstance(c, dict) or not c.get("symbol") or c.get("price") is None:
                raise Reject("bad_candidates", "each candidate needs symbol and price: %r" % (c,))
            clean.append(dict(c))
        self.injected = clean
        self._record({"type": "candidates_injected", "count": len(clean),
                      "symbols": [c["symbol"] for c in clean]})
        return {"count": len(clean), "asof_et": et_time_str(self.now)}

    def ledger_stats(self):
        """Read-only zero-volume / session fill summary .

        Lets an auditor count zero-volume fills without grepping the
        whole ledger file.
        """
        fills = [e for e in self.ledger if e.get("type") in ("fill_buy", "fill_sell")]
        by_session = {}
        zero_vol = 0
        reliable = 0
        for f in fills:
            sess = f.get("session", "?")
            by_session[sess] = by_session.get(sess, 0) + 1
            if f.get("zero_volume"):
                zero_vol += 1
            if f.get("reliable"):
                reliable += 1
        return {
            "fill_events": len(fills),
            "zero_volume_fills": zero_vol,
            "reliable_fills": reliable,
            "by_session": by_session,
            "premarket_buy_rejects": sum(
                1 for e in self.ledger
                if e.get("type") == "reject" and e.get("code") == "premarket_buy_blocked"),
            "stop_distance_rejects": sum(
                1 for e in self.ledger
                if e.get("type") == "reject" and e.get("code") == "stop_distance_exceeded"),
        }

    def qty_calc(self, symbol, stop, risk_budget=None):
        """D formula qty for a planned entry at the current price."""
        if not self.market.has_symbol(symbol):
            raise Reject("unknown_symbol", symbol)
        cur = self.market.current_price(symbol, self.now)
        if cur is None:
            raise Reject("no_price", "no completed bar yet for %s" % symbol)
        budget = risk_budget if risk_budget is not None else self.risk_budget
        try:
            stop = float(stop)
        except (TypeError, ValueError):
            raise Reject("bad_stop", str(stop))
        qty = d_qty(self.cash, cur, stop, budget)
        # No per-share stop-distance cap : the D formula
        # already yields qty=0 when the stop is so far that even one
        # share would breach the budget; a wider stop within budget
        # simply yields fewer shares.
        return {
            "symbol": symbol,
            "expected_price": round(cur, 4),
            "stop": stop,
            "risk_budget": budget,
            "per_share_risk": round(cur - stop, 4) if stop < cur else None,
            "qty": qty,
            "planned_risk": round(qty * (cur - stop), 4) if qty > 0 else 0.0,
            "cash": round(self.cash, 4),
        }

    # -- orders --------------------------------------------------------
    def buy(self, symbol, qty, stop, target=None, kind="DAY", decision_time=None):
        if not isinstance(symbol, str) or not symbol:
            raise Reject("bad_symbol", str(symbol))
        if not isinstance(qty, int) or qty <= 0:
            raise Reject("bad_qty", str(qty))
        # kind normalization sinks into
        # the simulator, same as the driver (invalid kind -> DAY),
        # instead of rejecting the order. A driver that forgets to
        # normalize no longer loses the trade.
        if kind not in ("DAY", "SWING"):
            kind = "DAY"
        # decision_time must be the current sim time. The QA once
        # passed 04:00 for a 12:20 fill, which made the ledger lie about
        # when the decision happened. Reject, don't silently accept.
        if decision_time is not None and decision_time != self.now:
            raise Reject("bad_decision_time",
                         "decision_time %s != sim now %s" % (
                             et_time_str(decision_time), et_time_str(self.now)))
        if not self.market.has_symbol(symbol):
            raise Reject("unknown_symbol", symbol)
        # PRE buys are ALLOWED (design: PRE/ATH fills are flagged
        # separately, never banned). The fill is flagged session +
        # zero_volume + reliable in the ledger; RTH is the reliable
        # yardstick. The PRE buy ban that used to live here was removed
        is_add = symbol in self.positions
        if not is_add and len(self.positions) >= self.max_positions:
            raise Reject("max_positions", "already %d open" % len(self.positions))
        today = et_date_str(self.now)
        if self.daily_pnl.get(today, 0.0) <= -self.daily_loss_limit:
            raise Reject("daily_loss_budget", "daily pnl %.2f" % self.daily_pnl.get(today, 0.0))
        try:
            stop = float(stop)
        except (TypeError, ValueError):
            raise Reject("bad_stop", str(stop))
        if target is not None:
            try:
                target = float(target)
            except (TypeError, ValueError):
                raise Reject("bad_target", str(target))
        cur = self.market.current_price(symbol, self.now)
        if cur is None:
            raise Reject("no_price", "no completed bar yet for %s" % symbol)
        if not stop < cur:
            raise Reject("stop_not_below_entry", "stop %.4f >= price %.4f" % (stop, cur))
        if target is not None and not target > cur:
            raise Reject("target_not_above_entry", "target %.4f <= price %.4f" % (target, cur))
        if is_add:
            pos = self.positions[symbol]
            if stop != pos["stop"]:
                raise Reject("stop_mismatch", "add stop %.4f != position stop %.4f" % (stop, pos["stop"]))
            if kind != pos["kind"]:
                raise Reject("kind_mismatch", "add kind %s != position kind %s" % (kind, pos["kind"]))
        est_cost = qty * cur
        if self.cash < est_cost:
            raise Reject("insufficient_cash", "need %.2f have %.2f" % (est_cost, self.cash))
        bar, session, meta = self.market.next_bar(symbol, self.now)
        if bar is None:
            raise Reject("no_next_bar", symbol)
        slippage = slippage_bps(session) / 10000.0
        fill_price = bar[1] * (1.0 + slippage)
        zero_vol = (bar[5] == 0)
        cost = qty * fill_price
        if self.cash < cost:
            raise Reject("insufficient_cash_at_fill", "need %.2f have %.2f" % (cost, self.cash))
        if is_add:
            pos = self.positions[symbol]
            total_qty = pos["qty"] + qty
            avg_entry = (pos["qty"] * pos["entry_price"] + qty * fill_price) / total_qty
            risk = total_qty * (avg_entry - stop)
            if risk > self.risk_budget + 1e-9:
                raise Reject("stop_risk_exceeded", "whole-position risk %.4f > %.2f" % (risk, self.risk_budget))
            self.cash -= cost
            pos["qty"] = total_qty
            pos["entry_price"] = round(avg_entry, 4)
            self._trades += 1
            ev = self._record({
                "type": "fill_buy",
                "symbol": symbol,
                "qty": qty,
                "price": round(fill_price, 4),
                "fill_time": bar[0],
                "fill_time_et": et_time_str(bar[0]),
                "session": session,
                "slippage_bps": slippage_bps(session),
                "zero_volume": bool(zero_vol),
                "reliable": bool(session == "RTH" and not zero_vol),
                "cost": round(cost, 4),
                "stop": stop,
                "target": pos["target"],
                "kind": kind,
                "cash_after": round(self.cash, 4),
                "listing_name": meta["listing_name"],
                "listed_kind": meta["listed_kind"],
                "add_to_position": True,
                "total_qty": total_qty,
            }, decision_time=decision_time)
            return ev
        risk = (fill_price - stop) * qty
        if risk > self.risk_budget + 1e-9:
            raise Reject("stop_risk_exceeded", "risk %.4f > %.2f" % (risk, self.risk_budget))
        self.cash -= cost
        self.positions[symbol] = {
            "qty": qty,
            "entry_price": round(fill_price, 4),
            "entry_time": bar[0],
            "entry_time_et": et_time_str(bar[0]),
            "stop": stop,
            "target": target,
            "kind": kind,
            "entry_zero_vol": bool(zero_vol),
            "entry_session": session,
        }
        self._trades += 1
        ev = self._record({
            "type": "fill_buy",
            "symbol": symbol,
            "qty": qty,
            "price": round(fill_price, 4),
            "fill_time": bar[0],
            "fill_time_et": et_time_str(bar[0]),
            "session": session,
            "slippage_bps": slippage_bps(session),
            "zero_volume": bool(zero_vol),
            "reliable": bool(session == "RTH" and not zero_vol),
            "cost": round(cost, 4),
            "stop": stop,
            "target": target,
            "kind": kind,
            "cash_after": round(self.cash, 4),
            "listing_name": meta["listing_name"],
            "listed_kind": meta["listed_kind"],
        }, decision_time=decision_time)
        return ev

    def sell(self, symbol, qty, decision_time=None):
        if not isinstance(symbol, str) or not symbol:
            raise Reject("bad_symbol", str(symbol))
        if not isinstance(qty, int) or qty <= 0:
            raise Reject("bad_qty", str(qty))
        # same decision_time validation as buy().
        if decision_time is not None and decision_time != self.now:
            raise Reject("bad_decision_time",
                         "decision_time %s != sim now %s" % (
                             et_time_str(decision_time), et_time_str(self.now)))
        pos = self.positions.get(symbol)
        if pos is None:
            raise Reject("no_position", symbol)
        if qty > pos["qty"]:
            raise Reject("qty_exceeds_position", "have %d want %d" % (pos["qty"], qty))
        if not self.market.has_symbol(symbol):
            raise Reject("unknown_symbol", symbol)
        bar, session, meta = self.market.next_bar(symbol, self.now)
        if bar is None:
            raise Reject("no_next_bar", symbol)
        slippage = slippage_bps(session) / 10000.0
        fill_price = bar[1] * (1.0 - slippage)
        zero_vol = (bar[5] == 0)
        proceeds = qty * fill_price
        pnl = (fill_price - pos["entry_price"]) * qty
        self.cash += proceeds
        day = et_date_str(bar[0])
        self.daily_pnl[day] = self.daily_pnl.get(day, 0.0) + pnl
        remaining = pos["qty"] - qty
        closed = remaining == 0
        if closed:
            del self.positions[symbol]
        else:
            pos["qty"] = remaining
        self._trades += 1
        ev = self._record({
            "type": "fill_sell",
            "symbol": symbol,
            "qty": qty,
            "price": round(fill_price, 4),
            "fill_time": bar[0],
            "fill_time_et": et_time_str(bar[0]),
            "session": session,
            "slippage_bps": slippage_bps(session),
            "zero_volume": bool(zero_vol),
            "reliable": bool(session == "RTH" and not zero_vol),
            "proceeds": round(proceeds, 4),
            "realized_pnl": round(pnl, 4),
            "closed": closed,
            "remaining_qty": remaining,
            "cash_after": round(self.cash, 4),
            "listing_name": meta["listing_name"],
            "listed_kind": meta["listed_kind"],
        }, decision_time=decision_time)
        return ev

    # -- stop/target and DAY auto-close -------------------------------
    def _exit_position(self, symbol, price, when_ts, reason, session, by="simulator"):
        pos = self.positions.pop(symbol)
        qty = pos["qty"]
        proceeds = qty * price
        pnl = (price - pos["entry_price"]) * qty
        self.cash += proceeds
        day = et_date_str(when_ts)
        self.daily_pnl[day] = self.daily_pnl.get(day, 0.0) + pnl
        return self._record({
            "type": "exit_" + reason,
            "symbol": symbol,
            "qty": qty,
            "price": round(price, 4),
            "fill_time": when_ts,
            "fill_time_et": et_time_str(when_ts),
            "session": session,
            "proceeds": round(proceeds, 4),
            "realized_pnl": round(pnl, 4),
            "closed": True,
            "remaining_qty": 0,
            "cash_after": round(self.cash, 4),
            "entry_price": pos["entry_price"],
            "stop": pos["stop"],
            "target": pos["target"],
            "kind": pos["kind"],
            "exit_by": by,
        })

    def _process_bar_events(self, old_now, new_now):
        """Process stop/target hits, DAY auto-closes and plan triggers
        for completed bars in (old_now, new_now]. Fixed order within a
        bar: stop wins over target when both are touched."""
        events = []
        for symbol in list(self.positions.keys()):
            pos = self.positions.get(symbol)
            if pos is None:
                continue
            entry_bar_start = pos["entry_time"]
            bars, _ = self.market.bars_in_range(symbol, entry_bar_start + 1, new_now)
            best = None
            for bar in bars:
                start, o, h, l, c, v = bar
                if start + BAR_SECONDS > new_now:
                    break
                if start <= entry_bar_start:
                    continue
                complete_ts = start + BAR_SECONDS
                sess = session_of(start)
                if pos["stop"] is not None and l <= pos["stop"]:
                    price = o if o < pos["stop"] else pos["stop"]
                    best = (complete_ts, "stop", price, sess)
                    break
                if pos["target"] is not None and h >= pos["target"]:
                    price = o if o > pos["target"] else pos["target"]
                    best = (complete_ts, "target", price, sess)
                    break
            auto = None
            if pos["kind"] == "DAY":
                entry_day = et_date_str(entry_bar_start)
                close_ts = rth_close_ts(entry_day)
                if old_now < close_ts <= new_now:
                    last = self.market.last_rth_bar(symbol, entry_day)
                    if last is not None:
                        price = last[4] * (1.0 - SLIPPAGE_RTH_BPS / 10000.0)
                        auto = (close_ts, "day_close", price, "RTH")
            candidates = [c for c in (best, auto) if c is not None]
            if not candidates:
                continue
            candidates.sort(key=lambda c: (c[0], 0 if c[1] in ("stop", "target") else 1))
            when_ts, kind, price, sess = candidates[0]
            events.append((when_ts, symbol, kind, price, sess))
        events.sort(key=lambda e: (e[0], e[1]))
        out = []
        for when_ts, symbol, kind, price, sess in events:
            if symbol not in self.positions:
                continue
            out.append(self._exit_position(symbol, price, when_ts, kind, sess, by="simulator"))
        # Conditional plans: evaluate on each completed bar in the range.
        plan_fills = self._process_plans(old_now, new_now)
        out.extend(plan_fills)
        return out

    # -- conditional plans --------------------------------------------
    def add_plan(self, plan):
        """Register a conditional plan. plan dict keys:
        kind: buy_breakout | buy_pullback | sell_stop | sell_target |
              cancel_if
        symbol, trigger (price), qty (or 'd_qty'), stop, target,
        pos_kind (DAY/SWING), note, expires (unix ts, optional).
        For buy plans, qty may be an int or the string 'd_qty', meaning
        compute the D-formula qty at trigger time with the plan's stop
        and the ESTIMATED budget (3.20 baseline / 6.50 loose, ),
        not the hard risk budget. Returns the plan id.
        cancel_if supports only close_below / close_above conditions.
        """
        kind = plan.get("kind")
        if kind not in ("buy_breakout", "buy_pullback", "sell_stop", "sell_target", "cancel_if"):
            raise Reject("bad_plan_kind", str(kind))
        symbol = plan.get("symbol")
        if not symbol or not self.market.has_symbol(symbol):
            raise Reject("unknown_symbol", str(symbol))
        try:
            trigger = float(plan["trigger"])
        except (KeyError, TypeError, ValueError):
            raise Reject("bad_plan_trigger", str(plan.get("trigger")))
        # validate pos_kind up front (fail fast at creation, not
        # at trigger time) and require stop < trigger for buy plans.
        if kind in ("buy_breakout", "buy_pullback", "sell_stop", "sell_target"):
            pk = plan.get("pos_kind", "DAY")
            if pk not in ("DAY", "SWING"):
                raise Reject("bad_plan_kind", "pos_kind must be DAY or SWING, got %r" % (pk,))
        # Buy plans: stop must be below the trigger price (validity
        # check only). No per-share stop-distance cap .
        if kind in ("buy_breakout", "buy_pullback") and plan.get("stop") is not None:
            try:
                pstop = float(plan["stop"])
            except (TypeError, ValueError):
                raise Reject("bad_plan_stop", str(plan.get("stop")))
            if not pstop < trigger:
                raise Reject("bad_plan_stop",
                             "buy plan stop %.4f must be below trigger %.4f" % (pstop, trigger))
        self._plan_seq += 1
        pid = "plan_%d" % self._plan_seq
        entry = dict(plan)
        entry["id"] = pid
        entry["trigger"] = trigger
        entry["created_at"] = self.now
        entry["created_at_et"] = et_time_str(self.now)
        entry["status"] = "active"
        self.plans[pid] = entry
        self._record({"type": "plan_created", "plan": entry})
        return pid

    def _process_plans(self, old_now, new_now):
        """Evaluate active plans against completed bars in (old_now, new_now]."""
        out = []
        for pid in list(self.plans.keys()):
            plan = self.plans.get(pid)
            if plan is None or plan.get("status") != "active":
                continue
            if plan.get("expires") is not None and new_now > plan["expires"]:
                plan["status"] = "expired"
                self._record({"type": "plan_expired", "plan_id": pid, "symbol": plan["symbol"]})
                continue
            symbol = plan["symbol"]
            kind = plan["kind"]
            trigger = plan["trigger"]
            bars, _ = self.market.bars_in_range(symbol, old_now + 1, new_now)
            fired = None
            for bar in bars:
                start, o, h, l, c, v = bar
                if start + BAR_SECONDS > new_now:
                    break
                if kind == "buy_breakout" and h >= trigger:
                    fired = ("buy", start, o if o > trigger else trigger)
                    break
                if kind == "buy_pullback" and l <= trigger:
                    fired = ("buy", start, o if o < trigger else trigger)
                    break
                if kind == "sell_stop" and l <= trigger:
                    fired = ("sell", start, o if o < trigger else trigger)
                    break
                if kind == "sell_target" and h >= trigger:
                    fired = ("sell", start, o if o > trigger else trigger)
                    break
                if kind == "cancel_if":
                    cond = plan.get("condition", "close_below")
                    if cond == "close_below" and c <= trigger:
                        fired = ("cancel", start, c)
                        break
                    if cond == "close_above" and c >= trigger:
                        fired = ("cancel", start, c)
                        break
            if fired is None:
                continue
            action, bar_start, px = fired
            if action == "cancel":
                plan["status"] = "cancelled"
                self._record({"type": "plan_cancelled", "plan_id": pid, "symbol": symbol,
                             "trigger_price": px, "fill_time": bar_start,
                             "fill_time_et": et_time_str(bar_start),
                             "reason": plan.get("note", "")})
                continue
            if action == "buy":
                qty = plan.get("qty")
                stop = plan.get("stop")
                if qty == "d_qty":
                    cur = self.market.current_price(symbol, bar_start + BAR_SECONDS)
                    # size plan fills with the ESTIMATED budget
                    # (3.20/6.50, the $0.30 slippage headroom), not the
                    # hard risk budget (3.50/7.00) the driver path uses.
                    qty = d_qty(self.cash, cur if cur else px, stop,
                                est_budget(self.risk_budget)) if cur else 0
                if not isinstance(qty, int) or qty <= 0:
                    plan["status"] = "rejected"
                    self._record({"type": "plan_rejected", "plan_id": pid, "symbol": symbol,
                                 "reason": "d_qty computed 0", "fill_time": bar_start,
                                 "fill_time_et": et_time_str(bar_start)})
                    continue
                # Fill at the trigger bar's close-adjusted price is not
                # allowed (no future peeking): fill at the NEXT bar open.
                saved_now = self.now
                self.now = bar_start + BAR_SECONDS
                try:
                    ev = self.buy(symbol, qty, stop, plan.get("target"),
                                  plan.get("pos_kind", "DAY"))
                    ev["plan_id"] = pid
                    plan["status"] = "filled"
                    self._record({"type": "plan_filled", "plan_id": pid, "symbol": symbol,
                                 "fill_price": ev["price"]})
                    out.append(ev)
                except Reject as r:
                    plan["status"] = "rejected"
                    self._record({"type": "plan_rejected", "plan_id": pid, "symbol": symbol,
                                 "reason": r.code + ": " + r.detail,
                                 "fill_time": bar_start, "fill_time_et": et_time_str(bar_start)})
                finally:
                    self.now = saved_now
            elif action == "sell":
                qty = plan.get("qty")
                pos = self.positions.get(symbol)
                if pos is None:
                    # a sell plan whose position is already gone
                    # (e.g. stopped out in the same advance) must leave
                    # a ledger record, never disappear silently.
                    plan["status"] = "rejected"
                    self._record({"type": "plan_rejected", "plan_id": pid, "symbol": symbol,
                                 "reason": "no_position_at_trigger",
                                 "fill_time": bar_start, "fill_time_et": et_time_str(bar_start)})
                    continue
                if qty is None or qty == "all":
                    qty = pos["qty"]
                saved_now = self.now
                self.now = bar_start + BAR_SECONDS
                try:
                    ev = self.sell(symbol, int(qty))
                    ev["plan_id"] = pid
                    plan["status"] = "filled"
                    self._record({"type": "plan_filled", "plan_id": pid, "symbol": symbol,
                                 "fill_price": ev["price"]})
                    out.append(ev)
                except Reject as r:
                    plan["status"] = "rejected"
                    self._record({"type": "plan_rejected", "plan_id": pid, "symbol": symbol,
                                 "reason": r.code + ": " + r.detail,
                                 "fill_time": bar_start, "fill_time_et": et_time_str(bar_start)})
                finally:
                    self.now = saved_now
        return out

    # -- clock ---------------------------------------------------------
    def advance(self, bars=1):
        """Move the clock forward by `bars` 5-minute bars.

        Processes stop/target/day-close/plan events for the bars that
        complete during the advance. Returns the events that fired.
        The clock lands on the start of the next uncompleted bar.
        """
        if bars <= 0:
            raise Reject("bad_bars", str(bars))
        # Find the global bar grid from the benchmark symbol (assumed
        # to have the densest coverage); fall back to any symbol.
        grid_symbol = self.benchmark
        if not self.market.has_symbol(grid_symbol):
            syms = self.market.symbols()
            if not syms:
                raise Reject("end_of_data", "no market data")
            grid_symbol = syms[0]
        starts, _, _ = self.market.load(grid_symbol)
        idx = bisect.bisect_left(starts, self.now)
        if idx >= len(starts):
            raise Reject("end_of_data", "no more bars")
        target_idx = min(idx + bars - 1, len(starts) - 1)
        # new_now = start of the bar AFTER the last advanced bar, so all
        # advanced bars are complete (start+300 <= new_now).
        new_now = starts[target_idx] + BAR_SECONDS
        if new_now > self.end_ts:
            new_now = self.end_ts
        old_now = self.now
        events = self._process_bar_events(old_now, new_now)
        self.now = new_now
        self._record({"type": "advance", "bars": bars,
                     "from_et": et_time_str(old_now), "to_et": et_time_str(new_now),
                     "events_during_advance": len(events)})
        return events

    def wait_until(self, target_ts):
        if target_ts < self.now:
            raise Reject("time_in_past", "now %s target %s" % (et_time_str(self.now), et_time_str(target_ts)))
        if target_ts > self.end_ts:
            target_ts = self.end_ts
        if target_ts == self.now:
            return []
        old_now = self.now
        events = self._process_bar_events(old_now, target_ts)
        self.now = target_ts
        self._record({"type": "wait", "from_et": et_time_str(old_now), "to_et": et_time_str(target_ts),
                      "events_during_wait": len(events)})
        return events

    # -- memory --------------------------------------------------------
    def memory_get(self):
        return dict(self.memory)

    def memory_set(self, patch):
        if not isinstance(patch, dict):
            raise Reject("bad_memory", "memory patch must be an object")
        self.memory.update(patch)
        return dict(self.memory)

    # -- checkpoint / resume ------------------------------------------
    def checkpoint_path(self):
        return os.path.join(self.session_dir, "checkpoint.json")

    def ledger_path(self):
        return os.path.join(self.session_dir, "ledger.jsonl")

    def decisions_path(self):
        return os.path.join(self.session_dir, "decisions.jsonl")

    def opportunities_path(self):
        return os.path.join(self.session_dir, "opportunities.jsonl")

    def scans_path(self):
        return os.path.join(self.session_dir, "scans.jsonl")

    def append_opportunity_file(self, rec):
        with open(self.opportunities_path(), "a") as f:
            f.write(json.dumps(rec) + "\n")

    def append_scan_file(self, rec):
        with open(self.scans_path(), "a") as f:
            f.write(json.dumps(rec) + "\n")

    def append_ledger_file(self, event):
        with open(self.ledger_path(), "a") as f:
            f.write(json.dumps(event) + "\n")

    def append_decision_file(self, record):
        """Append one decision record. The driver must pass its own
        decision_time (sim time at decision); the simulator does NOT
        re-stamp it."""
        with open(self.decisions_path(), "a") as f:
            f.write(json.dumps(record) + "\n")

    def checkpoint(self):
        state = {
            "format": "arena-sim-1",
            "trader_id": self.trader_id,
            "now": self.now,
            "cash": self.cash,
            "positions": self.positions,
            "ledger": self.ledger,
            "daily_pnl": self.daily_pnl,
            "seq": self._seq,
            "plans": self.plans,
            "plan_seq": self._plan_seq,
            "memory": self.memory,
            "decisions": self._decisions,
            "fills": self._trades,
            "risk_budget": self.risk_budget,
            "daily_loss_limit": self.daily_loss_limit,
            "loose": self.loose,
            "risk_tier": self.risk_tier,
            "injected": self.injected,
            "max_positions": self.max_positions,
            "freq_mode": self.freq_mode,
            "architecture": self.architecture,
            "start_capital": self.start_capital,
            "benchmark": self.benchmark,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
        }
        tmp = self.checkpoint_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, self.checkpoint_path())
        return self.checkpoint_path()

    @classmethod
    def resume(cls, session_dir, trader_id, market_dir):
        sim = cls(session_dir, trader_id, market_dir)
        path = sim.checkpoint_path()
        with open(path) as f:
            state = json.load(f)
        if state.get("format") != "arena-sim-1":
            raise ValueError("bad checkpoint format")
        # a checkpoint belongs to its own trader; a mismatched
        # --trader-id must fail loudly, never silently load another
        # trader's state.
        if state.get("trader_id") not in (None, trader_id):
            raise ValueError("checkpoint trader_id %r != %r" % (state.get("trader_id"), trader_id))
        sim.now = state["now"]
        sim.cash = state["cash"]
        sim.positions = state["positions"]
        sim.ledger = state["ledger"]
        sim.daily_pnl = state["daily_pnl"]
        sim._seq = state["seq"]
        sim.plans = state.get("plans", {})
        sim._plan_seq = state.get("plan_seq", 0)
        sim.memory = state.get("memory", {})
        sim._decisions = state.get("decisions", 0)
        sim._trades = state.get("fills", 0)
        sim.risk_budget = state.get("risk_budget", DEFAULT_RISK_BUDGET)
        sim.daily_loss_limit = state.get("daily_loss_limit", DEFAULT_DAILY_LOSS)
        sim.max_positions = state.get("max_positions", MAX_POSITIONS)
        sim.loose = state.get("loose", sim.risk_budget >= LOOSE_RISK_BUDGET)
        sim.risk_tier = state.get("risk_tier", "loose" if sim.loose else "baseline")
        sim.injected = state.get("injected", [])
        sim.start_capital = state.get("start_capital", START_CAPITAL)
        sim.benchmark = state.get("benchmark", BENCHMARK)
        sim.freq_mode = state.get("freq_mode", "F0")
        sim.architecture = state.get("architecture", "A")
        sim.start_ts = state["start_ts"]
        sim.end_ts = state["end_ts"]
        # ledger.jsonl is the audit authority. If the process
        # crashed between appending a fill to ledger.jsonl and
        # checkpointing, the file holds events the checkpoint ledger
        # lost; re-attach any event whose seq is ahead of the checkpoint.
        try:
            lp = sim.ledger_path()
            if os.path.exists(lp):
                seen = {e.get("seq") for e in sim.ledger}
                with open(lp) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        ev = json.loads(line)
                        if ev.get("seq") is not None and ev["seq"] not in seen:
                            sim.ledger.append(ev)
                            seen.add(ev["seq"])
                            sim._seq = max(sim._seq, ev["seq"])
        except (OSError, ValueError):
            pass
        return sim


def run_repl(session_dir, trader_id, market_dir, resume_flag,
             risk_budget=None, daily_loss_limit=None, max_positions=None,
             freq_mode="F0", architecture="A", start_ts=None, end_ts=None,
             start_capital=None, benchmark=None):
    if resume_flag and os.path.exists(os.path.join(session_dir, "checkpoint.json")):
        sim = ArenaSimulator.resume(session_dir, trader_id, market_dir)
        # --resume with a different risk budget / daily loss /
        # max positions must fail loudly instead of silently ignoring
        # the new flags (checkpoint wins). freq_mode / architecture
        # have CLI defaults, so a mismatch there cannot be detected
        # and stays checkpoint-wins by design.
        for _name, _want, _have in (
                ("risk_budget", risk_budget, sim.risk_budget),
                ("daily_loss_limit", daily_loss_limit, sim.daily_loss_limit),
                ("max_positions", max_positions, sim.max_positions)):
            if _want is not None and _want != _have:
                sys.stdout.write(json.dumps(
                    {"ok": False, "error": "resume_param_mismatch",
                     "detail": "%s %s != checkpoint %s" % (_name, _want, _have)}) + "\n")
                sys.stdout.flush()
                return 2
    else:
        sim = ArenaSimulator(session_dir, trader_id, market_dir,
                          start_ts=start_ts, end_ts=end_ts,
                          risk_budget=risk_budget,
                          daily_loss_limit=daily_loss_limit,
                          max_positions=max_positions,
                          freq_mode=freq_mode, architecture=architecture,
                          start_capital=start_capital, benchmark=benchmark)
        sim._record({"type": "session_start", "trader_id": trader_id,
                    "start_et": et_time_str(sim.start_ts), "end_et": et_time_str(sim.end_ts),
                    "cash": sim.cash, "risk_budget": sim.risk_budget,
                    "daily_loss_limit": sim.daily_loss_limit,
                    "freq_mode": sim.freq_mode, "architecture": sim.architecture})
        sim.checkpoint()
    sys.stdout.write(json.dumps({"ok": True, "event": "ready", **sim.state_summary()}) + "\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            sys.stdout.write(json.dumps({"ok": False, "error": "bad_json", "detail": str(e)}) + "\n")
            sys.stdout.flush()
            continue
        action = req.get("action")
        try:
            if action == "view":
                out = sim.view(req["symbol"], lookback=int(req.get("bars", 120)))
                resp = {"ok": True, "action": "view", **out}
            elif action == "scan":
                out = sim.scan(top_n=int(req.get("top_n", 40)),
                               min_price=float(req.get("min_price", 1.0)),
                               max_price=float(req.get("max_price", 500.0)),
                               include_etf=bool(req.get("include_etf", True)))
                resp = {"ok": True, "action": "scan", **out}
            elif action == "inject_candidates":
                # an external scanner injects its Top 20-40 here;
                # scan() returns them under "injected", separate from
                # the simulator's own categories.
                out = sim.inject_candidates(req.get("candidates", []))
                sim.append_ledger_file(sim.ledger[-1])
                resp = {"ok": True, "action": "inject_candidates", **out}
            elif action == "stats":
                # read-only zero-volume / session fill summary.
                resp = {"ok": True, "action": "stats", **sim.ledger_stats()}
            elif action == "qty_calc":
                out = sim.qty_calc(req["symbol"], req["stop"],
                                   req.get("risk_budget"))
                resp = {"ok": True, "action": "qty_calc", **out}
            elif action == "buy":
                dt = req.get("decision_time")
                ev = sim.buy(req["symbol"], int(req["qty"]), req["stop"],
                             req.get("target"), req.get("kind", "DAY"),
                             decision_time=(parse_time(dt) if dt is not None else None))
                sim.append_ledger_file(ev)
                resp = {"ok": True, "action": "buy", "fill": ev}
            elif action == "sell":
                dt = req.get("decision_time")
                ev = sim.sell(req["symbol"], int(req["qty"]),
                              decision_time=(parse_time(dt) if dt is not None else None))
                sim.append_ledger_file(ev)
                resp = {"ok": True, "action": "sell", "fill": ev}
            elif action == "plan":
                pid = sim.add_plan(req.get("plan", {}))
                resp = {"ok": True, "action": "plan", "plan_id": pid}
            elif action == "plans":
                resp = {"ok": True, "action": "plans",
                        "plans": [p for p in sim.plans.values() if p.get("status") == "active"]}
            elif action == "cancel_plan":
                pid = req.get("plan_id")
                if pid in sim.plans and sim.plans[pid].get("status") == "active":
                    sim.plans[pid]["status"] = "cancelled"
                    sim._record({"type": "plan_cancelled", "plan_id": pid,
                                 "symbol": sim.plans[pid]["symbol"], "by": "trader"})
                    resp = {"ok": True, "action": "cancel_plan", "plan_id": pid}
                else:
                    resp = {"ok": False, "error": "plan_not_found", "detail": str(pid)}
            elif action == "advance":
                events = sim.advance(bars=int(req.get("bars", 1)))
                for ev in events:
                    sim.append_ledger_file(ev)
                resp = {"ok": True, "action": "advance", "events": events}
            elif action == "wait_until":
                target = parse_time(req["time"])
                events = sim.wait_until(target)
                for ev in events:
                    sim.append_ledger_file(ev)
                resp = {"ok": True, "action": "wait_until", "events": events}
            elif action == "memory_get":
                resp = {"ok": True, "action": "memory_get", "memory": sim.memory_get()}
            elif action == "memory_set":
                mem = sim.memory_set(req.get("memory", {}))
                resp = {"ok": True, "action": "memory_set", "memory": mem}
            elif action == "decision":
                # Record a decision (BUY/SELL/WAIT/PLAN) with the driver's
                # own decision_time. The simulator does not re-stamp it.
                rec = dict(req.get("record", {}))
                if "decision_time" in rec and rec["decision_time"] is not None:
                    # a supplied decision_time must equal the
                    # current sim time; a stale/wrong one is rejected
                    # (an earlier QA run once filed 04:00 for a 12:20 fill).
                    try:
                        _dt = parse_time(rec["decision_time"])
                    except (ValueError, TypeError):
                        raise Reject("bad_decision_time", str(rec["decision_time"]))
                    if _dt != sim.now:
                        raise Reject("bad_decision_time",
                                     "decision_time %s != sim now %s" % (
                                         et_time_str(_dt), et_time_str(sim.now)))
                    rec["decision_time"] = _dt
                    rec["decision_time_et"] = et_time_str(_dt)
                else:
                    rec["decision_time"] = sim.now
                    rec["decision_time_et"] = et_time_str(sim.now)
                sim._decisions += 1
                sim.append_decision_file(rec)
                resp = {"ok": True, "action": "decision", "decisions": sim._decisions}
            elif action == "status":
                resp = {"ok": True, "action": "status", **sim.state_summary(),
                        "ledger_tail": sim.ledger[-10:]}
            elif action == "checkpoint":
                p = sim.checkpoint()
                resp = {"ok": True, "action": "checkpoint", "path": p}
            elif action == "exit":
                sim.checkpoint()
                resp = {"ok": True, "action": "exit"}
                sys.stdout.write(json.dumps({**resp, **sim.state_summary()}) + "\n")
                sys.stdout.flush()
                return 0
            else:
                resp = {"ok": False, "error": "unknown_action", "detail": str(action)}
        except Reject as r:
            ev = sim._record({"type": "reject", "action": action,
                              "code": r.code, "detail": r.detail,
                              "request": {k: v for k, v in req.items() if k != "action"}})
            sim.append_ledger_file(ev)
            resp = {"ok": False, "error": r.code, "detail": r.detail, "action": action}
        except Exception as e:
            resp = {"ok": False, "error": "internal_error", "detail": "%s: %s" % (type(e).__name__, e)}
        resp = {**resp, **sim.state_summary()}
        sim.checkpoint()
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    sim.checkpoint()
    return 0


def main():
    import argparse
    ap = argparse.ArgumentParser(
        description="llm-trader-arena continuous-clock simulator (JSON-lines REPL).")
    ap.add_argument("--session-dir", required=True)
    ap.add_argument("--trader-id", required=True)
    ap.add_argument("--market-dir",
                    default=os.environ.get("ARENA_MARKET_DIR", "sample_data"),
                    help="directory of <SYMBOL>.json.gz bar files "
                         "(default: $ARENA_MARKET_DIR or ./sample_data)")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--start", default=None,
                    help="window start, ISO-8601 (default: $ARENA_START or sample window)")
    ap.add_argument("--end", default=None,
                    help="window end, ISO-8601 (default: $ARENA_END or sample window)")
    ap.add_argument("--start-capital", type=float, default=None)
    ap.add_argument("--benchmark", default=None,
                    help="bar-grid / relative-strength symbol (default: $ARENA_BENCHMARK or QQQ)")
    ap.add_argument("--risk-budget", type=float, default=None)
    ap.add_argument("--daily-loss-limit", type=float, default=None)
    ap.add_argument("--max-positions", type=int, default=None)
    ap.add_argument("--freq-mode", default="F0",
                    help="free-form experiment label stored in the checkpoint")
    ap.add_argument("--architecture", default="A",
                    help="free-form experiment label stored in the checkpoint")
    args = ap.parse_args()
    return run_repl(args.session_dir, args.trader_id, args.market_dir, args.resume,
                    risk_budget=args.risk_budget,
                    daily_loss_limit=args.daily_loss_limit,
                    max_positions=args.max_positions,
                    freq_mode=args.freq_mode, architecture=args.architecture,
                    start_ts=parse_time(args.start) if args.start else None,
                    end_ts=parse_time(args.end) if args.end else None,
                    start_capital=args.start_capital,
                    benchmark=args.benchmark)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Trader driver: run one LLM trader through the arena simulator.

The driver drives the simulator REPL (arena/simulator.py) and calls an
LLM for each decision. Two backends:

- "openai-compatible" (default): any OpenAI-compatible chat-completions
  API. Base URL, model and key come from the trader config's "llm"
  section and/or the LLM_BASE_URL / LLM_MODEL / LLM_API_KEY
  environment variables (environment wins). Keys may also live in a
  keys.env file (see examples/keys.env.example); point ARENA_KEYS_ENV
  at it. Never commit a real key.
- "file-agent": an external agent answers each decision through a file
  handoff in the session dir (pending_decision.json -> decision.json).
  Useful when the "model" is an agent harness rather than an API.

Usage:
  python3 -m arena.driver --config examples/personas/momentum.json
  python3 arena/driver.py --config <trader.json> [--resume]

Trader config (JSON):
  {
    "trader_id": "momentum_01",
    "architecture": "A",
    "freq_mode": "F0",
    "risk_budget": 3.5,
    "daily_loss_limit": 12.0,
    "check_interval_bars": 6,
    "persona_file": "momentum.md",
    "max_decisions": 4000,
    "scan_every": 3,
    "llm": {"provider": "openai-compatible",
            "base_url": "https://api.example.com/v1",
            "model": "your-model-name",
            "temperature": 0.7, "max_tokens": 1500}
  }

Paths: market data from $ARENA_MARKET_DIR (default ./sample_data),
sessions under $ARENA_SESSION_DIR (default ./sessions), persona_file
resolved relative to the config file, then $ARENA_PERSONA_DIR, then
the current directory. The exam window can be set with "start"/"end"
in the config or ARENA_START/ARENA_END.

The driver:
- advances the simulator bar by bar (continuous observation);
- scans the full market on a schedule and hands the top candidates to
  the LLM (the scanner discovers, the LLM decides);
- keeps the trader's memory in the simulator and hands it to the LLM
  on every call;
- computes D-formula quantities with an estimated sizing budget that
  leaves slippage headroom under the simulator's hard risk cap;
- records every decision with its decision_time in decisions.jsonl;
- checkpoints after every step, so a run can resume after a crash or
  a suspended host. An LLM failure never advances the clock.

LLM decision contract (the model must reply with exactly one JSON
object, no other text):
  {
    "action": "BUY" | "SELL" | "WAIT" | "PLAN" | "CANCEL_PLAN",
    "symbol": "DEMO",
    "qty": "d_qty" | 5,
    "stop": 71.2,
    "target": 76.0,
    "kind": "DAY" | "SWING",
    "plan": {...},            // for PLAN
    "plan_id": "plan_3",      // for CANCEL_PLAN
    "next_check_bars": 6,     // bars until the next decision
    "reason": "one or two short sentences",
    "memory_update": {...}    // partial memory patch
  }
On BUY, qty "d_qty" means: ask the simulator for the D-formula qty
with the estimated budget and the given stop. An explicit int is used
as-is (still subject to the simulator's risk cap). On WAIT, nothing
is executed; the clock advances by next_check_bars.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error

_HERE = os.path.dirname(os.path.abspath(__file__))
SIM = os.path.join(_HERE, "simulator.py")
MARKET = os.environ.get("ARENA_MARKET_DIR", "sample_data")
KEYS_ENV = os.environ.get("ARENA_KEYS_ENV", "keys.env")

EST_BUDGET = 3.20       # estimated sizing budget; simulator caps actual risk
EST_BUDGET_LOOSE = 6.50  # estimated budget for the loose risk tier


def load_keys(path=None):
    """Load KEY=VALUE pairs from a keys.env file, overlaid by the
    process environment (environment wins). Missing file is fine."""
    keys = {}
    path = path or KEYS_ENV
    if path and os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                keys[k.strip()] = v.strip().strip('"').strip("'")
    for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        if os.environ.get(name):
            keys[name] = os.environ[name]
    return keys


class LLM:
    """Minimal OpenAI-compatible chat-completions client.

    Works with any provider exposing POST {base_url}/chat/completions
    with a Bearer key. Retries transient failures with backoff; a
    failure raises, and the run loop treats that as "stop, do not
    advance the clock" after one retry at the same sim time.
    """

    def __init__(self, base_url, api_key, model, temperature=0.7,
                 max_tokens=3000):
        if not base_url or "example.com" in base_url:
            raise RuntimeError(
                "set llm.base_url in the config or LLM_BASE_URL in the "
                "environment to your provider's OpenAI-compatible base URL")
        if not model or model == "your-model-name":
            raise RuntimeError(
                "set llm.model in the config or LLM_MODEL in the environment")
        if not api_key:
            raise RuntimeError(
                "set LLM_API_KEY in the environment or in your keys.env file")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.provider = "openai-compatible"
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.calls = 0
        self.failures = 0

    def chat(self, messages, timeout=120, brain="fast"):
        """Return the assistant text (or raise after all retries).

        `brain` ("fast" / "slow") is accepted for interface parity with
        the file-agent backend; API backends do not distinguish brains
        (the slow brain is just a different prompt on a slower cadence).
        """
        last_err = None
        for attempt in range(6):
            body = json.dumps({
                "model": self.model,
                "messages": messages,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
            }).encode()
            req = urllib.request.Request(
                self.base_url + "/chat/completions", data=body, method="POST",
                headers={"Authorization": "Bearer " + self.api_key,
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode())
                self.calls += 1
                choices = data.get("choices") or []
                if not choices:
                    return ""
                content = choices[0].get("message", {}).get("content")
                return content if content is not None else ""
            except urllib.error.HTTPError as e:
                last_err = "HTTP %s %s" % (e.code, e.read()[:200].decode(errors="ignore"))
                self.failures += 1
                if e.code in (429, 500, 502, 503):
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(last_err)
            except Exception as e:  # timeout, connection reset, JSON error
                last_err = "%s: %s" % (type(e).__name__, e)
                self.failures += 1
                time.sleep(2 * (attempt + 1))
                continue
        raise RuntimeError("LLM failed after retries: %s" % last_err)


class FileAgentLLM:
    """File-handoff backend: an external agent answers each decision.

    Same chat() interface as LLM, so the run loop is unchanged. The
    driver writes pending_decision.json (the full prompt) into the
    session dir and polls for decision.json written by the agent.
    Every decision is tagged with its decision_id, so a stale reply
    can never be consumed. The agent must reply with
    {"decision_id": <same id>, "content": "<one JSON object as text>"}.
    """

    POLL_SECS = 5
    TIMEOUT_SECS = 7200  # 2h per decision attempt; the run loop retries
                        # once at the same sim time, then records
                        # LLM_ERROR and stops (never advances).

    def __init__(self, session_dir, trader_id):
        self.session_dir = session_dir
        self.trader_id = trader_id
        self.provider = "file-agent"
        self.model = "file-agent"
        self.calls = 0
        self.failures = 0
        self._seq = 0
        # Resume-safe seq: a restart must never reuse decision_ids
        # from a previous incarnation. chat() persists each seq to
        # agent_seq.json; resume picks it up here.
        try:
            with open(os.path.join(session_dir, "agent_seq.json")) as f:
                self._seq = int(json.load(f).get("seq", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        # Drop any stale handoff files from a previous incarnation.
        for name in ("pending_decision.json", "decision.json"):
            try:
                os.remove(os.path.join(session_dir, name))
            except OSError:
                pass

    @staticmethod
    def _atomic_write(path, obj):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def chat(self, messages, timeout=120, brain="fast"):
        self._seq += 1
        self._atomic_write(os.path.join(self.session_dir, "agent_seq.json"),
                           {"seq": self._seq, "trader_id": self.trader_id})
        decision_id = "%s-d%04d" % (self.trader_id, self._seq)
        system = ""
        prompt = ""
        for m in messages:
            if m.get("role") == "system":
                system = m.get("content", "")
            elif m.get("role") == "user":
                prompt = m.get("content", "")
        kind = "slow" if brain == "slow" else ("repair" if "re-output" in prompt else "decision")
        pending = {
            "seq": self._seq,
            "decision_id": decision_id,
            "kind": kind,
            "brain": brain,
            "model": "file-agent",
            "trader_id": self.trader_id,
            "system": system,
            "prompt": prompt,
            "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self._atomic_write(os.path.join(self.session_dir, "pending_decision.json"), pending)
        deadline = time.time() + self.TIMEOUT_SECS
        dpath = os.path.join(self.session_dir, "decision.json")
        while time.time() < deadline:
            try:
                with open(dpath) as f:
                    ans = json.load(f)
                if isinstance(ans, dict) and ans.get("decision_id") == decision_id:
                    content = ans.get("content", "")
                    if isinstance(content, str) and content.strip():
                        self.calls += 1
                        try:
                            os.remove(dpath)
                        except OSError:
                            pass
                        return content
            except (OSError, ValueError):
                pass  # not ready / half-written; keep polling
            time.sleep(self.POLL_SECS)
        self.failures += 1
        raise RuntimeError("agent decision timeout %ds (no decision.json for %s)" % (
            self.TIMEOUT_SECS, decision_id))


class Sim:
    """JSON-lines client for the arena simulator REPL."""

    def __init__(self, session_dir, trader_id, resume, cfg):
        market = cfg.get("market_dir") or MARKET
        cmd = [sys.executable, SIM, "--session-dir", session_dir,
               "--trader-id", trader_id, "--market-dir", market]
        if resume and os.path.exists(os.path.join(session_dir, "checkpoint.json")):
            cmd.append("--resume")
        else:
            cmd += ["--risk-budget", str(cfg.get("risk_budget", 3.5)),
                    "--daily-loss-limit", str(cfg.get("daily_loss_limit", 12.0)),
                    "--freq-mode", cfg.get("freq_mode", "F0"),
                    "--architecture", cfg.get("architecture", "A")]
            if cfg.get("start"):
                cmd += ["--start", str(cfg["start"])]
            if cfg.get("end"):
                cmd += ["--end", str(cfg["end"])]
            if cfg.get("start_capital") is not None:
                cmd += ["--start-capital", str(cfg["start_capital"])]
            if cfg.get("benchmark"):
                cmd += ["--benchmark", str(cfg["benchmark"])]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.ready = self._read()

    def _read(self):
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError("simulator exited")
        return json.loads(line)

    def send(self, obj):
        self.p.stdin.write(json.dumps(obj) + "\n")
        self.p.stdin.flush()
        return self._read()

    def close(self):
        try:
            self.send({"action": "exit"})
        except Exception:
            pass
        try:
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()



def fmt_bars(bars):
    """Compact bar list: 'MM-DD HH:MM O/H/L/C/V' one per line
    (newest last). Times are America/New_York.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    lines = []
    for b in bars:
        dt = datetime.fromtimestamp(b[0], tz=et)
        lines.append("%s O%.2f H%.2f L%.2f C%.2f V%d" % (
            dt.strftime("%m-%d %H:%M"), b[1], b[2], b[3], b[4], b[5]))
    return "\n".join(lines)


def _fmt_scan(scan):
    """One-line-per-category scan summary (shared by both brains)."""
    scan_txt = []
    if scan:
        for cat, items in scan.get("categories", {}).items():
            if not items:
                continue
            top = items[:5]
            scan_txt.append("## %s: %s" % (
                cat, ", ".join("%s $%.2f mom5 %.2f%% rvol %.1f" % (
                    it["symbol"], it.get("price", 0) or 0,
                    it.get("mom5_pct", 0) or 0, it.get("rvol", 0) or 0)
                    for it in top)))
    return "\n".join(scan_txt) if scan_txt else "(no scan this round)"


def build_prompt(persona, state, memory, scan, pos_views, freq_hint, note="", slow_view=None):
    """Assemble the LLM prompt for one decision round.

    slow_view: the optional slow-cadence market view (architecture
    "C"); shown to the fast decision loop as its own section.
    """
    pos_txt = []
    for sym, view in pos_views.items():
        pos_txt.append("[Position %s]\n%s" % (sym, view))
    scan_txt = _fmt_scan(scan)
    mem_txt = json.dumps(memory, ensure_ascii=False) if memory else "{}"
    slow_txt = ""
    if slow_view:
        slow_txt = ("# Slow-cadence market view (environment / direction / "
                    "leading groups / main opportunities)\n"
                    + json.dumps(slow_view, ensure_ascii=False))
    positions = state.get("positions", {})
    pos_summary = []
    for sym, p in positions.items():
        pos_summary.append("%s %d sh @%.2f stop %.2f target %s %s" % (
            sym, p["qty"], p["entry_price"], p["stop"],
            p.get("target"), p.get("kind")))
    return """%s

# Current state (America/New_York %s)
Cash $%.2f, open positions %d, daily P&L %s.
Positions: %s
Memory: %s
%s

# Full-market scan (top candidates; for discovering opportunities only,
# the trade decision is yours)
%s

# Recent bars for held symbols
%s

%s

The $ price in the scan table is that symbol's latest completed-bar
close. Entry, stop and target must be based on it; never invent a
price from memory.
Hard rules (no look-ahead, no overfitting): decide only from the data
in this prompt -- the scan table, held-symbol bars, memory, and the
slow view. Never use any knowledge from training data about how these
symbols moved after the timestamp above; that is look-ahead bias and
invalidates the exam. Never bet on the overall direction of the whole
exam window. Judge each step from completed bars only.
Reply with exactly one JSON object (no other text, no markdown fence,
no extra fields). Fields: action, symbol, qty, stop, target, kind,
plan, plan_id, next_check_bars, reason, memory_update. kind must be
DAY (closed intraday) or SWING (may hold overnight). Keep reason
short.
Extended-hours trading (before 09:30, after 16:00 ET) is allowed, but
extended-hours bars are often zero-volume: such fills are flagged
unreliable (zero_volume, reliable=False) and scored separately.
Regular hours (09:30-16:00) are the reliable yardstick.
Sizing: qty "d_qty" lets the simulator compute shares with the D
formula and an estimated budget ($3.20 baseline / $6.50 loose tier).
The stop must be a real structural stop below the current price;
never narrow it just to make a trade fit. Planned stop-loss risk per
trade must stay within your risk budget ($3.50 baseline / $7.00
loose), enforced by the D formula and the simulator. There is no cap
on stop distance itself -- a wider structural stop simply yields
fewer shares. next_check_bars is how many 5-minute bars until you
want to decide again (1-12).
%s
""" % (persona, state.get("now_et", ""), state.get("cash", 0),
       len(positions), json.dumps(state.get("daily_pnl", {}), ensure_ascii=False),
       "; ".join(pos_summary) if pos_summary else "none",
       mem_txt,
       slow_txt,
       scan_txt,
       "\n".join(pos_txt) if pos_txt else "(no positions)",
       freq_hint,
       ("Feedback on your last action: " + note) if note else "")


def build_slow_prompt(persona, state, memory, scan, freq_hint):
    """Slow-cadence prompt (architecture "C"): judge the market, not trades.

    The slow loop runs on a coarse cadence and judges the market
    environment, direction, leading groups and main opportunities.
    It returns a JSON market view (not a trade decision); the driver
    stores it in memory and shows it to the fast decision loop.
    """
    positions = state.get("positions", {})
    mem_txt = json.dumps(memory, ensure_ascii=False) if memory else "{}"
    return """%s

# Current market state (America/New_York %s)
Cash $%.2f, open positions %d, daily P&L %s.
Positions: %s
Memory: %s

# Full-market scan (top candidates)
%s

%s

You are the slow loop: judge only the market environment, direction,
leading groups and main opportunities. Do not make single-trade
decisions.
Hard rules (no look-ahead, no overfitting): judge only from the scan
table and positions in this prompt. Never use training-data knowledge
of how these symbols moved after the timestamp above, and never infer
direction from the overall move of the whole exam window.
Reply with exactly one JSON object (no other text, no markdown fence).
Fields: direction (bull/bear/neutral), leading_sectors (up to 3),
opportunities (up to 5, each with symbol, setup, strength),
risk_stance (normal/cautious/aggressive), summary (one short sentence).
""" % (persona, state.get("now_et", ""), state.get("cash", 0),
       len(positions), json.dumps(state.get("daily_pnl", {}), ensure_ascii=False),
       "; ".join("%s %d sh @%.2f" % (s, p["qty"], p["entry_price"])
                 for s, p in positions.items()) if positions else "none",
       mem_txt,
       _fmt_scan(scan),
       freq_hint)


def parse_view(text):
    """Parse the slow brain's market-view JSON (tolerant)."""
    try:
        obj = parse_decision(text)
    except ValueError:
        return None
    if not isinstance(obj, dict) or "direction" not in obj:
        return None
    return obj


def parse_decision(text):
    """Extract one JSON object from the model reply."""
    if not text:
        raise ValueError("empty reply from LLM")
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t[3:]
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    start = t.find("{")
    if start < 0:
        raise ValueError("no JSON object in reply: %r" % text[:300])
    try:
        obj, _ = json.JSONDecoder().raw_decode(t[start:])
    except json.JSONDecodeError as e:
        raise ValueError("JSON decode error %s in reply: %r" % (e, text[:500]))
    return obj


def session_of(et_str):
    """PRE / RTH / ATH from a 'YYYY-MM-DD HH:MM:SS EDT' string."""
    try:
        hhmm = et_str.split(" ")[1][:5]
        h, m = int(hhmm[:2]), int(hhmm[3:5])
    except Exception:
        return "?"
    if h < 9 or (h == 9 and m < 30):
        return "PRE"
    if h < 16:
        return "RTH"
    return "ATH"


def scan_bar_time(scan):
    """Newest candidate bar_time_et in a scan result, or None."""
    latest = None
    for items in (scan or {}).get("categories", {}).values():
        for it in items or []:
            bt = it.get("bar_time_et")
            if bt and (latest is None or bt > latest):
                latest = bt
    return latest


def _resolve_persona(cfg):
    """persona_file: as given, else relative to the config file's
    directory, else $ARENA_PERSONA_DIR, else the current directory."""
    name = cfg["persona_file"]
    candidates = [name]
    if cfg.get("_config_dir"):
        candidates.append(os.path.join(cfg["_config_dir"], name))
    if os.environ.get("ARENA_PERSONA_DIR"):
        candidates.append(os.path.join(os.environ["ARENA_PERSONA_DIR"], name))
    for cand in candidates:
        if os.path.exists(cand):
            return cand
    raise FileNotFoundError("persona_file not found: %s (tried %s)"
                            % (name, ", ".join(candidates)))


def run(cfg, resume):
    trader_id = cfg["trader_id"]
    session_root = cfg.get("session_dir") or os.environ.get(
        "ARENA_SESSION_DIR", "sessions")
    session_dir = os.path.join(session_root, trader_id)
    os.makedirs(session_dir, exist_ok=True)
    with open(_resolve_persona(cfg), encoding="utf-8") as f:
        persona = f.read()
    keys = load_keys(cfg.get("keys_env"))
    llm_cfg = cfg.get("llm", {})
    provider = llm_cfg.get("provider", "openai-compatible")
    if provider in ("file-agent", "agent"):
        # File-handoff backend: no API key, an external agent decides.
        provider = "file-agent"
        llm = FileAgentLLM(session_dir, trader_id)
    else:
        base_url = keys.get("LLM_BASE_URL") or llm_cfg.get("base_url")
        model = keys.get("LLM_MODEL") or llm_cfg.get("model")
        api_key = keys.get("LLM_API_KEY") or llm_cfg.get("api_key")
        llm = LLM(base_url, api_key, model,
                  temperature=llm_cfg.get("temperature", 0.7),
                  max_tokens=llm_cfg.get("max_tokens", 3000))
    sim = Sim(session_dir, trader_id, resume, cfg)
    log_path = os.path.join(session_dir, "driver.log")

    def log(msg):
        with open(log_path, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        print(msg, flush=True)

    check_bars = int(cfg.get("check_interval_bars", 6))
    scan_every = int(cfg.get("scan_every", 3))
    max_decisions = int(cfg.get("max_decisions", 4000))
    freq_mode = cfg.get("freq_mode", "F0")
    _rb = cfg.get("risk_budget", 3.5)
    # D-formula sizing budget: the estimated budget leaves slippage
    # headroom under the hard cap. A smaller custom risk budget sizes
    # at its own budget instead of the baseline estimate.
    est_budget = EST_BUDGET_LOOSE if _rb >= 7.0 else min(EST_BUDGET, _rb)
    # Activity-level experiment labels. These set expectations only;
    # they never force a trade.
    freq_hints = {
        "F0": "Natural pace: no daily trade target. Act only on a genuinely good setup; otherwise WAIT.",
        "F1": "Active pace: aim for several completed trades per day, but never force one without a real setup.",
        "F2": "High-activity pace: short holding periods and fast re-entry are encouraged when real candidates exist.",
        "F3": "Stress pace: trade very frequently from real candidates only, to measure decision quality under load.",
    }
    freq_hint = freq_hints.get(freq_mode, freq_hints["F0"])
    # Architecture "C": a slow-cadence market view plus the fast
    # decision loop. Two separate LLM calls, two cadences -- not one
    # prompt pretending to be two brains.
    slow_every = int(cfg.get("slow_every", 6))
    slow_view = None

    log("trader %s start resume=%s arch=%s freq=%s risk=%s llm=%s/%s" % (
        trader_id, resume, cfg.get("architecture"), freq_mode, cfg.get("risk_budget"),
        provider, getattr(llm, "model", "")))
    log("sim ready: %s cash=%.2f" % (sim.ready.get("now_et"), sim.ready.get("cash", 0)))

    decisions = sim.ready.get("decisions", 0)
    if provider == "file-agent":
        # Floor the handoff seq at the recorded decision count so a
        # resumed run can never re-issue an old decision_id.
        llm._seq = max(llm._seq, decisions)
    steps = 0
    scan_cache = None
    scan_step = 0
    consecutive_errors = 0
    last_note = ""
    try:
        while decisions < max_decisions:
            steps += 1
            st = sim.send({"action": "status"})
            if not st.get("ok"):
                log("status failed: %s" % st)
                break
            now = st["now"]
            mem = sim.send({"action": "memory_get"}).get("memory", {})
            scan_stale_session = False
            if scan_cache is not None:
                bt = scan_bar_time(scan_cache)
                if bt and session_of(bt) != session_of(st.get("now_et", "")):
                    scan_stale_session = True
            do_scan = ((steps % scan_every == 1) or (not st.get("positions") and steps % 2 == 1)
                       or scan_stale_session)
            if do_scan:
                try:
                    sc = sim.send({"action": "scan", "top_n": 20})
                    if sc.get("ok"):
                        scan_cache = sc
                        scan_step = steps
                except Exception as e:
                    log("scan error: %s" % e)
            pos_views = {}
            for sym in list(st.get("positions", {}).keys()):
                try:
                    v = sim.send({"action": "view", "symbol": sym, "bars": 24})
                    if v.get("ok") and v.get("bars"):
                        pos_views[sym] = fmt_bars(v["bars"])
                except Exception as e:
                    log("view %s error: %s" % (sym, e))
            # Slow loop (architecture "C"): runs every `slow_every` steps.
            # Advisory only: a slow-loop failure keeps the old view
            # and never stops the run.
            if cfg.get("architecture") == "C" and (slow_view is None or steps % slow_every == 1):
                try:
                    slow_text = llm.chat([
                        {"role": "system", "content": "You are the slow market-view loop of an autonomous trader. Reply with exactly one JSON object and no other text."},
                        {"role": "user", "content": build_slow_prompt(
                            persona, st, mem,
                            scan_cache if (scan_cache and steps - scan_step < scan_every * 2) else None,
                            freq_hint)},
                    ], brain="slow")
                    view = parse_view(slow_text)
                    if view:
                        slow_view = view
                        sim.send({"action": "memory_set", "memory": {"slow_view": view}})
                        log("slow view: %s" % json.dumps(view, ensure_ascii=False)[:200])
                    else:
                        log("slow view: unparsable, keep old view")
                except Exception as e:
                    log("slow view error (keep old view): %s" % e)
            prompt = build_prompt(persona, st, mem,
                                  scan_cache if (scan_cache and steps - scan_step < scan_every * 2) else None,
                                  pos_views, freq_hint, note=last_note, slow_view=slow_view)
            try:
                text = llm.chat([
                    {"role": "system", "content": "You are an autonomous AI trader. Reply with exactly one JSON object and no other text."},
                    {"role": "user", "content": prompt},
                ])
                try:
                    dec = parse_decision(text)
                except ValueError:
                    text2 = llm.chat([
                        {"role": "system", "content": "Reply with exactly one JSON object. No other text, no markdown, no explanation."},
                        {"role": "user", "content": "Your previous reply was not valid JSON. Please re-output the single JSON decision object in the same format."},
                    ])
                    dec = parse_decision(text2)
            except Exception as e:
                # An LLM failure must NOT advance the clock: time,
                # stop/target hits and DAY closes must never move on
                # without a model decision. Retry once at the SAME sim
                # time; on the second consecutive failure, record the
                # failure and stop for operator review.
                consecutive_errors += 1
                log("LLM error #%d (clock NOT advanced): %s" % (consecutive_errors, e))
                if consecutive_errors >= 2:
                    log("too many LLM errors, stopping at same sim time for operator review")
                    try:
                        sim.send({"action": "decision", "record": {
                            "trader_id": trader_id, "action": "LLM_ERROR",
                            "reason": "llm failed %d times in a row: %s" % (
                                consecutive_errors, str(e)[:200]),
                            "decision_time": now,
                            "decision_time_et": st.get("now_et")}})
                    except Exception as ee:
                        log("failed to record LLM_ERROR decision: %s" % ee)
                    break
                continue
            consecutive_errors = 0
            # Normalize the action once, BEFORE recording it, so
            # decisions.jsonl stores the upper-cased action the
            # simulator actually executed.
            action = str(dec.get("action", "WAIT")).upper()
            dec_record = dict(dec)
            dec_record["action"] = action
            # The reason is capped at 60 chars by the driver, not
            # just requested in the prompt.
            if isinstance(dec_record.get("reason"), str) and len(dec_record["reason"]) > 60:
                dec_record["reason"] = dec_record["reason"][:60]
            dec_record["decision_time"] = now
            dec_record["decision_time_et"] = st.get("now_et")
            dec_record["trader_id"] = trader_id
            if provider == "file-agent":
                dec_record["model"] = "file-agent"
            sim.send({"action": "decision", "record": dec_record})
            decisions += 1
            if isinstance(dec.get("memory_update"), dict) and dec["memory_update"]:
                sim.send({"action": "memory_set", "memory": dec["memory_update"]})
            next_bars = int(dec.get("next_check_bars") or check_bars)
            next_bars = max(1, min(12, next_bars))
            if action == "BUY" and dec.get("symbol"):
                sym = dec["symbol"]
                stop = dec.get("stop")
                target = dec.get("target")
                kind = str(dec.get("kind", "DAY")).upper()
                if kind not in ("DAY", "SWING"):
                    kind = "DAY"
                qty = dec.get("qty", "d_qty")
                # A JSON float qty like 5.0 is a valid int qty;
                # convert it instead of logging a misleading "qty=0,
                # stop too far" skip. Same for a digit string.
                if isinstance(qty, float) and float(qty).is_integer():
                    qty = int(qty)
                if isinstance(qty, str) and qty.lstrip("-").isdigit():
                    qty = int(qty)
                if qty == "d_qty":
                    try:
                        qc = sim.send({"action": "qty_calc", "symbol": sym, "stop": stop,
                                       "risk_budget": est_budget})
                        qty = qc.get("qty", 0) if qc.get("ok") else 0
                    except Exception as e:
                        log("qty_calc error: %s" % e)
                        qty = 0
                if isinstance(qty, int) and qty > 0:
                    r = sim.send({"action": "buy", "symbol": sym, "qty": qty,
                                  "stop": stop, "target": target, "kind": kind,
                                  "decision_time": now})
                    log("BUY %s x%d -> %s %s" % (sym, qty, "OK" if r.get("ok") else "REJ",
                                                 r.get("error", "")))
                    last_note = "BUY %s x%d %s" % (sym, qty, "filled" if r.get("ok") else ("rejected: " + str(r.get("error", ""))))
                else:
                    log("BUY %s skipped qty=%s" % (sym, qty))
                    last_note = ("BUY %s skipped: qty=0, the stop is too far from the entry " "price (per-share risk over the $%.2f estimated budget). Pick a " "tighter structural stop or a cheaper symbol next time." % (sym, est_budget))
            elif action == "SELL" and dec.get("symbol"):
                sym = dec["symbol"]
                qty = dec.get("qty", "all")
                pos = st.get("positions", {}).get(sym)
                if pos is None:
                    log("SELL %s skipped no position" % sym)
                else:
                    if qty in ("all", None):
                        qty = pos["qty"]
                    r = sim.send({"action": "sell", "symbol": sym, "qty": int(qty),
                                  "decision_time": now})
                    log("SELL %s x%s -> %s %s" % (sym, qty, "OK" if r.get("ok") else "REJ",
                                                  r.get("error", "")))
            elif action == "PLAN" and isinstance(dec.get("plan"), dict):
                r = sim.send({"action": "plan", "plan": dec["plan"]})
                log("PLAN -> %s %s" % ("OK" if r.get("ok") else "REJ", r.get("plan_id", r.get("error", ""))))
            elif action == "CANCEL_PLAN" and dec.get("plan_id"):
                r = sim.send({"action": "cancel_plan", "plan_id": dec["plan_id"]})
                log("CANCEL_PLAN %s -> %s" % (dec["plan_id"], r.get("ok")))
            else:
                log("WAIT %s" % (dec.get("reason", "")[:80]))
            adv = sim.send({"action": "advance", "bars": next_bars})
            if not adv.get("ok"):
                if adv.get("error") == "end_of_data":
                    log("end of data reached")
                    break
                log("advance failed: %s" % adv)
                break
            if steps % 50 == 0:
                s2 = sim.send({"action": "status"})
                log("step %d decisions=%d cash=%.2f pos=%d now=%s llm_calls=%d llm_fail=%d" % (
                    steps, decisions, s2.get("cash", 0), s2.get("open_positions", 0),
                    s2.get("now_et"), llm.calls, llm.failures))
    finally:
        try:
            sim.close()
        except Exception:
            pass
    log("trader %s done decisions=%d llm_calls=%d llm_fail=%d" % (
        trader_id, decisions, llm.calls, llm.failures))
    return 0


def main():
    ap = argparse.ArgumentParser(description="llm-trader-arena trader driver.")
    ap.add_argument("--config", required=True, help="trader config JSON path")
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()
    with open(args.config, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["_config_dir"] = os.path.dirname(os.path.abspath(args.config))
    return run(cfg, args.resume)


if __name__ == "__main__":
    raise SystemExit(main())

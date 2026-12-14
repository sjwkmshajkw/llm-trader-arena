#!/usr/bin/env python3
"""Generate the bundled synthetic sample market data.

Writes one <SYMBOL>.json.gz per symbol next to this script, in the
format the simulator reads:

    {"symbol": "ALPHA", "listing_name": "...", "listed_kind": "stock",
     "bars": [[start_unix_utc, open, high, low, close, volume], ...]}

Bars are 5-minute, start-time stamped, covering 04:00-20:00
America/New_York (pre-market, regular hours, after-hours) for two
trading days: 2024-01-02 and 2024-01-03. Prices are deterministic
synthetic paths (trend + sine wave) -- they are NOT real market data
and must not be used to draw any conclusion about real securities.
QQQ/ALPHA/BETA/GAMMA/DELTA are just labels; QQQ is the default benchmark symbol
whose bar grid drives the simulator clock.

Regenerate with:  python3 sample_data/generate_sample.py
"""
import gzip
import json
import math
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))

# symbol -> (start price, drift per bar, wave amplitude, wave period bars,
#            base volume, listing name, kind)
SYMBOLS = {
    "QQQ":   (400.0, 0.020, 0.60, 48, 900000, "Benchmark index ETF (synthetic)", "etf"),
    "ALPHA": (40.0,  0.008, 0.18, 36, 250000, "Alpha Corp (synthetic)", "stock"),
    "BETA":  (25.0, -0.004, 0.22, 30, 180000, "Beta Inc (synthetic)", "stock"),
    "GAMMA": (60.0,  0.012, 0.30, 42, 320000, "Gamma Systems (synthetic)", "stock"),
    "DELTA": (15.0, -0.002, 0.12, 24, 140000, "Delta Labs (synthetic)", "stock"),
}
DAYS = ["2024-01-02", "2024-01-03"]


def session_volume_factor(hour, minute):
    minutes = hour * 60 + minute
    if 570 <= minutes < 960:      # regular hours
        return 1.0
    return 0.08                    # extended hours: thin but non-zero


def gen(symbol, spec):
    price, drift, amp, period, base_vol, name, kind = spec
    bars = []
    i = 0
    close = price
    for day in DAYS:
        start = datetime.fromisoformat(day + "T04:00:00").replace(tzinfo=ET)
        for step in range(192):  # 04:00 .. 19:55, 5-minute bars
            t = start + timedelta(minutes=5 * step)
            wave = amp * math.sin(2 * math.pi * i / period)
            open_ = close
            close = price + drift * i + wave
            high = max(open_, close) + amp * 0.25 + 0.02
            low = min(open_, close) - amp * 0.25 - 0.02
            vol = int(base_vol * session_volume_factor(t.hour, t.minute)
                      * (1.0 + 0.5 * abs(math.sin(i / 7.0))))
            bars.append([int(t.timestamp()),
                         round(open_, 4), round(high, 4),
                         round(low, 4), round(close, 4), vol])
            i += 1
    return {"symbol": symbol, "listing_name": name,
            "listed_kind": kind, "bars": bars}


def main():
    for symbol, spec in SYMBOLS.items():
        data = gen(symbol, spec)
        path = os.path.join(HERE, symbol + ".json.gz")
        with gzip.open(path, "wt") as f:
            json.dump(data, f)
        print("wrote %s (%d bars)" % (path, len(data["bars"])))


if __name__ == "__main__":
    main()

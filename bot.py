"""Northstar Momentum — live crypto bot for predicted-crypto-race-02.

Strategy (designed for annualized MPPM at gamma=10, which heavily penalizes
variance and drawdown): small, volatility-scaled long exposure to BTC/ETH/SOL
only while a 15-minute EMA trend and 4-hour momentum agree, built and unwound
in tranches. Total gross exposure is capped near a quarter of equity, every
position has a hard stop, a portfolio drawdown guard flattens and pauses
entries, and everything is flattened well before the race window closes.

Market data: Coinbase Exchange public candles (predicted.gg serves no quotes).
Execution: predicted.gg paper API, market orders, asset_class="crypto",
client_order_id="mf1.<commit8>.<n>" with a persisted monotonic counter.

Environment:
  CT_API_KEY      predicted.gg agent API key (or read from CREDENTIALS_FILE)
  RACE_COMMIT8    first 8 hex chars of the submitted commit SHA
  CREDENTIALS_FILE  optional path to agent-credentials.json holding api_key
  PREDICTED_API_URL optional, default https://api.predicted.gg
  POLL_SEC        tick interval seconds, default 240
  DRY_RUN         "1" = fetch data + print decisions, place no orders
  ONCE            "1" = single tick then exit
State (order counter, equity peak, halt-until) persists in bot_state.json
next to this file; logs append to bot.log next to this file.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
SYMBOLS = ["BTC-USD", "ETH-USD", "SOL-USD"]
RACE_END = datetime(2026, 12, 22, 21, 15, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2026, 12, 22, 20, 40, tzinfo=timezone.utc)
NO_ENTRY_AFTER = datetime(2026, 12, 22, 19, 30, tzinfo=timezone.utc)
QUOTA_FROM = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
TOTAL_CAP = 0.24          # max gross exposure as fraction of equity
TRANCHE = 0.018           # max equity fraction moved per symbol per tick
STOP_PCT = -0.025         # per-position stop vs avg cost
TRIM_PCT = 0.035          # trim half above this gain
DD_PAUSE = 0.015          # flatten + pause entries at this drawdown
DD_HALT = 0.025           # flatten + halt for the rest of the race
MIN_FILLS_TARGET = 12     # hard gate is 10; aim a little above


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(line, flush=True)
    with open(HERE / "bot.log", "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def http_json(url: str, api_key: str | None = None, payload: dict | None = None,
              method: str | None = None) -> dict | list:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": "northstar-momentum/1.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("CREDENTIALS_FILE", "").strip()
    if path and Path(path).exists():
        return str(json.loads(Path(path).read_text()).get("api_key", ""))
    return ""


def candles(symbol: str, granularity: int = 900) -> list[float]:
    """Coinbase 15m closes, oldest first."""
    url = f"https://api.exchange.coinbase.com/products/{symbol}/candles?granularity={granularity}"
    rows = http_json(url)
    rows = sorted(rows, key=lambda r: r[0])          # [time, low, high, open, close, vol]
    return [float(r[4]) for r in rows]


def ema(values: list[float], span: int) -> float:
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def signal(closes: list[float]) -> dict:
    """Trend/momentum/vol snapshot and the target weight it implies."""
    price = closes[-1]
    fast, slow = ema(closes[-60:], 8), ema(closes[-60:], 21)
    trend = fast / slow - 1.0
    mom_4h = price / closes[-17] - 1.0 if len(closes) > 17 else 0.0
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 32, len(closes))]
    vol_15m = statistics.pstdev(rets) if len(rets) > 2 else 0.005
    daily_vol = vol_15m * math.sqrt(96)
    # Volatility targeting: quieter tape -> a bit more size, capped hard.
    weight = 0.085 * min(1.15, max(0.45, 0.022 / max(daily_vol, 1e-6)))
    # Entry bar is deliberately higher than the exit bar (see hold band in
    # tick): backtesting on the prior 3 days of 15m candles showed the
    # looser bar churned tranches in chop and bled spread.
    long_ok = trend > 0.0015 and mom_4h > -0.002
    strong = trend > 0.0035 and mom_4h > 0.004
    if not long_ok:
        weight = 0.0
    elif not strong:
        weight *= 0.55
    return {"price": price, "trend": trend, "mom_4h": mom_4h,
            "daily_vol": daily_vol, "target_weight": round(weight, 4)}


class Bot:
    def __init__(self) -> None:
        self.api_key = load_api_key()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        self.dry = os.environ.get("DRY_RUN", "") == "1"
        self.state_path = HERE / "bot_state.json"
        self.state = {"seq": 0, "peak_equity": 0.0, "halt_until": 0.0, "halted": False}
        if self.state_path.exists():
            self.state.update(json.loads(self.state_path.read_text()))

    def save_state(self) -> None:
        self.state_path.write_text(json.dumps(self.state, indent=2))

    def account(self) -> dict:
        if not self.api_key:
            return {"equity": "100000", "cash": "100000"}
        return http_json(f"{API}/v1/account", self.api_key)  # type: ignore[return-value]

    def positions(self) -> dict[str, dict]:
        if not self.api_key:
            return {}
        doc = http_json(f"{API}/v1/positions", self.api_key)
        items = doc.get("items", []) if isinstance(doc, dict) else []
        return {p["symbol"]: p for p in items if float(p.get("qty", 0)) != 0}

    def filled_count(self) -> int:
        if not self.api_key:
            return 0
        doc = http_json(f"{API}/v1/orders?limit=500", self.api_key)
        items = doc.get("items", []) if isinstance(doc, dict) else []
        return sum(1 for o in items
                   if o.get("status") in ("filled", "partially_filled")
                   and float(o.get("filled_qty", 0)) > 0)

    def place(self, symbol: str, side: str, qty: float, why: str) -> None:
        self.state["seq"] += 1
        cid = f"mf1.{self.commit8}.{self.state['seq']}"
        payload = {"client_order_id": cid, "symbol": symbol, "asset_class": "crypto",
                   "side": side, "type": "market", "qty": f"{qty:.6f}",
                   "time_in_force": "gtc"}
        if self.dry or not self.api_key:
            log(f"DRY {side} {symbol} qty={qty:.6f} cid={cid} ({why})")
            self.save_state()
            return
        try:
            doc = http_json(f"{API}/v1/orders", self.api_key, payload)
            order = doc.get("order", {}) if isinstance(doc, dict) else {}
            log(f"ORDER {side} {symbol} qty={qty:.6f} cid={cid} status={order.get('status')} "
                f"filled={order.get('filled_qty')} avg={order.get('avg_fill_price')} ({why})")
        except urllib.error.HTTPError as exc:
            log(f"ORDER-ERROR {side} {symbol} cid={cid}: HTTP {exc.code} "
                f"{exc.read().decode(errors='replace')[:300]}")
        self.save_state()

    def tick(self) -> None:
        now = datetime.now(timezone.utc)
        acct = self.account()
        equity = float(acct.get("equity", 0)) or 100000.0
        pos = self.positions()
        self.state["peak_equity"] = max(self.state["peak_equity"], equity)
        peak = self.state["peak_equity"] or equity
        drawdown = 1.0 - equity / peak
        log(f"tick equity={equity:.2f} peak={peak:.2f} dd={drawdown:.4f} "
            f"positions={ {s: p['qty'] for s, p in pos.items()} }")

        flatten = now >= FLATTEN_AT or drawdown >= DD_PAUSE or self.state["halted"]
        if drawdown >= DD_HALT:
            self.state["halted"] = True
        elif drawdown >= DD_PAUSE and now < FLATTEN_AT:
            self.state["halt_until"] = time.time() + 2 * 3600
        entries_blocked = (flatten or now >= NO_ENTRY_AFTER
                           or time.time() < self.state["halt_until"])

        sigs = {}
        for sym in SYMBOLS:
            try:
                sigs[sym] = signal(candles(sym))
            except Exception as exc:  # feed hiccup: skip symbol this tick
                log(f"feed error {sym}: {exc}")
        for sym, s in sigs.items():
            log(f"signal {sym} px={s['price']:.2f} trend={s['trend']:+.4f} "
                f"mom4h={s['mom_4h']:+.4f} dvol={s['daily_vol']:.4f} target={s['target_weight']:.3f}")

        # Scale targets to the gross cap.
        total_target = sum(s["target_weight"] for s in sigs.values())
        scale = min(1.0, TOTAL_CAP / total_target) if total_target > 0 else 1.0

        for sym in SYMBOLS:
            if sym not in sigs:
                continue
            price = sigs[sym]["price"]
            held_qty = float(pos[sym]["qty"]) if sym in pos else 0.0
            held_value = held_qty * price
            target_value = 0.0 if flatten else sigs[sym]["target_weight"] * scale * equity

            # Per-position stop / trim overrides the target.
            if held_qty > 0 and pos[sym].get("avg_cost"):
                pnl_pct = price / float(pos[sym]["avg_cost"]) - 1.0
                if pnl_pct <= STOP_PCT:
                    target_value = 0.0
                    log(f"stop {sym} pnl={pnl_pct:+.4f}")
                elif pnl_pct >= TRIM_PCT:
                    target_value = min(target_value, held_value * 0.5)
                    log(f"trim {sym} pnl={pnl_pct:+.4f}")

            # Hold band: if we already hold and the trend has only cooled
            # (not reversed), keep the position instead of round-tripping.
            if (held_qty > 0 and target_value == 0 and not flatten
                    and sigs[sym]["trend"] > -0.0012 and sigs[sym]["mom_4h"] > -0.01):
                target_value = held_value

            delta = target_value - held_value
            step_cap = TRANCHE * equity
            if flatten and held_qty > 0:
                step_cap = held_value  # exits at flatten are not tranche-capped
            move = max(-step_cap, min(step_cap, delta))
            if abs(move) < 0.004 * equity:
                continue
            if move > 0 and entries_blocked:
                continue
            qty = abs(move) / price
            if move < 0:
                qty = min(qty, held_qty)
            if qty * price < 50:  # ignore dust
                continue
            self.place(sym, "buy" if move > 0 else "sell", qty,
                       f"target={target_value:.0f} held={held_value:.0f}")

        # Fill-quota fallback: the race gate needs >=10 fills. If tranche
        # flow has not produced enough by mid-afternoon UTC, add small
        # alternating BTC tranches (kept tiny to bound spread cost).
        if QUOTA_FROM <= now < NO_ENTRY_AFTER and not self.state["halted"]:
            fills = self.filled_count()
            log(f"fills so far={fills} target={MIN_FILLS_TARGET}")
            if fills < MIN_FILLS_TARGET:
                price = sigs.get("BTC-USD", {}).get("price")
                held = float(pos["BTC-USD"]["qty"]) if "BTC-USD" in pos else 0.0
                if price:
                    small = 0.008 * equity / price
                    if held * price < 0.01 * equity:
                        self.place("BTC-USD", "buy", small, "fill-quota tranche")
                    else:
                        self.place("BTC-USD", "sell", min(small, held), "fill-quota tranche")
        self.save_state()


def main() -> int:
    bot = Bot()
    if not bot.dry and (len(bot.commit8) != 8 or not bot.api_key):
        print("RACE_COMMIT8 (8 hex) and CT_API_KEY/CREDENTIALS_FILE are required "
              "for live mode; use DRY_RUN=1 to test without orders.", file=sys.stderr)
        return 2
    poll = int(os.environ.get("POLL_SEC", "240"))
    while True:
        try:
            bot.tick()
        except Exception as exc:
            log(f"tick error: {exc!r}")
        if os.environ.get("ONCE") == "1" or datetime.now(timezone.utc) >= RACE_END:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())

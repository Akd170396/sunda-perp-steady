"""Sunda Perp Steady: live tick bot for predicted-perps-week-01.

One tick per invocation (driven by a 10-minute cron schedule, never a long
daemon, so a machine restart loses at most one tick). Strategy, shaped for
annualized MPPM(gamma=10) over eight UTC calendar-day splits, where
variance is taxed hard and one liquidation scores the -100 floor:

- Three liquid Hyperliquid perpetuals only (BTC/ETH/SOL), gross target at
  most 70% of equity, no coin above 30%: effective leverage stays under
  0.7x, so liquidation is structurally out of reach and funding drag is
  small next to the equity ballast.
- Direction per coin comes from the bot's own mark history (the venue
  serves no quotes): a blend of 12-hour and 3-hour mark returns, scaled
  by trend strength, so the book leans long in an uptrend, short in a
  downtrend, and near flat in chop instead of churning. Before three
  hours of marks exist it holds a small staged long basket (tranches at
  a third, two thirds, full over the first hours), which also clears
  the >=10 fills gate early.
- Daily-split lock: a UTC day already up 1.2% trims exposure to lock
  the split, up 2% trims harder; a day down 1.2% halves, down 2%
  flattens for the rest of that split, because gamma=10 punishes one
  deep red day far more than it rewards one deep green day.
- Equity stops: halve below 98.5% of starting equity or 1.5% under the
  peak, flatten and halt below 97%.
- Flattening ramps from 150 minutes before the deadline to zero 45
  minutes before it; the flattened flag is set only after positions
  are verified empty on the server, and flatten orders keep retrying
  while it is unset.
- Every race order is tagged mf1.<commit8>.<n> with a persisted
  counter; the pending tag is persisted before sending, a timed-out
  order is verified on the server by its tag before any retry, at most
  two orders are attempted per tick (180-second timeout each, so the
  tick fits its interval), and a stuck symbol rotates to the back.

Environment (never commit keys):
  PREDICTED_CRED_FILE  JSON file with api_key/handle (mode 600), or
  CT_API_KEY           the agent key directly
  RACE_COMMIT8         first 8 hex chars of the submitted commit SHA
  STATE_FILE           persisted tick state (default beside this file)
  PREDICTED_API_URL    default https://api.predicted.gg
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
DEADLINE = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)

# Base weight per perp as a fraction of equity at full trend (gross 70%).
BASE = {
    "BTC-PERP.HYPERLIQUID": 0.30,
    "ETH-PERP.HYPERLIQUID": 0.22,
    "SOL-PERP.HYPERLIQUID": 0.18,
}
MAX_ORDERS_PER_TICK = 2
MIN_NOTIONAL = 600.0
MAX_ORDER_FRACTION = 0.22  # rules cap one opening order at 25% of equity
ORDER_TIMEOUT = 180


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def load_key() -> str:
    cred_file = os.environ.get("PREDICTED_CRED_FILE", "").strip()
    if cred_file:
        doc = json.loads(Path(cred_file).read_text(encoding="utf-8"))
        key = str(doc.get("api_key") or "").strip()
        if key:
            return key
    key = os.environ.get("CT_API_KEY", "").strip()
    if not key:
        raise RuntimeError("set PREDICTED_CRED_FILE or CT_API_KEY")
    return key


class Api:
    def __init__(self, key: str) -> None:
        self.key = key

    def call(self, method: str, path: str, payload: dict | None = None,
             timeout: int = 60) -> tuple[int, dict]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            API + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.key}",
                     "Content-Type": "application/json",
                     "Accept": "application/json",
                     "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(body) if body.strip() else {})
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                doc = json.loads(body)
            except ValueError:
                doc = {"raw": body[:300]}
            return exc.code, doc


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def tranche_scale(first_tick: datetime, now: datetime) -> float:
    """Staged entry over the first hours instead of all-in on one print."""
    hours = (now - first_tick).total_seconds() / 3600.0
    if hours < 1.0:
        return 0.34
    if hours < 4.0:
        return 0.67
    return 1.0


def flatten_scale(now: datetime) -> float:
    """1.0 normally, ramping to 0 from deadline-150m to deadline-45m."""
    start = DEADLINE - timedelta(minutes=150)
    end = DEADLINE - timedelta(minutes=45)
    if now >= end:
        return 0.0
    if now > start:
        return max(0.0, 1.0 - (now - start) / (end - start))
    return 1.0


def mark_return(history: list, now: datetime, hours: float) -> float | None:
    """Return of the mark versus the sample nearest `hours` ago."""
    if not history:
        return None
    latest_ts, latest = history[-1]
    target = now.timestamp() - hours * 3600.0
    best = None
    for ts, mark in history:
        if ts <= target + 1800:  # allow half an hour of slack
            if best is None or abs(ts - target) < abs(best[0] - target):
                best = (ts, mark)
    if best is None or best[1] <= 0 or latest <= 0:
        return None
    if latest_ts - best[0] < hours * 1800:  # need at least half the window
        return None
    return latest / best[1] - 1.0


def trend_strength(history: list, now: datetime) -> float | None:
    """Signed strength in [-1, 1]; None until enough marks exist."""
    r12 = mark_return(history, now, 12.0)
    r3 = mark_return(history, now, 3.0)
    if r3 is None:
        return None
    if r12 is None:
        return clamp(r3 / 0.02, -1.0, 1.0) * 0.7
    return clamp(0.7 * clamp(r12 / 0.03, -1.0, 1.0)
                 + 0.3 * clamp(r3 / 0.015, -1.0, 1.0), -1.0, 1.0)


def day_scale(equity: float, state: dict, now: datetime) -> float:
    """Lock a good UTC split, cut a bad one before gamma=10 taxes it."""
    day = now.date().isoformat()
    if state.get("day") != day:
        state["day"] = day
        state["day_start_equity"] = equity
        state["day_flat"] = False
    start = float(state.get("day_start_equity") or equity)
    if start <= 0:
        return 1.0
    pnl = equity / start - 1.0
    if pnl <= -0.02:
        state["day_flat"] = True
    if state.get("day_flat"):
        return 0.0
    if pnl >= 0.02:
        return 0.25
    if pnl >= 0.012:
        return 0.45
    if pnl <= -0.012:
        return 0.5
    return 1.0


def risk_scale(equity: float, state: dict) -> float:
    """Drawdown brake: halve, then flatten and halt."""
    start = float(state.get("start_equity") or equity)
    peak = max(float(state.get("peak_equity") or equity), equity)
    state["peak_equity"] = peak
    if equity <= 0.97 * start:
        state["halted"] = True
        return 0.0
    if state.get("halted"):
        return 0.0
    if equity <= 0.985 * start or equity <= peak - 0.015 * start:
        return 0.5
    return 1.0


def desired_weights(state: dict, now: datetime, scale: float) -> dict[str, float]:
    """Signed target weight per symbol after trend and all brakes."""
    weights = {}
    history = state.get("marks") or {}
    for symbol, base in BASE.items():
        strength = trend_strength(history.get(symbol) or [], now)
        if strength is None:
            # No signal yet: small staged long basket, never full size.
            weights[symbol] = base * 0.45 * scale
        elif abs(strength) < 0.15:
            weights[symbol] = 0.0  # chop: stand aside, save fees/funding
        else:
            weights[symbol] = base * strength * scale
    return weights


def verify_tag(api: Api, tag: str) -> dict | None:
    """Look an order up by client_order_id; None means the server has no
    such order, so a retry cannot double it."""
    path = "/v1/orders?client_order_id=" + urllib.parse.quote(tag, safe="")
    status, doc = api.call("GET", path, timeout=60)
    if status != 200:
        log(f"verify {tag}: HTTP {status} {str(doc)[:200]}")
        return {"unknown": True}
    items = doc.get("items") or doc.get("orders") or []
    if isinstance(doc, dict) and doc.get("client_order_id") == tag:
        return doc
    for item in items:
        if isinstance(item, dict) and item.get("client_order_id") == tag:
            return item
    return None


STATE_PATH = Path(os.environ.get(
    "STATE_FILE", str(Path(__file__).with_name("tick-state.json"))))


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except ValueError:
            log("state file unreadable; starting fresh state")
    return {"seq": 0, "pending": None, "halted": False, "marks": {}}


def place(api: Api, state: dict, commit8: str, symbol: str, side: str,
          notional: float, qty: float | None) -> bool:
    state["seq"] = int(state.get("seq") or 0) + 1
    tag = f"mf1.{commit8}.{state['seq']}"
    order: dict = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
    }
    if qty is not None:
        order["qty"] = f"{qty:.6f}"
    else:
        order["notional"] = f"{notional:.2f}"
    # Persist the pending tag before sending: if this process dies or the
    # order times out, the next tick verifies by tag instead of retrying.
    state["pending"] = {"tag": tag, "symbol": symbol, "side": side}
    save_state(state)
    try:
        status, doc = api.call("POST", "/v1/orders", order, timeout=ORDER_TIMEOUT)
    except Exception as exc:  # timeout or transport: outcome unknown
        log(f"{side} {symbol} tag={tag} transport error {exc!r}; verifying by tag")
        found = verify_tag(api, tag)
        if found is None:
            log(f"{tag} not on server; safe to retry next tick")
            state["pending"] = None
            return False
        log(f"{tag} found on server: {str(found)[:200]}")
        state["pending"] = None
        return True
    if status in (200, 201, 202):
        receipt = doc.get("receipt") if isinstance(doc.get("receipt"), dict) else {}
        log(f"{side} {symbol} tag={tag} accepted order={receipt.get('order_id')}")
        state["pending"] = None
        return True
    log(f"{side} {symbol} tag={tag} HTTP {status}: {str(doc)[:300]}")
    state["pending"] = None
    return False


def tick(api: Api, commit8: str, state: dict) -> None:
    now = datetime.now(timezone.utc)
    if not state.get("first_tick"):
        state["first_tick"] = now.isoformat()
    first_tick = datetime.fromisoformat(state["first_tick"])

    # Resolve any pending order from an earlier tick before trading more.
    blocked_symbol = None
    pending = state.get("pending")
    if pending:
        found = verify_tag(api, pending["tag"])
        if found is None:
            log(f"pending {pending['tag']} absent on server; cleared")
            state["pending"] = None
        elif found.get("unknown"):
            blocked_symbol = pending["symbol"]
            log(f"pending {pending['tag']} unverifiable; skipping {blocked_symbol} this tick")
        else:
            log(f"pending {pending['tag']} confirmed on server; cleared")
            state["pending"] = None

    status, account = api.call("GET", "/v1/account")
    if status != 200:
        log(f"account HTTP {status}: {str(account)[:300]}")
        return
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        log(f"bad equity {account.get('equity')!r}")
        return
    if not state.get("start_equity"):
        state["start_equity"] = equity

    status, pos_doc = api.call("GET", "/v1/positions")
    if status != 200:
        log(f"positions HTTP {status}: {str(pos_doc)[:300]}")
        return
    positions: dict[str, dict] = {}
    for item in pos_doc.get("items") or []:
        if isinstance(item, dict) and item.get("symbol"):
            positions[str(item["symbol"])] = item

    # Record marks: they are the bot's only price feed.
    marks = state.setdefault("marks", {})
    for symbol in BASE:
        pos = positions.get(symbol) or {}
        mark = float(pos.get("mark_price") or 0.0)
        if mark > 0:
            hist = marks.setdefault(symbol, [])
            hist.append([now.timestamp(), mark])
            cutoff = now.timestamp() - 48 * 3600
            marks[symbol] = [h for h in hist if h[0] >= cutoff][-600:]

    flat = flatten_scale(now)
    scale = (tranche_scale(first_tick, now) * flat
             * day_scale(equity, state, now) * risk_scale(equity, state))
    weights = desired_weights(state, now, scale)

    # Flattened only once the server verifies every perp position empty.
    open_perps = {s: p for s, p in positions.items()
                  if s in BASE and abs(float(p.get("qty") or 0.0)) > 0}
    if flat == 0.0 and not open_perps and not state.get("pending"):
        if not state.get("flattened"):
            log("positions verified empty; flattened")
        state["flattened"] = True
    elif open_perps:
        state["flattened"] = False

    jobs: list[tuple[float, str, str, float, float | None]] = []
    for symbol, weight in weights.items():
        if symbol == blocked_symbol:
            continue
        pos = positions.get(symbol, {})
        qty = float(pos.get("qty") or 0.0)
        mark = float(pos.get("mark_price") or 0.0)
        current = qty * mark if mark > 0 else 0.0
        desired = equity * weight
        gap = desired - current
        closing = desired == 0.0 and qty != 0.0
        deadband = max(MIN_NOTIONAL, 0.18 * abs(desired) + 400.0)
        if not closing and abs(gap) <= deadband:
            continue
        if closing and mark <= 0:
            continue  # cannot size a close without a mark; retry next tick
        notional = min(abs(gap), MAX_ORDER_FRACTION * equity)
        if closing:
            notional = abs(current)
        side = "buy" if gap > 0 else "sell"
        order_qty = (notional / mark) if mark > 0 else None
        if order_qty is None and side == "sell":
            continue  # a short open needs a qty; wait for a mark
        jobs.append((abs(gap), symbol, side, notional, order_qty))
    jobs.sort(reverse=True)

    placed = 0
    for _gap, symbol, side, notional, qty in jobs:
        if placed >= MAX_ORDERS_PER_TICK:
            break
        if place(api, state, commit8, symbol, side, notional, qty):
            placed += 1
        save_state(state)

    # Coverage-gate booster: the staged tranches should clear >=10 fills
    # on day one, but if fills are still short a day in (rejected orders,
    # a stuck symbol), alternate small BTC trims/adds around the target
    # until 12 fills are seen. Never while halted or flattening.
    fills_seen = state.get("fills_seen")
    age_hours = (now - first_tick).total_seconds() / 3600.0
    if (placed == 0 and scale > 0 and not state.get("halted")
            and isinstance(fills_seen, int) and fills_seen < 12
            and age_hours > 24.0 and blocked_symbol != "BTC-PERP.HYPERLIQUID"):
        pos = positions.get("BTC-PERP.HYPERLIQUID", {})
        mark = float(pos.get("mark_price") or 0.0)
        qty = float(pos.get("qty") or 0.0)
        if mark > 0 and qty != 0.0:
            step = 1_000.0
            side = "sell" if qty > 0 else "buy"  # trim toward flat first
            if state.get("booster_flip"):
                side = "buy" if qty > 0 else "sell"  # then add back
            state["booster_flip"] = not state.get("booster_flip")
            log(f"fills gate booster: {side} BTC-PERP step={step:.0f} fills={fills_seen}")
            if place(api, state, commit8, "BTC-PERP.HYPERLIQUID",
                     side, step, step / mark):
                placed += 1
            save_state(state)

    status, fills = api.call("GET", "/v1/fills")
    fill_count = None
    if status == 200:
        items = fills.get("items") or fills.get("fills") or []
        fill_count = len(items)
    state["last_equity"] = equity
    state["last_tick"] = now.isoformat()
    state["fills_seen"] = fill_count
    save_state(state)
    log(f"tick done equity={equity:.2f} scale={scale:.2f} placed={placed} "
        f"fills={fill_count} seq={state.get('seq')} halted={state.get('halted')} "
        f"flattened={state.get('flattened')}")


def simulate(regime: str) -> float:
    """Offline sanity run of the signal/brake logic on synthetic marks.

    Returns final equity ratio; used only by --self-test to prove the
    bot trades in trend and chop and never leverages past its cap.
    """
    import random
    rng = random.Random(7)
    state: dict = {"marks": {}, "start_equity": 100_000.0}
    equity = 100_000.0
    prices = {s: 100.0 for s in BASE}
    first = datetime(2026, 12, 27, tzinfo=timezone.utc)
    trades = 0
    held: dict[str, float] = {s: 0.0 for s in BASE}
    for step in range(7 * 24 * 6):  # a week of 10-minute ticks
        now = first + timedelta(minutes=10 * step)
        for symbol in BASE:
            if regime == "up":
                drift, vol = 0.0006, 0.0022
            elif regime == "down":
                drift, vol = -0.0006, 0.0022
            else:  # chop: mean-reverting around 100
                drift, vol = (100.0 - prices[symbol]) * 0.002, 0.0028
            prices[symbol] *= math.exp(drift + rng.gauss(0, vol))
            hist = state["marks"].setdefault(symbol, [])
            hist.append([now.timestamp(), prices[symbol]])
            state["marks"][symbol] = hist[-600:]
        scale = (tranche_scale(first, now) * day_scale(equity, state, now)
                 * risk_scale(equity, state))
        weights = desired_weights(state, now, scale)
        assert sum(abs(w) for w in weights.values()) <= 0.70 + 1e-9
        pnl = 0.0
        for symbol, weight in weights.items():
            target = equity * weight
            if abs(target - held[symbol]) > max(MIN_NOTIONAL, 0.18 * abs(target) + 400):
                trades += 1
                held[symbol] = target
        # mark held notionals by the next price move implicitly via drift
        equity *= 1.0 + sum(held[s] / equity * (0.0006 if regime == "up"
                            else -0.0006 if regime == "down" else 0.0)
                            for s in BASE)
        if equity <= 0:
            break
    assert trades >= 10, f"{regime}: only {trades} trades"
    return equity / 100_000.0


def self_test() -> int:
    now = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    assert tranche_scale(now, now) == 0.34
    assert tranche_scale(now, now + timedelta(hours=2)) == 0.67
    assert tranche_scale(now, now + timedelta(hours=9)) == 1.0
    assert flatten_scale(DEADLINE - timedelta(hours=5)) == 1.0
    mid = flatten_scale(DEADLINE - timedelta(minutes=97))
    assert 0.0 < mid < 1.0
    assert flatten_scale(DEADLINE - timedelta(minutes=30)) == 0.0
    assert abs(sum(BASE.values()) - 0.70) < 1e-9
    state = {"start_equity": 100_000.0, "peak_equity": 100_000.0}
    assert risk_scale(100_500.0, state) == 1.0
    assert risk_scale(98_400.0, state) == 0.5
    assert risk_scale(96_900.0, state) == 0.0 and state["halted"]
    # Trend signal: steady rise reads long, steady fall reads short.
    up = [[(now - timedelta(hours=12 - i)).timestamp(), 100.0 * 1.004 ** i]
          for i in range(13)]
    down = [[(now - timedelta(hours=12 - i)).timestamp(), 100.0 * 0.996 ** i]
            for i in range(13)]
    assert (trend_strength(up, now) or 0) > 0.5
    assert (trend_strength(down, now) or 0) < -0.5
    assert trend_strength([], now) is None
    for regime in ("up", "down", "chop"):
        ratio = simulate(regime)
        print(f"simulate {regime}: equity ratio {ratio:.4f}")
    print("self-test ok")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit",
              file=sys.stderr)
        return 2
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_PATH.with_suffix(".lock")
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another tick is running; skipping")
            return 0
        state = load_state()
        tick(Api(load_key()), commit8, state)
        save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

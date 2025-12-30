#!/usr/bin/env python3
"""Trading Log Performance Analyzer.

Key semantics (matches reference parser):

1) Event ordering is deterministic: sort by (ts asc, input line order asc).
2) Trade matching: single open trade per (symbol, side); ignore ENTRY while open.
3) Floating point stability for partial close:
   - remaining_qty is updated as round(remaining_qty - exit_qty, 8)
   - trade is considered CLOSED when remaining_qty <= 1e-9 (then set to 0)
4) trade_id sequence semantics:
   - 1-indexed
   - assigned in order of trade ENTRY after sorting
5) ROE is null when margin <= 0.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

INPUT_LOG = "/app/trading.log"
OUTPUT_JSON = "/app/summary.json"
INITIAL_CAPITAL = 10_000.0


def parse_iso(ts: str) -> datetime:
    """Parse ISO timestamp, handling Z suffix."""
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class Event:
    """Parsed event from trading log."""
    ts: datetime
    event: str
    symbol: str
    side: str
    price: float
    qty: float
    fee: float
    leverage: float
    line_num: int


@dataclass
class Exit:
    """Exit record for a trade."""
    time: datetime
    price: float
    qty: float
    fee: float
    pnl: float


@dataclass
class Trade:
    """Trade record with entries and exits."""
    symbol: str
    side: str
    entry_time: datetime
    entry_price: float
    qty: float
    entry_fee: float
    leverage: float
    remaining_qty: float
    exits: List[Exit] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "CLOSED" if self.remaining_qty <= 1e-9 else "OPEN"

    @property
    def margin(self) -> float:
        return (self.entry_price * self.qty) / self.leverage if self.leverage > 0 else 0

    @property
    def total_fees(self) -> float:
        exit_fees = sum(e.fee for e in self.exits)
        return self.entry_fee + exit_fees

    @property
    def total_pnl(self) -> Optional[float]:
        if self.status == "OPEN":
            return None
        return sum(e.pnl for e in self.exits)

    @property
    def roe(self) -> Optional[float]:
        pnl = self.total_pnl
        if pnl is None:
            return None
        if self.margin <= 0:
            return None
        return pnl / self.margin


def read_events(path: str) -> List[Event]:
    """Read and parse events from trading log file."""
    events: List[Event] = []
    with open(path, "r", encoding="utf-8") as f:
        for line_num, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue

            try:
                ts = parse_iso(str(obj["ts"]))
                ev = str(obj["event"]).upper()
                symbol = str(obj["symbol"])
                side = str(obj["side"]).upper()
                price = float(obj["price"])
                qty = float(obj["qty"])
                fee = float(obj.get("fee", 0) or 0)
                leverage = float(obj.get("leverage", 1) or 1)
            except Exception:
                continue

            if ev not in ("ENTRY", "EXIT"):
                continue
            if side not in ("LONG", "SHORT"):
                continue

            events.append(Event(
                ts=ts, event=ev, symbol=symbol, side=side,
                price=price, qty=qty, fee=fee, leverage=leverage,
                line_num=line_num
            ))
    return events


def build_trades(events: List[Event]) -> List[Trade]:
    """Build trades from events, matching entries with exits."""
    # Sort by timestamp, then by line number for deterministic ordering
    events_sorted = sorted(events, key=lambda e: (e.ts, e.line_num))
    open_by_key: Dict[Tuple[str, str], Trade] = {}
    trades: List[Trade] = []

    for e in events_sorted:
        key = (e.symbol, e.side)

        if e.event == "ENTRY":
            # Only create new trade if no open trade exists for this key
            if key in open_by_key:
                continue
            t = Trade(
                symbol=e.symbol,
                side=e.side,
                entry_time=e.ts,
                entry_price=e.price,
                qty=e.qty,
                entry_fee=e.fee,
                leverage=e.leverage,
                remaining_qty=e.qty,
            )
            open_by_key[key] = t
            trades.append(t)

        else:  # EXIT
            t = open_by_key.get(key)
            if t is None:
                continue

            exit_qty = min(e.qty, t.remaining_qty)
            if exit_qty <= 0:
                continue

            # Allocate entry fee proportionally to this exit
            allocated_entry_fee = t.entry_fee * (exit_qty / t.qty)

            # Calculate PnL based on side
            if t.side == "LONG":
                exit_pnl = (e.price - t.entry_price) * exit_qty - e.fee - allocated_entry_fee
            else:
                exit_pnl = (t.entry_price - e.price) * exit_qty - e.fee - allocated_entry_fee

            t.exits.append(Exit(
                time=e.ts,
                price=e.price,
                qty=exit_qty,
                fee=e.fee,
                pnl=exit_pnl,
            ))

            # Update remaining quantity with rounding for float stability
            t.remaining_qty = round(t.remaining_qty - exit_qty, 8)

            # Close trade if remaining is effectively zero
            if t.remaining_qty <= 1e-9:
                t.remaining_qty = 0
                del open_by_key[key]

    return trades


def compute_metrics(trades: List[Trade]) -> dict:
    """Compute summary metrics from trades."""
    closed = [t for t in trades if t.status == "CLOSED"]
    open_ = [t for t in trades if t.status == "OPEN"]

    wins = losses = 0
    total_pnl = 0.0
    total_fees = 0.0
    total_leverage = 0.0
    roe_sum = 0.0
    roe_count = 0

    # Sort by entry_time for equity curve calculation
    closed_sorted = sorted(closed, key=lambda t: t.entry_time)

    equity = INITIAL_CAPITAL
    peak = equity
    mdd = 0.0

    for t in closed_sorted:
        p = t.total_pnl
        assert p is not None

        if p > 1e-9:
            wins += 1
        elif p < -1e-9:
            losses += 1

        total_pnl += float(p)
        total_fees += float(t.total_fees)
        total_leverage += t.leverage

        if t.roe is not None:
            roe_sum += float(t.roe)
            roe_count += 1

        equity += float(p)
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = (peak - equity) / peak
            if dd > mdd:
                mdd = dd

    closed_trades = len(closed)
    win_rate = (wins / closed_trades) if closed_trades > 0 else 0.0
    avg_leverage = (total_leverage / closed_trades) if closed_trades > 0 else 0.0
    avg_roe = (roe_sum / roe_count) if roe_count > 0 else 0.0

    return {
        "counts": {
            "total_trades": len(trades),
            "closed_trades": closed_trades,
            "open_trades": len(open_),
            "wins": wins,
            "losses": losses,
        },
        "metrics": {
            "total_pnl": float(total_pnl),
            "total_fees": float(total_fees),
            "win_rate": float(win_rate),
            "avg_leverage": float(avg_leverage),
            "avg_roe": float(avg_roe),
            "mdd": float(mdd),
        },
    }


def format_trade(t: Trade, trade_id: int) -> dict:
    """Format trade for JSON output."""
    return {
        "trade_id": f"{trade_id:06d}-{t.symbol}-{t.side}",
        "symbol": t.symbol,
        "side": t.side,
        "entry_time": t.entry_time.isoformat(),
        "entry_price": float(t.entry_price),
        "qty": float(t.qty),
        "leverage": float(t.leverage),
        "exits": [
            {
                "time": e.time.isoformat(),
                "price": float(e.price),
                "qty": float(e.qty),
                "fee": float(e.fee),
                "pnl": float(e.pnl),
            }
            for e in t.exits
        ],
        "remaining_qty": float(t.remaining_qty),
        "total_fees": float(t.total_fees),
        "total_pnl": float(t.total_pnl) if t.total_pnl is not None else None,
        "roe": float(t.roe) if t.roe is not None else None,
        "status": t.status,
    }


def main():
    """Main entry point."""
    # Read and parse events
    events = read_events(INPUT_LOG)

    # Build trades from events
    trades = build_trades(events)

    # Compute metrics
    result = compute_metrics(trades)

    # Format trades for output (trade_id is 1-indexed, assigned in entry order)
    result["trades"] = [format_trade(t, i) for i, t in enumerate(trades, start=1)]

    # Write output
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)


if __name__ == "__main__":
    main()

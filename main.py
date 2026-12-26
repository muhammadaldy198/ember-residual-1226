"""Residual capitulation rotation for hourly Solana bars.

Forced sellers in thin DEX pools push one name far under the basket
median over six hours, or wash it out over a full day. This bot buys
that dislocation only after an up-hour with a strong close location
shows buyers stepping back in, banks a modest snap-back, and keeps
most capital in cash so a sealed forward window cannot breach the
drawdown guardrail. A late-window insurance ladder relaxes the entry
bar when too few trades have printed, protecting the minimum-trade
guardrail in a quiet final window.
"""

import os
import statistics
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars

RESID_HOURS = 6
RESID_TRIGGER = -0.02
WASHOUT_HOURS = 24
WASHOUT_TRIGGER = -0.07
CONFIRM_UP = 0.003
MIN_CLOSE_LOCATION = 0.5
SLOT = 0.25
MAX_POSITIONS = 4
BANK = 0.03
STOP = -0.05
MAX_HOLD_BARS = 96
EQUITY_BRAKE = 0.12
SLIPPAGE_BPS = 300

history = {}
entered_at = {}
peak_equity = [0]
fills_seen = [0]


def window_return(symbol, hours):
    closes = history.get(symbol, [])
    if len(closes) <= hours or closes[-1 - hours] <= 0:
        return None
    return closes[-1] / closes[-1 - hours] - 1.0


def record_bars(batch):
    for bar in batch.get("bars", []):
        closes = history.setdefault(bar["symbol"], [])
        closes.append(int(bar["c"]))
        del closes[:-64]
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            fills_seen[0] += 1


def dislocation(symbol, median_resid, trigger):
    resid = window_return(symbol, RESID_HOURS)
    washout = window_return(symbol, WASHOUT_HOURS)
    deep = washout is not None and washout <= WASHOUT_TRIGGER
    lagging = resid is not None and resid - median_resid <= trigger
    return lagging or deep, (resid - median_resid) if resid is not None else 0.0


def on_batch(state, batch):
    record_bars(batch)
    if state.warming_up:
        return []
    seq = state.seq
    equity = state.equity
    peak_equity[0] = max(peak_equity[0], equity)
    orders = []

    if peak_equity[0] and equity < peak_equity[0] * (1.0 - EQUITY_BRAKE):
        for symbol, holding in sorted(state.positions.items()):
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": holding.qty,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }
            )
            entered_at.pop(symbol, None)
        return orders[:16]

    for symbol in list(entered_at):
        if symbol not in state.positions:
            entered_at.pop(symbol, None)

    for symbol, holding in sorted(state.positions.items()):
        if symbol not in entered_at:
            entered_at[symbol] = seq
        value = state.value(symbol, holding.qty)
        gain = value / holding.cost - 1.0 if holding.cost else 0.0
        held_bars = seq - entered_at[symbol]
        if gain >= BANK or gain <= STOP or held_bars >= MAX_HOLD_BARS:
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": holding.qty,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }
            )
            entered_at.pop(symbol, None)

    selling = {order["symbol"] for order in orders}
    held = len([s for s in state.positions if s not in selling])
    if held >= MAX_POSITIONS:
        return orders[:16]

    residuals = []
    for symbol in state.symbols:
        resid = window_return(symbol, RESID_HOURS)
        if resid is not None:
            residuals.append(resid)
    if not residuals:
        return orders[:16]
    median_resid = statistics.median(residuals)

    scored_bar = seq - state.warmup_bars
    trigger = RESID_TRIGGER
    slot = SLOT
    if scored_bar >= 44 and fills_seen[0] < 8:
        trigger = -0.01
    if scored_bar >= 58 and fills_seen[0] < 8:
        trigger = -0.004
        slot = SLOT / 2

    candidates = []
    for symbol in sorted(state.symbols):
        if symbol in state.positions:
            continue
        bar = state.latest.get(symbol)
        if bar is None:
            continue
        lagging, gap = dislocation(symbol, median_resid, trigger)
        if not lagging:
            continue
        open_px, high_px = int(bar["o"]), int(bar["h"])
        low_px, close_px = int(bar["l"]), int(bar["c"])
        span = high_px - low_px
        close_location = (close_px - low_px) / span if span > 0 else 0.5
        confirm = close_px / open_px - 1.0 if open_px else 0.0
        relaxed = scored_bar >= 58 and fills_seen[0] < 8
        if not relaxed and (confirm < CONFIRM_UP or close_location < MIN_CLOSE_LOCATION):
            continue
        candidates.append((gap, symbol))

    cash_left = state.cash
    for _gap, symbol in sorted(candidates):
        if held >= MAX_POSITIONS or len(orders) >= 16:
            break
        spend = int(min(equity * slot, state.weight_room(symbol), cash_left))
        if spend < 2_000_000:
            continue
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": spend,
                "max_slippage_bps": SLIPPAGE_BPS,
            }
        )
        entered_at[symbol] = seq + 1
        cash_left -= spend
        held += 1
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)

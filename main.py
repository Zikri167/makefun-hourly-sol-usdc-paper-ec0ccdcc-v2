"""Hourly SOL/USDC paper-trading bot: guarded dip buys plus a small momentum probe.

The strategy watches hourly closes for every symbol in the universe.  Its main
engine is a mean-reversion dip entry: a symbol that has fallen at least 3% over
the last ten bars, but has stopped falling hard on the most recent bar, is
bought at up to a quarter of equity.  Dip positions are harvested at +4%,
cut at -5%, trailed once they have run far enough, and never held longer
than a day of hourly bars.  Alongside that, a much smaller probe position
(4% of equity) is occasionally opened in whichever symbol has the strongest
twelve-bar momentum, purely to keep some exposure working while no dip is
on offer; probes are short-lived and tightly capped.

Everything here is deterministic: no clock, no network, no randomness, and
all tie-breaking is alphabetical so two runs over the same bars agree byte
for byte.  Standard library only; the vendored makefun_bars shim owns the
wire protocol.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

# --- Account / order constraints -------------------------------------------------
MAX_WEIGHT_FRACTION = 0.25          # per-symbol cap, as a share of equity
MAX_OPEN_POSITIONS = 10
MIN_NOTIONAL = 1_000_000            # quote units
MAX_SLIPPAGE_BPS = 150

# --- Dip entries and exits --------------------------------------------------------
DIP_LOOKBACK = 10                   # bars over which the drop is measured
DIP_MIN_HISTORY = DIP_LOOKBACK + 1  # closes needed for a 10-bar return
DIP_DROP = -0.030                   # 10-bar return must be at most -3.0%
DIP_LAST_BAR_FLOOR = -0.006         # last 1-bar return must be at least -0.6%
DIP_COOLDOWN_BARS = 4               # bars between dip buys of the same symbol
MAX_DIP_POSITIONS = 5
DIP_TAKE_PROFIT = 0.04
DIP_STOP = -0.05
DIP_MAX_AGE = 24                    # hourly bars
DIP_TRAIL_ARM = 1.045               # peak must reach entry * this to arm trailing
DIP_TRAIL_GIVEBACK = 0.014          # exit once price falls this far below the peak

# --- Momentum probe -----------------------------------------------------------------
PROBE_FIRST_SCORED_BAR = 26
PROBE_EVERY_BARS = 5
PROBE_ORDER_BUDGET = 10             # probe only while fewer orders than this sent
PROBE_LOOKBACK = 12
PROBE_MIN_MOMENTUM = -0.02
PROBE_FRACTION = 0.04               # of equity
PROBE_MAX_AGE = 6
PROBE_STOP = -0.04
PROBE_TAKE_PROFIT = 0.07


class _Book:
    """Mutable strategy state carried from batch to batch."""

    def __init__(self):
        self.last_seq = None        # seq of the last batch actually processed
        self.history = {}           # symbol -> list of closes, oldest first
        self.tracked = {}           # symbol -> dict(kind, entry_seq, entry_price, peak)
        self.pending = {}           # symbol -> dict(kind, entry_seq, entry_price) for buys sent
        self.last_dip_buy = {}      # symbol -> seq of the last dip buy order
        self.scored_bars = 0        # non-warmup batches seen, counting from 1
        self.orders_sent = 0        # every order returned so far


_book = _Book()


def reset_state():
    """Forget everything (handy for local tests; unused by the harness)."""
    global _book
    _book = _Book()


def _symbols(state, batch):
    known = getattr(state, "symbols", None)
    if known:
        return sorted(known)
    return sorted({bar["symbol"] for bar in batch.get("bars", [])})


def _record_closes(state, batch):
    """Append this batch's close for each symbol that printed a bar."""
    printed = {}
    for bar in batch.get("bars", []):
        printed[bar["symbol"]] = int(bar["c"])
    for symbol in _symbols(state, batch):
        price = printed.get(symbol)
        if price is None:
            price = state.close(symbol)
        if price is not None:
            closes = _book.history.setdefault(symbol, [])
            closes.append(int(price))
            # The longest lookback needs 13 closes; keep a comfortable
            # margin and drop the rest so a long replay stays bounded.
            if len(closes) > 64:
                del closes[:-64]


def _reconcile_positions(state):
    """Sync tracked positions with what the account actually holds."""
    held = state.positions or {}

    # Anything we tracked but no longer hold is finished business.
    for symbol in list(_book.tracked):
        if symbol not in held:
            del _book.tracked[symbol]

    # A buy sent on an earlier bar that never turned into a position was
    # refused by the market; stop expecting it.
    for symbol in list(_book.pending):
        if symbol not in held and _book.pending[symbol]["entry_seq"] < state.seq:
            del _book.pending[symbol]

    for symbol in sorted(held):
        price = state.close(symbol)
        if symbol in _book.tracked:
            info = _book.tracked[symbol]
            if info["entry_price"] is None and price is not None:
                info["entry_price"] = price
                info["peak"] = price
            elif price is not None and (info["peak"] is None or price > info["peak"]):
                info["peak"] = price
        elif symbol in _book.pending:
            info = _book.pending.pop(symbol)
            peak = info["entry_price"]
            if price is not None and (peak is None or price > peak):
                peak = price
            _book.tracked[symbol] = {
                "kind": info["kind"],
                "entry_seq": info["entry_seq"],
                "entry_price": info["entry_price"],
                "peak": peak,
            }
        else:
            # A position we did not open: adopt it as a dip anchored here.
            _book.tracked[symbol] = {
                "kind": "dip",
                "entry_seq": state.seq,
                "entry_price": price,
                "peak": price,
            }


def _exit_triggered(info, price, seq):
    """True when a held position has hit one of its exit rules."""
    entry = info["entry_price"]
    if entry is None or price is None or entry <= 0:
        return False
    gain = price / entry - 1.0
    age = seq - info["entry_seq"]
    if info["kind"] == "probe":
        return age >= PROBE_MAX_AGE or gain <= PROBE_STOP or gain >= PROBE_TAKE_PROFIT
    if gain >= DIP_TAKE_PROFIT or gain <= DIP_STOP or age >= DIP_MAX_AGE:
        return True
    peak = info["peak"]
    if peak is not None and peak >= entry * DIP_TRAIL_ARM:
        if price <= peak * (1.0 - DIP_TRAIL_GIVEBACK):
            return True
    return False


def _weight_room(state, symbol, queued_buys):
    """Quote units still buyable in symbol under the 25%-of-equity cap."""
    cap = int(state.equity) // 4
    held = (state.positions or {}).get(symbol)
    held_value = state.value(symbol, held.qty) if held is not None else 0
    return cap - held_value - queued_buys.get(symbol, 0)


def _buy_order(symbol, notional):
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": int(notional),
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def _sell_order(symbol, qty):
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": int(qty),
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def on_batch(state, batch):
    """Decide this bar's orders: exits first, then dip entries, then a probe."""
    if _book.last_seq is not None and state.seq == _book.last_seq:
        return []  # duplicate delivery of the same batch; do not double-count
    _book.last_seq = state.seq

    _record_closes(state, batch)
    _reconcile_positions(state)

    if state.warming_up:
        return []
    _book.scored_bars += 1

    orders = []
    queued_buys = {}                # symbol -> notional queued in this reply
    cash_left = int(state.cash)
    equity = int(state.equity)
    held = state.positions or {}

    # --- Exits, alphabetical, whole position -------------------------------------
    sold = set()
    for symbol in sorted(held):
        info = _book.tracked.get(symbol)
        if info is None:
            continue
        if _exit_triggered(info, state.close(symbol), state.seq):
            orders.append(_sell_order(symbol, held[symbol].qty))
            sold.add(symbol)

    def open_after_reply():
        return len(held) - len(sold) + len(queued_buys)

    # --- Dip entries: deepest qualifying drop first --------------------------------
    dip_open = sum(
        1 for symbol, info in _book.tracked.items()
        if info["kind"] == "dip" and symbol in held and symbol not in sold
    )
    candidates = []
    for symbol in _symbols(state, batch):
        if symbol in held or symbol in sold or symbol in _book.pending:
            continue
        now = state.close(symbol)
        if now is None or now <= 0:
            continue  # no usable price to anchor the entry to
        closes = _book.history.get(symbol, [])
        if len(closes) < DIP_MIN_HISTORY or closes[-1] <= 0:
            continue
        last_buy = _book.last_dip_buy.get(symbol)
        if last_buy is not None and state.seq - last_buy < DIP_COOLDOWN_BARS:
            continue
        if closes[-DIP_MIN_HISTORY] <= 0 or closes[-2] <= 0:
            continue
        drop = closes[-1] / closes[-DIP_MIN_HISTORY] - 1.0
        last_bar = closes[-1] / closes[-2] - 1.0
        if drop <= DIP_DROP and last_bar >= DIP_LAST_BAR_FLOOR:
            candidates.append((drop, symbol))

    for _drop, symbol in sorted(candidates):
        if dip_open >= MAX_DIP_POSITIONS or open_after_reply() >= MAX_OPEN_POSITIONS:
            break
        notional = min(equity // 4, cash_left, _weight_room(state, symbol, queued_buys))
        if notional < MIN_NOTIONAL:
            continue
        orders.append(_buy_order(symbol, notional))
        queued_buys[symbol] = queued_buys.get(symbol, 0) + notional
        cash_left -= notional
        dip_open += 1
        _book.last_dip_buy[symbol] = state.seq
        _book.pending[symbol] = {
            "kind": "dip",
            "entry_seq": state.seq,
            "entry_price": state.close(symbol),
        }

    # --- Momentum probe on its fixed schedule ---------------------------------------
    probe_active = any(
        info["kind"] == "probe" and symbol in held and symbol not in sold
        for symbol, info in _book.tracked.items()
    ) or any(info["kind"] == "probe" for info in _book.pending.values())
    probe_due = (
        _book.scored_bars >= PROBE_FIRST_SCORED_BAR
        and (_book.scored_bars - PROBE_FIRST_SCORED_BAR) % PROBE_EVERY_BARS == 0
    )
    if (
        probe_due
        and _book.orders_sent + len(orders) < PROBE_ORDER_BUDGET
        and not probe_active
        and open_after_reply() < MAX_OPEN_POSITIONS
    ):
        ranked = []
        for symbol in _symbols(state, batch):
            if symbol in held or symbol in sold or symbol in _book.pending:
                continue
            now = state.close(symbol)
            if now is None or now <= 0:
                continue
            closes = _book.history.get(symbol, [])
            if len(closes) < PROBE_LOOKBACK + 1 or closes[-PROBE_LOOKBACK - 1] <= 0:
                continue
            momentum = closes[-1] / closes[-PROBE_LOOKBACK - 1] - 1.0
            ranked.append((-momentum, symbol, momentum))
        if ranked:
            ranked.sort()
            _neg, symbol, momentum = ranked[0]
            if momentum >= PROBE_MIN_MOMENTUM:
                notional = min(
                    equity * 4 // 100,
                    cash_left,
                    _weight_room(state, symbol, queued_buys),
                )
                if notional >= MIN_NOTIONAL:
                    orders.append(_buy_order(symbol, notional))
                    queued_buys[symbol] = queued_buys.get(symbol, 0) + notional
                    cash_left -= notional
                    _book.pending[symbol] = {
                        "kind": "probe",
                        "entry_seq": state.seq,
                        "entry_price": state.close(symbol),
                    }

    _book.orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)

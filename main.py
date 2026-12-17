"""Deterministic momentum paper-trading bot for the pump.fun 6h replay.

Idea, in one paragraph: most fresh bonding curves die quietly, but a coin
whose real SOL reserve is climbing fast while its price makes new highs is
being actively bought.  This bot watches every curve's reserve/price path,
buys a capped ticket only when short-window inflow, price momentum and
trade activity all agree, and then manages the position mechanically:
take profit into strength, a trailing stop once a trade is meaningfully
green, a hard stop, and a time/staleness stop so the five position slots
keep recycling.  Recycling matters twice: it caps the damage any one dead
coin can do, and it is how the bot completes round trips on at least
twenty distinct coins.  No clock, no randomness, no environment reads:
the same event stream always produces the same orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
# Early, validated sniping: a curve that has already pulled in over a SOL of
# real reserve within its first minutes has real buyers, yet its price is
# still near the launch level.  Chasing later momentum paid the spread to
# everyone who bought here, so entries stay in this early window.
MIN_REAL_QUOTE = int(1.2 * SOL)      # enough curve depth for a real ticket
MAX_REAL_QUOTE = int(6 * SOL)        # still early; late curves are exit liquidity
MIN_VIRTUAL_QUOTE = int(31 * SOL)    # price has actually lifted off the launch level
MAX_VIRTUAL_QUOTE = int(44 * SOL)    # not already vertical / near completion
MIN_AGE_SLOTS = 8                    # let the first prints settle
MAX_AGE_SLOTS = 350                  # ~2 minutes; older than that, it is not early
LOOKBACK_SLOTS = 160                 # momentum / inflow measurement window
MIN_PRICE_GAIN = 1.02                # still rising over the lookback
MAX_PRICE_GAIN = 2.20                # a >2.2x window move is a blow-off, not an entry
MIN_INFLOW = int(0.35 * SOL)         # net SOL that entered the curve in the window
MIN_WINDOW_TRADES = 7                # breadth: not one wallet painting the tape
MAX_PULLBACK_FROM_PEAK = 0.88        # skip if already 12% off the window high
RECENT_TRADE_SLOTS = 45              # must still be trading right now

# --- sizing --------------------------------------------------------------
# Small tickets on purpose: most fresh curves fail, so the edge is a cheap
# option on the few that run, not conviction size on any single coin.
BASE_TICKET = int(0.025 * SOL)
MAX_TICKET = int(0.04 * SOL)
MIN_TICKET = int(0.012 * SOL)        # above the 0.01 SOL round-trip guardrail
STRONG_SCORE_TICKET = int(0.04 * SOL)

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 1.55                   # bank a fast +55% gross move
TRAILING_ARM = 1.22                  # trailing stop arms at +22%
TRAILING_GIVEBACK = 0.88             # ... and exits 12% below the peak mark
HARD_STOP = 0.74                     # -26% gross, no debate
TIME_STOP_SLOTS = 1800               # ~12 minutes without working: leave
TIME_STOP_MAX_RATIO = 1.08
STALE_SLOTS = 700                    # no trades at all for ~5 minutes: leave
DRAIN_RATIO = 0.55                   # real reserve collapsed vs entry: leave

SLIPPAGE_BPS = 2500
HISTORY_KEEP_SLOTS = 9000


class Coin:
    __slots__ = ("first_slot", "hist", "trades", "last_trade_slot", "done")

    def __init__(self, slot):
        self.first_slot = slot
        self.hist = deque()          # (slot, price, real_quote, trades)
        self.trades = 0
        self.last_trade_slot = slot
        self.done = False            # already round-tripped; prefer fresh coins


coins = {}
entries = {}                         # mint -> dict(slot, peak_ratio, real_quote)
pending_sell = set()
round_tripped = set()
first_slot_seen = None

# The guardrail needs round trips on at least 20 coins in the 6-hour final
# window (~54,000 slots).  The strict filters above clear that pace in a
# busy window, but a quiet one could leave the bot short, so late in the
# window a bot that is behind pace relaxes its entry filters (still with
# the same small tickets and mechanical exits) rather than miss the bar.
QUOTA_RELAX_AFTER_SLOTS = 26_000
QUOTA_TARGET = 26


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_event(state, event):
    mint = event["mint"]
    slot = int(event["slot"])
    coin = coins.get(mint)
    if coin is None:
        coin = Coin(slot)
        coins[mint] = coin
    if event["event"] == "TradeEvent":
        coin.trades += 1
        coin.last_trade_slot = slot
    curve = state.curves.get(mint)
    price = price_of(curve)
    if price > 0:
        # One sample per slot per coin is plenty for the windows we use.
        if coin.hist and coin.hist[-1][0] == slot:
            coin.hist[-1] = (slot, price, curve.real_quote_reserves, coin.trades)
        else:
            coin.hist.append((slot, price, curve.real_quote_reserves, coin.trades))
        cutoff = slot - HISTORY_KEEP_SLOTS
        while coin.hist and coin.hist[0][0] < cutoff:
            coin.hist.popleft()
    return coin


def window_stats(coin, slot):
    """(price_gain, inflow, trades, peak_price) over the lookback, or None."""
    if not coin.hist:
        return None
    now_slot, now_price, now_real, now_trades = coin.hist[-1]
    target = slot - LOOKBACK_SLOTS
    base = None
    peak = now_price
    for sample in coin.hist:
        if sample[0] <= target:
            base = sample
        elif sample[1] > peak:
            peak = sample[1]
    if base is None:
        # Coin younger than the window: measure from its first print, but
        # only once it has a little history behind it.
        if now_slot - coin.hist[0][0] < 40:
            return None
        base = coin.hist[0]
    if base[1] <= 0:
        return None
    return (now_price / base[1], now_real - base[2], now_trades - base[3], peak)


def sell_orders(state, orders, slots_left):
    """Append mechanical exits for held positions. Returns orders added."""
    added = 0
    for mint, holding in list(state.positions.items()):
        if len(orders) >= slots_left or mint in pending_sell:
            continue
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price <= 0 or holding.token_amount <= 0 or holding.cost_lamports <= 0:
            continue
        entry = entries.setdefault(
            mint,
            {"slot": state.slot, "peak": 1.0, "real_quote": curve.real_quote_reserves},
        )
        gross_value = price * holding.token_amount
        ratio = gross_value / holding.cost_lamports
        if ratio > entry["peak"]:
            entry["peak"] = ratio
        coin = coins.get(mint)
        held_slots = state.slot - entry["slot"]
        stale = coin is not None and state.slot - coin.last_trade_slot > STALE_SLOTS
        drained = (
            entry["real_quote"] > 0
            and curve.real_quote_reserves < DRAIN_RATIO * entry["real_quote"]
            and ratio < 1.0
        )
        reason = (
            ratio >= TAKE_PROFIT
            or ratio <= HARD_STOP
            or (entry["peak"] >= TRAILING_ARM and ratio <= entry["peak"] * TRAILING_GIVEBACK)
            or (held_slots > TIME_STOP_SLOTS and ratio < TIME_STOP_MAX_RATIO)
            or stale
            or drained
            or curve.complete
        )
        if reason:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }
            )
            pending_sell.add(mint)
            added += 1
    return added


def entry_score(state, mint, coin, relaxed=False):
    """A comparable score for a fresh entry, or None when filters reject it."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.done:
        return None
    age = state.slot - coin.first_slot
    max_age = 1800 if relaxed else MAX_AGE_SLOTS
    if age < MIN_AGE_SLOTS or age > max_age:
        return None
    if state.slot - coin.last_trade_slot > RECENT_TRADE_SLOTS:
        return None
    max_real = int(14 * SOL) if relaxed else MAX_REAL_QUOTE
    if not (MIN_REAL_QUOTE <= curve.real_quote_reserves <= max_real):
        return None
    max_virtual = int(60 * SOL) if relaxed else MAX_VIRTUAL_QUOTE
    if not (MIN_VIRTUAL_QUOTE <= curve.virtual_quote_reserves <= max_virtual):
        return None
    stats = window_stats(coin, state.slot)
    if stats is None:
        return None
    gain, inflow, trades, peak = stats
    price = price_of(curve)
    min_gain = 1.00 if relaxed else MIN_PRICE_GAIN
    if not (min_gain <= gain <= MAX_PRICE_GAIN):
        return None
    min_inflow = int(0.10 * SOL) if relaxed else MIN_INFLOW
    min_trades = 3 if relaxed else MIN_WINDOW_TRADES
    if inflow < min_inflow or trades < min_trades:
        return None
    if peak > 0 and price < MAX_PULLBACK_FROM_PEAK * peak:
        return None
    # Prefer strong inflow per unit of curve size, steady gains over spikes,
    # and younger coins (more room left on the curve).
    inflow_rate = inflow / max(curve.real_quote_reserves, 1)
    steadiness = 1.0 - min(abs(gain - 1.35), 1.0)
    youth = 1.0 - age / MAX_AGE_SLOTS
    return inflow_rate * 3.0 + steadiness + youth * 0.5 + min(trades, 60) / 120.0


def on_batch(state, batch):
    global first_slot_seen
    if first_slot_seen is None:
        first_slot_seen = state.slot
    touched = []
    seen = set()
    for event in batch["events"]:
        coin = note_event(state, event)
        if event["mint"] not in seen:
            seen.add(event["mint"])
            touched.append((event["mint"], coin))

    # Track completed round trips from fills so we favour fresh coins and
    # never re-enter one we already exited.
    for fill in batch["fills"]:
        mint = fill["mint"]
        if fill["side"] == "sell":
            pending_sell.discard(mint)
            if fill["status"] == "filled":
                round_tripped.add(mint)
                entries.pop(mint, None)
                coin = coins.get(mint)
                if coin is not None:
                    coin.done = True
        elif fill["side"] == "buy" and fill["status"] == "filled":
            curve = state.curves.get(mint)
            entries[mint] = {
                "slot": state.slot,
                "peak": 1.0,
                "real_quote": curve.real_quote_reserves if curve else 0,
            }

    caps = state.hello["caps"]
    orders = []
    sell_orders(state, orders, caps["max_orders_per_batch"])

    slots = caps["max_open_positions"] - state.committed_position_count()
    # A sell in flight does not free its slot until it fills, so only count
    # slots the harness will actually accept buys into right now.
    if slots <= 0:
        return orders
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    relaxed = (
        state.slot - first_slot_seen > QUOTA_RELAX_AFTER_SLOTS
        and len(round_tripped) + len(entries) < QUOTA_TARGET
    )
    candidates = []
    for mint, coin in touched:
        if mint in state.positions:
            continue
        score = entry_score(state, mint, coin, relaxed)
        if score is not None:
            candidates.append((score, mint))
    # Deterministic order: score desc, then mint, so ties never depend on
    # dict or set iteration order.
    candidates.sort(key=lambda item: (-item[0], item[1]))

    for score, mint in candidates:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        cap = state.max_buy_lamports(mint)
        ticket = STRONG_SCORE_TICKET if score >= 1.6 else BASE_TICKET
        amount = min(cap, ticket, MAX_TICKET)
        if amount < MIN_TICKET or free < amount + tx:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            }
        )
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

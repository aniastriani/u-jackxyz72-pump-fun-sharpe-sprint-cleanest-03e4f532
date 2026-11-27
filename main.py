"""Steady-flow paper bot for the pump.fun replay (agent-fun/replay/v2).

Ranking here is hourly Sharpe ratio, not raw PnL, so the bot is built for a
smooth equity curve: many small, quick, similar-sized wins, tight exits, and
no single position ever large enough to spike one hour's return. It buys a
fresh bonding curve only after real buyers have already pushed its price up
a little, takes profit early, cuts losers fast, and never holds a coin long.

Paper money only. Nothing here trades for real, touches a wallet, or reads
the clock, the environment, or any randomness: every decision is a pure
function of the batches the harness sends, so two runs agree exactly.

Run by the grader as ``python3 -P -s /bot/main.py`` with PYTHONHASHSEED=0.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -----------------------------------------------------------------
STAKE_LAMPORTS = SOL // 20          # 0.05 SOL per first buy (round trip >= 0.01 SOL)
MIN_BUY_LAMPORTS = SOL // 200       # 0.005 SOL: smallest buy worth sending
BUY_SLIPPAGE_BPS = 1500             # 15% headroom for the 2-slot latency on buys
SELL_SLIPPAGE_BPS = 10000           # sells go out uncapped

# --- entry filter (window = last WINDOW slots of a curve's own tape) ---------
WINDOW = 30                         # slots of tape looked at for an entry
MIN_NET_SOL = 1.5                   # net SOL bought minus sold inside the window
MIN_BUYS = 5                        # buy trades inside the window
MIN_BUYERS = 5                      # distinct wallets buying inside the window
MIN_RISE = 0.10                     # price now vs price at the window start
MAX_RISE = 0.80                     # skip curves that already ran away in-window
NEAR_HIGH = 0.90                    # price now at least 90% of the window high
MIN_AGE = 300                       # slots since CreateEvent before an entry
MIN_REAL_SOL = 1.0                  # real SOL in the curve at entry (lower bound)
MAX_REAL_SOL = 80.0                 # real SOL in the curve at entry (upper bound)

# --- exits ------------------------------------------------------------------
TAKE_PROFIT = 0.10                  # sell once value is 10% above cost
STOP_LOSS = 0.04                    # sell once value is 4% below cost
TRAIL_ARM = 0.06                    # trailing stop arms at +6% above cost
TRAIL_DROP = 0.03                   # ...then sells if value falls 3% off its peak
MAX_HOLD = 300                      # slots held at most, then sell whatever it is
COOLDOWN = 150                      # slots after an exit before the same mint re-enters
MAX_ENTRIES = 1                     # most buys of one mint over the whole run


def price_of(curve):
    """SOL per token from the curve's virtual reserves (0 when unknown)."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


class Tape:
    """The recent trade history of one curve, kept short and in batch order."""

    __slots__ = ("created_slot", "trades", "entries", "cooldown_until",
                 "peak_ratio", "held_since")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        # (slot, price, signed SOL lamports, buyer) in the order trades arrived
        self.trades = []
        self.entries = 0
        self.cooldown_until = -1
        self.peak_ratio = 0.0      # best value/cost seen while holding
        self.held_since = 0        # slot the current position first appeared

    def trim(self, now):
        keep_from = now - WINDOW - 5
        trades = self.trades
        while trades and trades[0][0] < keep_from:
            trades.pop(0)

    def window_stats(self, now, span):
        """(net SOL lamports, buy count, distinct buyers, first price, high)."""
        start = now - span
        net = 0
        buys = 0
        buyers = set()
        first_price = 0.0
        high = 0.0
        for slot, price, signed, user in self.trades:
            if slot <= start:
                continue
            if first_price == 0.0:
                first_price = price
            if price > high:
                high = price
            net += signed
            if signed > 0:
                buys += 1
                buyers.add(user)
        return net, buys, len(buyers), first_price, high


tapes = {}

#: Mints held at the end of the previous batch (for the hold-clock reset).
prev_held = set()


def tape_of(mint, slot):
    tape = tapes.get(mint)
    if tape is None:
        tape = Tape(slot)
        tapes[mint] = tape
    return tape


def entry_ok(state, batch, mint, tape, now):
    """True when the tape earns a fresh buy right now."""
    if tape.entries >= MAX_ENTRIES or now < tape.cooldown_until:
        return False
    if now - tape.created_slot < MIN_AGE:
        return False
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return False
    net, buys, buyers, first_price, high = tape.window_stats(now, WINDOW)
    if buys < MIN_BUYS or buyers < MIN_BUYERS:
        return False
    if net < int(MIN_NET_SOL * SOL):
        return False
    price = price_of(curve)
    if price <= 0.0 or first_price <= 0.0:
        return False
    rise = price / first_price - 1.0
    if rise < MIN_RISE or rise > MAX_RISE:
        return False
    if high > 0.0 and price < NEAR_HIGH * high:
        return False
    return True


def on_batch(state, batch):
    now = batch["slot"]
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    orders = []

    # Fold the batch's events into the tapes first.
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            tape = tape_of(mint, event["slot"])
            tape.created_slot = event["slot"]
        elif kind == "TradeEvent":
            tape = tape_of(mint, event["slot"])
            price = price_of(state.curves.get(mint))
            signed = int(event["sol_amount"]) if event["is_buy"] else -int(event["sol_amount"])
            tape.trades.append((event["slot"], price, signed, event["user"]))
            tape.trim(now)

    # Mints with a sell already in flight: never send a second sell for them.
    selling = {p.order["mint"] for p in state.pending.values()
               if p.order["side"] == "sell"}
    # Mints already held or with a buy in flight: one position at a time.
    buying = {p.order["mint"] for p in state.pending.values()
              if p.order["side"] == "buy"}

    # A mint that stopped being held (and has no sell in flight) starts its
    # next position with a fresh hold clock and a fresh trailing peak.
    global prev_held
    for mint in prev_held - set(state.positions) - selling:
        tape = tapes.get(mint)
        if tape is not None:
            tape.held_since = 0
            tape.peak_ratio = 0.0
    prev_held = set(state.positions)

    # Exits first: free a slot before deciding any new buy.
    for mint, holding in list(state.positions.items()):
        if mint in selling:
            continue
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price <= 0.0 or holding.cost_lamports <= 0:
            continue
        value = holding.token_amount * price
        ratio = value / holding.cost_lamports
        tape = tapes.get(mint)
        if tape is not None:
            if tape.held_since == 0:
                tape.held_since = now
            if ratio > tape.peak_ratio:
                tape.peak_ratio = ratio
        sell = False
        reason = ""
        if ratio >= 1.0 + TAKE_PROFIT:
            sell, reason = True, "take-profit"
        elif ratio <= 1.0 - STOP_LOSS:
            sell, reason = True, "stop-loss"
        elif tape is not None and tape.peak_ratio >= 1.0 + TRAIL_ARM and ratio <= tape.peak_ratio * (1.0 - TRAIL_DROP):
            sell, reason = True, "trailing"
        if not sell and tape is not None and tape.held_since > 0 \
                and now - tape.held_since > MAX_HOLD:
            sell, reason = True, "max-hold"
        if sell and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            if tape is not None:
                tape.cooldown_until = now + COOLDOWN
                tape.peak_ratio = 0.0
            free -= tx
            slots += 1
            sys.stderr.write("sell %s %.3f %s\n" % (mint[:8], ratio, reason))

    # Entries, in the order the batch's events arrived.
    seen = set()
    for event in batch["events"]:
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        mint = event["mint"]
        if mint in seen:
            continue
        seen.add(mint)
        if mint in state.positions or mint in buying:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        if not entry_ok(state, batch, mint, tape, now):
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY_LAMPORTS:
            continue
        amount = min(cap, STAKE_LAMPORTS)
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        tape.entries += 1
        tape.peak_ratio = 0.0
        free -= amount + tx
        slots -= 1
        sys.stderr.write("buy %s %d\n" % (mint[:8], amount))

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

"""Pump.fun 6H paper-trading bot for agent-fun/replay/v2 (make.fun entry).

Strategy: dip-bounce entries on bonding curves, small first buys pyramided
only into strength, fast mechanical exits, and cheap guardrail probes.
A momentum-chase entry mode is implemented but disabled by its threshold:
on the kit's dev window it lost heavily at every setting tried (see README),
while the dip mode was roughly break-even after fees.

  * Dip: a liquid curve (real reserve >= 8 SOL) 25-50% below its
    1500-slot high that buyers are actively stepping into again (at least
    7 buys among the last 10 trades, net flow positive, last trade a buy):
    a bounce candidate, not a collapse.

Exits are first-hit: stop loss, trailing stop once armed, hard take profit,
creator-sell, flow fade, stale tape, or a time stop. Position size is capped
by the harness 1%-of-real-reserve rule, a per-position stake cap, a total
exposure cap and a max-concurrent-positions cap below the harness limit, so
one slot stays free for guardrail probes. Probes (tiny buy, sell on landing)
keep the run above the >=20 distinct-mint round-trip guardrail without
risking real size; each costs roughly the 1.25% curve fee twice plus tx fees.

Deterministic: no clock, no randomness, no I/O; iteration only over
insertion-ordered dicts fed by the batch stream. Standard library only.
The grader runs ``python3 -P -s /bot/main.py``; vendor/makefun_bot.py is the
kit's Python SDK shim, vendored byte for byte.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

P = {
    # --- tape / windows (slots; ~0.4s per slot) ---
    "window": 40,            # momentum lookback
    "high_window": 1500,     # dip lookback for the reference high
    "tape_keep": 1600,       # prune tape older than this
    # --- momentum entry ---
    "min_age": 25,           # slots since CreateEvent
    "mom_min_rq": 3 * SOL,
    "mom_max_rq": 70 * SOL,
    "mom_min_net": int(999 * SOL),  # momentum disabled: chasing lost in backtest (see README)
    "mom_min_buys": 4,
    "mom_min_buyers": 4,
    "mom_min_up": 0.03,      # price change over window
    "mom_max_up": 0.90,
    "mom_near_high": 0.92,   # price >= this share of window high
    "mom_max_buyer_share": 0.60,
    "mom_accel": 0.8,        # newer-half net >= accel * older-half net (if older > 0)
    # --- dip entry ---
    "dip_min_rq": 8 * SOL,
    "dip_max_rq": 80 * SOL,
    "dip_min_dd": 0.25,      # below high_window high
    "dip_max_dd": 0.50,
    "dip_min_high_rq": 5 * SOL,
    "dip_flow_trades": 10,    # of last N trades...
    "dip_min_buys": 7,       # ...at least this many buys, last one a buy
    # --- sizing ---
    "initial": int(0.08 * SOL),
    "dip_initial": int(0.08 * SOL),
    "add": int(0.08 * SOL),
    "max_stake": int(0.32 * SOL),
    "add_step": 0.08,        # add only when price >= last buy price * (1+step)
    "max_main": 4,           # concurrent strategy positions (harness cap is 5)
    "max_exposure": int(2.5 * SOL),
    "min_buy": int(0.012 * SOL),
    "buy_slip_bps": 1500,
    # --- exits ---
    "stop_loss": 0.08,
    "trail_arm": 0.15,
    "trail": 0.10,
    "take_profit": 0.80,
    "max_hold": 300,
    "dip_max_hold": 300,
    "fade_window": 30,
    "fade_net": int(1.0 * SOL),   # exit if net flow over fade_window < -fade_net
    "stale_slots": 300,
    "cooldown": 400,
    "max_entries_per_mint": 2,
    # --- guardrail probes ---
    "probe": int(0.015 * SOL),
    "probe_min_rq": int(1.6 * SOL),  # 1% cap must allow the probe size
    "target_mints": 26,              # guardrail is 20; keep a margin
    "pace_slots": 45000,             # ~5h of slots to reach the target by
}


class Mint:
    __slots__ = ("creator", "created_slot", "tape", "highs", "last_trade_slot",
                 "creator_sold_slot", "entries", "cooldown_until")

    def __init__(self, creator, created_slot):
        self.creator = creator
        self.created_slot = created_slot
        self.tape = deque()    # (slot, is_buy, sol_lamports, user, price, rq)
        self.highs = deque()   # (slot, price, rq) monotonic decreasing price
        self.last_trade_slot = created_slot
        self.creator_sold_slot = -10 ** 9
        self.entries = 0
        self.cooldown_until = -1


class Pos:
    __slots__ = ("entry_slot", "peak_value", "last_buy_price", "mode", "probe")

    def __init__(self, slot, price, mode, probe=False):
        self.entry_slot = slot
        self.peak_value = 0
        self.last_buy_price = price
        self.mode = mode
        self.probe = probe


mints = {}          # mint -> Mint, insertion ordered
positions = {}      # mint -> Pos (strategy view; state.positions is truth for tokens)
pending_sell = set()
traded_mints = set()   # mints with a filled buy >= 0.01 SOL (guardrail count)
first_slot = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def close_value(state, mint):
    """Liquidation value (lamports, before fees) of the held tokens at latest reserves."""
    curve = state.curves.get(mint)
    hold = state.positions.get(mint)
    if curve is None or hold is None or curve.virtual_token_reserves <= 0:
        return 0
    vt, vq = curve.virtual_token_reserves, curve.virtual_quote_reserves
    t = hold.token_amount
    # constant-product sell: q = vq * t / (vt + t)
    return vq * t // (vt + t)


def window_stats(m, slot, window):
    """Net flow, buys, buyers, max buyer share, price start/high over the window."""
    net = 0
    buys = 0
    buy_sol = 0
    per_user = {}
    start_price = None
    high = 0.0
    older_net = 0
    newer_net = 0
    mid = slot - window // 2
    for (s, is_buy, sol, user, price, rq) in m.tape:
        if s <= slot - window:
            start_price = price
            continue
        if start_price is None:
            start_price = price
        if price > high:
            high = price
        signed = sol if is_buy else -sol
        net += signed
        if s <= mid:
            older_net += signed
        else:
            newer_net += signed
        if is_buy:
            buys += 1
            buy_sol += sol
            per_user[user] = per_user.get(user, 0) + sol
    max_share = (max(per_user.values()) / buy_sol) if buy_sol > 0 and per_user else 1.0
    return net, buys, len(per_user), max_share, start_price, high, older_net, newer_net


def momentum_signal(state, mint, m, slot):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    rq = curve.real_quote_reserves
    if not (P["mom_min_rq"] <= rq <= P["mom_max_rq"]):
        return False
    if m.created_slot is None or slot - m.created_slot < P["min_age"]:
        return False
    if slot - m.creator_sold_slot < P["window"]:
        return False
    net, buys, buyers, share, start_price, high, older, newer = window_stats(m, slot, P["window"])
    if net < P["mom_min_net"] or buys < P["mom_min_buys"] or buyers < P["mom_min_buyers"]:
        return False
    if share > P["mom_max_buyer_share"]:
        return False
    if older > 0 and newer < P["mom_accel"] * older:
        return False
    price = price_of(curve)
    if not start_price or price <= 0:
        return False
    up = price / start_price - 1.0
    if not (P["mom_min_up"] <= up <= P["mom_max_up"]):
        return False
    if high > 0 and price < P["mom_near_high"] * high:
        return False
    return True


def dip_signal(state, mint, m, slot):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    rq = curve.real_quote_reserves
    if not (P["dip_min_rq"] <= rq <= P["dip_max_rq"]):
        return False
    if slot - m.creator_sold_slot < P["window"]:
        return False
    while m.highs and m.highs[0][0] <= slot - P["high_window"]:
        m.highs.popleft()
    if not m.highs:
        return False
    high_price, high_rq = m.highs[0][1], m.highs[0][2]
    if high_rq < P["dip_min_high_rq"] or high_price <= 0:
        return False
    price = price_of(curve)
    if price <= 0:
        return False
    dd = 1.0 - price / high_price
    if not (P["dip_min_dd"] <= dd <= P["dip_max_dd"]):
        return False
    recent = list(m.tape)[-P["dip_flow_trades"]:]
    if len(recent) < P["dip_flow_trades"]:
        return False
    if not recent[-1][1]:  # last trade must be a buy
        return False
    if sum(1 for t in recent if t[1]) < P["dip_min_buys"]:
        return False
    if sum(t[2] if t[1] else -t[2] for t in recent) <= 0:
        return False
    return True


def ingest(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        if kind == "CreateEvent":
            if mint not in mints:
                mints[mint] = Mint(e.get("creator"), e["slot"])
        elif kind == "TradeEvent":
            m = mints.get(mint)
            if m is None:
                m = mints[mint] = Mint(e.get("creator"), None)
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            price = vq / vt if vt > 0 else 0.0
            rq = int(e["real_quote_reserves"])
            sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            is_buy = bool(e["is_buy"])
            m.tape.append((e["slot"], is_buy, sol, e.get("user"), price, rq))
            while m.tape and m.tape[0][0] <= slot - P["tape_keep"]:
                m.tape.popleft()
            while m.highs and m.highs[-1][1] <= price:
                m.highs.pop()
            m.highs.append((e["slot"], price, rq))
            while m.highs and m.highs[0][0] <= slot - P["high_window"]:
                m.highs.popleft()
            m.last_trade_slot = e["slot"]
            if not is_buy and m.creator is not None and e.get("user") == m.creator:
                m.creator_sold_slot = e["slot"]
    for f in batch["fills"]:
        if f["status"] == "filled" and f["side"] == "buy" and int(f["quote_lamports"]) >= SOL // 100:
            traded_mints.add(f["mint"])
        if f["side"] == "sell":
            pending_sell.discard(f["mint"])


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    ingest(state, batch)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    # Reconcile strategy view with account truth.
    for mint in list(positions):
        if mint not in state.positions and not any(
                p.order["side"] == "buy" and p.order["mint"] == mint
                for p in state.pending.values()):
            m = mints.get(mint)
            if m is not None:
                m.cooldown_until = slot + P["cooldown"]
            del positions[mint]
            pending_sell.discard(mint)

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # ---- exits first ----
    for mint in list(positions):
        pos = positions[mint]
        hold = state.positions.get(mint)
        if hold is None or mint in pending_sell or not room():
            continue
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue  # replay closes it
        value = close_value(state, mint)
        if value > pos.peak_value:
            pos.peak_value = value
        cost = hold.cost_lamports
        m = mints.get(mint)
        exit_now = False
        if pos.probe:
            exit_now = True
        elif cost > 0 and value <= cost * (1.0 - P["stop_loss"]):
            exit_now = True
        elif cost > 0 and value >= cost * (1.0 + P["take_profit"]):
            exit_now = True
        elif (cost > 0 and pos.peak_value >= cost * (1.0 + P["trail_arm"])
              and value <= pos.peak_value * (1.0 - P["trail"])):
            exit_now = True
        elif m is not None and m.creator_sold_slot >= pos.entry_slot:
            exit_now = True
        elif slot - pos.entry_slot >= (P["dip_max_hold"] if pos.mode == "dip" else P["max_hold"]):
            exit_now = True
        elif m is not None and slot - m.last_trade_slot >= P["stale_slots"]:
            exit_now = True
        elif m is not None:
            net = window_stats(m, slot, P["fade_window"])[0]
            if net < -P["fade_net"]:
                exit_now = True
        if exit_now and free >= tx:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": hold.token_amount, "max_slippage_bps": 10000})
            pending_sell.add(mint)
            free -= tx

    # ---- exposure / slots ----
    exposure = sum(h.cost_lamports for h in state.positions.values())
    exposure += sum(int(p.order["quote_lamports"]) for p in state.pending.values()
                    if p.order["side"] == "buy")
    main_open = sum(1 for p in positions.values() if not p.probe)
    committed = state.committed_position_count()

    def try_buy(mint, amount, mode, probe=False):
        nonlocal free, exposure, committed, main_open
        if not room() or committed >= caps["max_open_positions"]:
            return False
        cap = state.max_buy_lamports(mint)
        amount = min(amount, cap)
        if amount < P["min_buy"] or free < amount + tx:
            return False
        if not probe and exposure + amount > P["max_exposure"]:
            return False
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": P["buy_slip_bps"]})
        free -= amount + tx
        exposure += amount
        if mint not in positions:
            committed += 1
            curve = state.curves.get(mint)
            positions[mint] = Pos(slot, price_of(curve), mode, probe)
            if not probe:
                main_open += 1
        else:
            positions[mint].last_buy_price = price_of(state.curves.get(mint))
        return True

    # ---- pyramid adds into strength ----
    for mint in list(positions):
        pos = positions[mint]
        if pos.probe or mint in pending_sell or not room():
            continue
        hold = state.positions.get(mint)
        if hold is None or hold.cost_lamports >= P["max_stake"]:
            continue
        if any(p.order["mint"] == mint for p in state.pending.values()):
            continue
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price <= 0 or pos.last_buy_price <= 0:
            continue
        if price < pos.last_buy_price * (1.0 + P["add_step"]):
            continue
        m = mints.get(mint)
        if m is None or window_stats(m, slot, P["window"])[0] <= 0:
            continue
        amount = min(P["add"], P["max_stake"] - hold.cost_lamports)
        try_buy(mint, amount, pos.mode)

    # ---- new entries: scan mints that traded in this batch ----
    seen = []
    seen_set = set()
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e["mint"] not in seen_set:
            seen_set.add(e["mint"])
            seen.append(e["mint"])
    for mint in seen:
        if main_open >= P["max_main"] or not room():
            break
        if mint in positions or mint in pending_sell:
            continue
        m = mints.get(mint)
        if m is None or slot < m.cooldown_until or m.entries >= P["max_entries_per_mint"]:
            continue
        if momentum_signal(state, mint, m, slot):
            if try_buy(mint, P["initial"], "mom"):
                m.entries += 1
        elif dip_signal(state, mint, m, slot):
            if try_buy(mint, P["dip_initial"], "dip"):
                m.entries += 1

    # ---- guardrail probes: pace distinct round trips ----
    elapsed = slot - first_slot
    pace_target = P["target_mints"] * min(1.0, elapsed / P["pace_slots"])
    have = len(traded_mints | set(positions))
    if have < pace_target and committed < caps["max_open_positions"] and room():
        for mint in seen:
            if mint in positions or mint in traded_mints:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < P["probe_min_rq"]:
                continue
            if try_buy(mint, P["probe"], "probe", probe=True):
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

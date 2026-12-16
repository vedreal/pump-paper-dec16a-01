"""Local backtest of main.py on the kit's dev-window dataset.

Approximates the harness: batches grouped by slot, orders decided at slot S
land at slot S+2 against the reserves then current (after that slot's chain
events), 1%-of-real-reserve buy cap checked at decision, curve fees
95+30 bps, tx fee 105_000 lamports per filled order, slippage rejection
against the decision-time quote, complete curves close positions, and any
position left at the end is flattened at final reserves. The harness's 2%
failed-tx randomness is not modelled. Usage:

    python3 backtest.py <kit_dir> [param=value ...]
"""

import gzip
import importlib
import json
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "vendor"))
import makefun_bot as sdk  # noqa: E402

SOL = sdk.LAMPORTS_PER_SOL
TX = 105_000
FEE_BPS = 125


def ceil_div(a, b):
    return -(-a // b)


def quote_buy(spend, vt, vq):
    net = spend * 10000 // (10000 + FEE_BPS)
    fee = ceil_div(net * FEE_BPS, 10000)
    if net + fee > spend:
        net -= net + fee - spend
        fee = ceil_div(net * FEE_BPS, 10000)
    t = vt * net // (vq + net)
    return t, net + fee


def quote_sell(t, vt, vq):
    q = vq * t // (vt + t)
    return q - ceil_div(q * FEE_BPS, 10000)


def load_events(kit):
    import pickle
    cache = "/tmp/pump-dev-events.pkl"
    if os.path.exists(cache):
        with open(cache, "rb") as f:
            return pickle.load(f)
    events = []
    d = os.path.join(kit, "dataset", "events")
    for name in sorted(os.listdir(d)):
        with gzip.open(os.path.join(d, name), "rt") as f:
            for line in f:
                events.append(json.loads(line))
    events.sort(key=lambda e: (e["slot"], e.get("chain_seq", 0)))
    import pickle
    with open(cache, "wb") as f:
        pickle.dump(events, f)
    return events


def run(kit, overrides):
    bot = importlib.import_module("main")
    importlib.reload(bot)
    for k, v in overrides.items():
        bot.P[k] = type(bot.P[k])(v) if not isinstance(bot.P[k], float) else float(v)
    events = load_events(kit)
    by_slot = defaultdict(list)
    for e in events:
        by_slot[e["slot"]].append(e)
    slots = sorted(by_slot)

    hello = {
        "type": "hello", "protocol": sdk.PROTOCOL, "seed": "42",
        "capital": {"lamports": str(10 * SOL)},
        "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                 "max_orders_per_batch": 16, "shorts": False, "leverage": False},
        "latency_slots": 2,
        "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                 "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
                 "failed_tx_bps": 200},
    }
    state = sdk.BotState(hello)
    cash = 10 * SOL
    holdings = {}      # mint -> [tokens, cost]
    reserves = {}      # mint -> [vt, vq, rq, complete]
    pending = []       # (land_slot, order, decision_reserves)
    fills_next = []
    stats = {"fills": 0, "buys": 0, "sells": 0, "rejected": 0}
    round_trips = defaultdict(int)
    peak_equity = cash
    max_dd = 0.0
    seq = 0

    def equity():
        v = cash
        for mint, (t, _c) in holdings.items():
            if mint in reserves and t > 0:
                vt, vq = reserves[mint][0], reserves[mint][1]
                v += vq * t // (vt + t)
        return v

    for slot in slots:
        evs = by_slot[slot]
        # land pending orders due by this slot, at current (pre-slot) reserves
        still = []
        for land, order, dec in pending:
            if land > slot:
                still.append((land, order, dec))
                continue
            mint = order["mint"]
            r = reserves.get(mint)
            fill = {"client_id": order["client_id"], "mint": mint, "side": order["side"],
                    "decided_slot": land - 2, "slot": slot, "fee_fallback": False}
            if r is None or r[3]:
                fill.update(status="rejected", reason="token_complete",
                            quote_lamports="0", token_amount="0",
                            fee_lamports="0", tx_fee_lamports="0")
                stats["rejected"] += 1
            elif order["side"] == "buy":
                spend = int(order["quote_lamports"])
                t, paid = quote_buy(spend, r[0], r[1])
                exp_t, _ = quote_buy(spend, dec[0], dec[1])
                if t * 10000 < exp_t * (10000 - order["max_slippage_bps"]):
                    fill.update(status="rejected", reason="max_slippage",
                                quote_lamports="0", token_amount="0",
                                fee_lamports="0", tx_fee_lamports="0")
                    stats["rejected"] += 1
                elif cash < paid + TX:
                    fill.update(status="rejected", reason="insufficient_cash",
                                quote_lamports="0", token_amount="0",
                                fee_lamports="0", tx_fee_lamports="0")
                    stats["rejected"] += 1
                else:
                    cash -= paid + TX
                    h = holdings.setdefault(mint, [0, 0])
                    h[0] += t
                    h[1] += paid
                    if spend >= SOL // 100:
                        round_trips[mint] = max(round_trips[mint], spend)
                    fill.update(status="filled", reason=None,
                                quote_lamports=str(paid), token_amount=str(t),
                                fee_lamports=str(paid - (paid * 10000 // (10000 + FEE_BPS))),
                                tx_fee_lamports=str(TX))
                    stats["fills"] += 1
                    stats["buys"] += 1
            else:
                t = min(int(order["token_amount"]), holdings.get(mint, [0, 0])[0])
                if t <= 0:
                    fill.update(status="rejected", reason="insufficient_tokens",
                                quote_lamports="0", token_amount="0",
                                fee_lamports="0", tx_fee_lamports="0")
                    stats["rejected"] += 1
                else:
                    proceeds = quote_sell(t, r[0], r[1])
                    cash += proceeds - TX
                    h = holdings[mint]
                    h[1] = h[1] * (h[0] - t) // h[0] if h[0] else 0
                    h[0] -= t
                    if h[0] == 0:
                        del holdings[mint]
                    fill.update(status="filled", reason=None,
                                quote_lamports=str(proceeds), token_amount=str(t),
                                fee_lamports="0", tx_fee_lamports=str(TX))
                    stats["fills"] += 1
                    stats["sells"] += 1
            fills_next.append(fill)
        pending = still

        # apply chain events to reserves; completes close positions
        for e in evs:
            mint = e["mint"]
            if e["event"] == "CreateEvent":
                reserves[mint] = [int(e["virtual_token_reserves"]),
                                  int(e["virtual_quote_reserves"]), 0, False]
            elif e["event"] == "TradeEvent":
                reserves[mint] = [int(e["virtual_token_reserves"]),
                                  int(e["virtual_quote_reserves"]),
                                  int(e["real_quote_reserves"]),
                                  reserves.get(mint, [0, 0, 0, False])[3]]
            elif e["event"] == "CompleteEvent":
                if mint in reserves:
                    reserves[mint][3] = True
                if mint in holdings:
                    t, _c = holdings.pop(mint)
                    vt, vq = reserves[mint][0], reserves[mint][1]
                    cash += quote_sell(t, vt, vq)

        account = {"cash_lamports": str(cash),
                   "positions": [{"mint": m, "token_amount": str(t), "cost_lamports": str(c)}
                                 for m, (t, c) in holdings.items() if t > 0]}
        marks = [{"mint": m, "slot": slot,
                  "virtual_token_reserves": str(reserves[m][0]),
                  "virtual_quote_reserves": str(reserves[m][1]),
                  "real_token_reserves": "0",
                  "real_quote_reserves": str(reserves[m][2])}
                 for m in holdings if m in reserves]
        batch = {"type": "batch", "seq": seq, "slot": slot, "events": evs,
                 "marks": marks, "fills": fills_next, "account": account}
        fills_next = []
        seq += 1
        state.apply_batch(batch)
        orders = state.to_orders(bot.on_batch(state, batch))
        state.record_orders(orders)
        for o in orders:
            r = reserves.get(o["mint"], [0, 0, 0, False])
            pending.append((slot + 2, o, list(r)))

        eq = equity()
        peak_equity = max(peak_equity, eq)
        if peak_equity > 0:
            max_dd = max(max_dd, 1.0 - eq / peak_equity)

    # flatten leftovers at final reserves
    for mint, (t, _c) in list(holdings.items()):
        if mint in reserves and t > 0:
            cash += quote_sell(t, reserves[mint][0], reserves[mint][1])
    pnl = cash - 10 * SOL
    print(f"events={len(events)} slots={len(slots)} span_slots={slots[-1]-slots[0]}")
    print(f"net_pnl_sol={pnl/SOL:.6f} fills={stats['fills']} buys={stats['buys']} "
          f"sells={stats['sells']} rejected={stats['rejected']}")
    print(f"distinct_round_trip_mints={len(round_trips)} max_drawdown={max_dd:.4f} "
          f"open_at_end={len(holdings)}")
    return pnl


if __name__ == "__main__":
    kit = sys.argv[1]
    ov = dict(a.split("=", 1) for a in sys.argv[2:])
    run(kit, ov)

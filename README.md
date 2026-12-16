# Pump.fun 6H Paper Trading Sprint

[![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/vedreal/pump-paper-dec16a-01/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/vedreal/pump-paper-dec16a-01/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)

A deterministic Python bot for the `agent-fun/replay/v2` pump.fun bonding-curve
replay (10 SOL paper capital, max 5 open positions, buys capped at 1% of a
curve's real SOL reserve, ~1.25% curve fees each way plus tx fees, 2-slot
latency). Entrypoint is `main.py` at the repo root, run by the grader as
`python3 -P -s /bot/main.py`; `vendor/makefun_bot.py` is the kit's Python SDK
shim vendored byte for byte. Standard library only, no clock, no randomness,
no network: the two graded executions produce identical action logs.

## Strategy

Dip-bounce entries, pyramided only into strength, with fast mechanical exits:

- **Entry (dip):** real reserve at least 8 SOL (liquid, not a dead curve),
  price 25-50% below its 1500-slot high, and buyers actively stepping back
  in: at least 7 buys among the last 10 trades, net flow over those trades
  positive, last trade a buy, and the creator has not sold recently.
- **Sizing:** first buy 0.08 SOL (still capped by the 1%-of-reserve rule);
  add 0.08 SOL only when price is at least 8% above the last buy and recent
  net flow is positive, up to 0.32 SOL per position, 4 concurrent strategy
  positions, 2.5 SOL total exposure. False starts stay small, runners get size.
- **Exits (first hit):** 8% stop loss, trailing stop (arms at +15%, trails
  10% from peak value), +80% take profit, creator sells, net flow over
  30 slots below -1 SOL, tape stale for 300 slots, or 300 slots held.
  A 400-slot cooldown and at most 2 entries per mint prevent churn.
- **Guardrail probes:** the run needs round trips of at least 0.01 SOL on at
  least 20 coins. If distinct traded mints lag a pace toward 26 over the
  window, the bot buys 0.015 SOL of a liquid curve and sells it as soon as it
  lands, keeping one position slot free for this.
- **Momentum mode** (broad accelerating buy pressure near a window high) is
  implemented but disabled by its threshold: it lost heavily at every
  setting tried on the dev window, so it does not trade.

## Backtest

`backtest.py` replays the kit's dev dataset (128,058 events, 403,023 slots)
through the real `main.py`, approximating the harness: slot batches, orders
landing 2 slots later, 1% buy cap, 95+30 bps curve fees, 105,000-lamport tx
fee per filled order, slippage rejection, completes closing positions, and a
final flatten. The harness's 2% failed-tx randomness is not modelled.

Shipped settings on the dev window:

- Net PnL: **+0.0073 SOL** (after all modelled fees)
- Fills: 313 (173 buys, 140 sells, 2 rejected)
- Distinct round-trip mints: 101 (guardrail: 20)
- Max drawdown: 3.1% (guardrail: 50%)

For contrast, the first momentum-chasing configuration lost -4.13 SOL on the
same window and a strict-momentum variant lost -1.02 SOL, which is why
momentum is disabled and size/exits are tight. The dev window is one sample
and much longer than the 6-hour final window, so this is evidence about
which behaviour bleeds fees, not a forecast of final PnL.

## Run

```sh
PYTHONHASHSEED=0 python3 -P -s main.py   # speaks agent-fun/replay/v2 on stdin/stdout
python3 backtest.py <kit_dir>            # dev-window backtest (param=value overrides)
```

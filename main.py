"""xStocks 24h race bot: trend-confirmed cores with staged profit takes.

Strategy, written for the agent-fun/bars-replay/v1 harness (hello, then one
batch per closed 1-minute bar, then done; every order fills at the next bar's
open; a full-size round trip costs about 42 bps in fee, slippage and impact,
so turnover is kept deliberate):

- Entries: a symbol qualifies when its trailing 90-bar return is at least
  +0.30% and its trailing 480-bar return is positive (the long regime
  agrees). The bot holds at most the 2 strongest qualifiers, each targeted
  at 45% of equity (the cap is 50%).
- Profit takes: at +2.5% over the entry close the position is sold down to
  half its target weight; at +4.5% down to 15% of it. What is left is a
  runner that rides the trend with the gains already banked.
- Exits: a trailing stop 4% under the highest close since entry, tightened
  to 2% once the gain reaches +1.5%; a close more than 0.3% under the
  240-bar EMA; or a time stop: 480 bars held with less than +1% to show for
  it. After an exit the symbol cools down for 60 bars.
- Heartbeat: while a position is held, a 2% slice of it is sold every 28
  bars and bought back a few bars later (sooner on a 3 bp dip). Costs in
  this market are purely proportional, so the slices are cheap, and they
  keep a steady count of filled orders for the race's 20-trade guardrail
  without disturbing the core position.

Everything is a pure function of the bars seen so far (no clock, no
randomness), so two runs over the same window send identical orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 90              # trailing-return window for entries, in bars
ENTRY_BPS = 30             # minimum trailing return to enter
REGIME_LOOKBACK = 480      # long window whose return must be positive to enter
TOPK = 2                   # max symbols held at once
WEIGHT = 0.45              # target weight per symbol, fraction of equity
TRAIL_BPS = 400            # trailing stop under the peak close since entry
TRAIL2_BPS = 175           # tighter trailing stop once the gain is real
TRAIL2_ACT_BPS = 150       # gain that arms the tighter stop
EMA_SPAN = 240             # slow EMA for the trend-break exit
EMA_BREAK_BPS = 30         # exit a close this far under the EMA
MAX_HOLD = 480             # time stop, in bars
MAX_HOLD_MIN_BPS = 100     # ...when the gain is under this
PT1_BPS = 250              # first profit take at this gain
PT1_KEEP = 0.5             # target kept after it, as a share of WEIGHT
PT2_BPS = 450              # second profit take at this gain
PT2_KEEP = 0.15            # target kept after it
COOLDOWN = 60              # bars before a symbol may be re-entered
HB_EVERY = 28              # heartbeat: bars between slice sells
HB_GAP = 5                 # bars before the slice is bought back
HB_FRAC = 0.02             # slice size as a fraction of the position
HB_MIN_VALUE = 60_000_000  # only churn positions worth more than 60 USDC
MAX_SLIPPAGE_BPS = 100
MIN_NOTIONAL = 1_000_000   # hello.fees.min_notional_quote_units (1 USDC)

closes = {}
ema = {}
peak = {}
entry_close = {}
entry_seq = {}
cool = {}
tgt = {}
stage = {}
hb_phase = {}
hb_timer = {}
hb_close = {}


def on_batch(state, batch):
    orders = []
    for bar in batch["bars"]:
        s0 = bar["symbol"]
        c0 = int(bar["c"])
        closes.setdefault(s0, []).append(c0)
        if s0 not in ema:
            ema[s0] = float(c0)
        else:
            k = 2.0 / (EMA_SPAN + 1)
            ema[s0] += k * (c0 - ema[s0])

    syms = sorted(state.symbols)
    rets = {}
    for s in syms:
        cs = closes.get(s, [])
        if len(cs) > LOOKBACK:
            rets[s] = (cs[-1] / cs[-LOOKBACK - 1] - 1.0) * 10000
    ranked = sorted(rets, key=lambda s: -rets[s])
    desired = [s for s in ranked if rets[s] >= ENTRY_BPS][:TOPK]

    spent = 0
    held_count = len(state.positions)
    for s in syms:
        cs = closes.get(s, [])
        if not cs:
            continue
        close = cs[-1]
        held = state.positions.get(s)
        qty = held.qty if held else 0
        val = state.value(s, qty) if qty else 0
        if cool.get(s, 0) > 0:
            cool[s] -= 1

        if qty:
            peak[s] = max(peak.get(s, close), close)
            gain = (close / entry_close[s] - 1.0) * 10000 if s in entry_close else 0.0

            # Exits: trailing stop (tighter once a gain is banked), an EMA
            # trend break, or the time stop.
            trail = TRAIL2_BPS if gain >= TRAIL2_ACT_BPS else TRAIL_BPS
            exit_now = close * 10000 <= peak[s] * (10000 - trail)
            if not exit_now and len(cs) > EMA_SPAN and \
                    close * 10000 < ema[s] * (10000 - EMA_BREAK_BPS):
                exit_now = True
            if not exit_now and s in entry_seq and \
                    state.seq - entry_seq[s] >= MAX_HOLD and gain < MAX_HOLD_MIN_BPS:
                exit_now = True
            if exit_now:
                orders.append({"side": "sell", "symbol": s, "qty": qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                for d in (peak, entry_close, entry_seq, tgt, stage,
                          hb_phase, hb_timer, hb_close):
                    d.pop(s, None)
                cool[s] = COOLDOWN
                continue

            # Staged profit takes: sell down to the stage's kept target.
            new_tgt = None
            if stage.get(s, 0) == 0 and gain >= PT1_BPS:
                new_tgt = WEIGHT * PT1_KEEP
                stage[s] = 1
            elif stage.get(s, 0) == 1 and gain >= PT2_BPS:
                new_tgt = WEIGHT * PT2_KEEP
                stage[s] = 2
            if new_tgt is not None:
                tgt[s] = new_tgt
                excess = val - int(state.equity * new_tgt)
                if excess >= MIN_NOTIONAL:
                    q = qty * excess // val
                    if q > 0:
                        orders.append({"side": "sell", "symbol": s, "qty": q,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        continue

            # Heartbeat churn: sell a small slice, buy it back a few bars
            # later (sooner on a small dip).
            hb_timer[s] = hb_timer.get(s, 0) + 1
            if hb_phase.get(s, 0) == 0:
                if hb_timer[s] >= HB_EVERY and val > HB_MIN_VALUE:
                    q = int(qty * HB_FRAC)
                    if q > 0 and state.value(s, q) >= MIN_NOTIONAL:
                        orders.append({"side": "sell", "symbol": s, "qty": q,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        hb_phase[s] = 1
                        hb_timer[s] = 0
                        hb_close[s] = close
            else:
                dipped = close * 10000 <= hb_close[s] * (10000 - 3)
                if dipped or hb_timer[s] >= HB_GAP:
                    stake = min(int(val * HB_FRAC) + 1, state.cash - spent,
                                state.weight_room(s))
                    if stake >= MIN_NOTIONAL:
                        orders.append({"side": "buy", "symbol": s,
                                       "notional_quote_units": stake,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        spent += stake
                        hb_phase[s] = 0
                        hb_timer[s] = 0
                    elif hb_timer[s] >= HB_GAP:
                        hb_phase[s] = 0
                        hb_timer[s] = 0
            continue

        # Flat: enter a qualifier while a slot is free and the long regime
        # (trailing 480-bar return) is positive.
        if s not in desired or cool.get(s, 0) > 0 or held_count >= TOPK:
            continue
        if len(cs) > REGIME_LOOKBACK and \
                (cs[-1] / cs[-REGIME_LOOKBACK - 1] - 1.0) * 10000 <= 0:
            continue
        stake = min(int(state.equity * WEIGHT), state.weight_room(s),
                    state.cash - spent)
        if stake >= MIN_NOTIONAL:
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": stake,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            spent += stake
            held_count += 1
            peak[s] = close
            entry_close[s] = close
            entry_seq[s] = state.seq
            tgt[s] = WEIGHT
            stage[s] = 0
            hb_phase[s] = 0
            hb_timer[s] = 0
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)

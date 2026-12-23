"""AURORA 72 - Adaptive Upside Regime & Risk Allocation."""


import os
import sys
from collections import deque

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)

import makefun_bars


UNIVERSE = (
    "FARTCOIN", "JITOSOL", "POPCAT",
    "RAY", "SOL", "WETH", "WIF",
)
UNIT = 1_000_000
MIN_ORDER = 25 * UNIT
MIN_ADJUST = 150 * UNIT
MAX_WEIGHT = 0.235
BUY_SLIP = 100
SELL_SLIP = 150

HIST = {s: deque(maxlen=64) for s in UNIVERSE}

PEAKS = {}
ENTERED = {}
BLOCKED = {}


live_bar = -1
last_batch = None
last_rebalance = -100
last_regime = "cold"
equity_peak = 0
risk_pause = -1
hard_stop = False
participation_done = False


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def ret(xs, n):
    if len(xs) <= n or xs[-n - 1] <= 0:
        return 0.0
    return xs[-1] / xs[-n - 1] - 1.0


def ema(xs, n):
    a = 2.0 / (n + 1.0)
    v = float(xs[0])
    for x in xs[1:]:
        v += a * (x - v)
    return v


def efficiency(xs, n):
    if len(xs) <= n:
        return 0.0
    ys = xs[-n - 1:]
    path = sum(abs(b - a) for a, b in zip(ys, ys[1:]))
    return abs(ys[-1] - ys[0]) / path if path else 0.0


def volatility(xs, n=12):
    ys = xs[-n - 1:]
    rs = [
        b / a - 1.0
        for a, b in zip(ys, ys[1:])
        if a > 0
    ]
    if not rs:
        return 0.01
    m = mean(rs)
    return max(
        0.004,
        mean([(r - m) ** 2 for r in rs]) ** 0.5
    )


def features(xs):
    p = xs[-1]
    n = len(xs)

    r1 = ret(xs, 1)
    r3 = ret(xs, 3)
    r6 = ret(xs, 6)
    r12 = ret(xs, 12)
    r24 = ret(xs, 24)

    e6 = ema(xs, 6)
    e12 = ema(xs, 12)
    e24 = ema(xs, 24)

    prior = xs[-13:-1] if n >= 13 else xs[:-1]
    breakout = p / max(prior) - 1.0 if prior else 0.0

    hi = max(xs[-13:]) if n >= 13 else max(xs)
    draw = p / hi - 1.0

    vol = volatility(xs, 12)
    eff = efficiency(xs, 12)

    trend = (
        0.45 * (p / e12 - 1.0)
        + 0.30 * (e6 / e12 - 1.0)
        + 0.25 * (e12 / e24 - 1.0)
    )

    score = (
        1.05 * r3
        + 1.15 * r6
        + 0.85 * r12
        + 0.45 * r24
        + 1.25 * trend
        + 0.65 * breakout
        + 0.035 * eff
        - 0.35 * vol
    )

    return {
        "p": p,
        "n": n,
        "r1": r1,
        "r3": r3,
        "r6": r6,
        "r12": r12,
        "r24": r24,
        "e6": e6,
        "e12": e12,
        "e24": e24,
        "breakout": breakout,
        "draw": draw,
        "vol": vol,
        "eff": eff,
        "trend": trend,
        "score": score,
    }


def classify(f):
    ready = [
        x for x in f.values()
        if x["n"] >= 13
    ]
    early = [
        x for x in f.values()
        if x["n"] >= 7
    ]

    if not ready and not early:
        return "cold", 0.0, 0.0, 0.0

    base = ready or early

    breadth6 = mean([
        1.0 if x["r6"] > 0 else 0.0
        for x in base
    ])
    breadth12 = mean([
        1.0 if x["r12"] > 0 else 0.0
        for x in base
    ])
    breadth_trend = mean([
        1.0 if x["trend"] > 0 else 0.0
        for x in base
    ])

    med6 = sorted(x["r6"] for x in base)[len(base) // 2]
    med12 = sorted(x["r12"] for x in base)[len(base) // 2]
    med_trend = sorted(
        x["trend"] for x in base
    )[len(base) // 2]

    surge = (
        len(early) >= 5
        and breadth6 >= 0.71
        and breadth_trend >= 0.57
        and med6 >= 0.018
        and med_trend > 0.002
    )

    bull = (
        len(ready) >= 5
        and breadth6 >= 0.57
        and breadth12 >= 0.57
        and breadth_trend >= 0.57
        and med6 > 0.002
        and med12 > 0.004
        and med_trend > 0.0
    )

    bear = (
        breadth6 <= 0.29
        or breadth12 <= 0.29
        or med12 < -0.018
        or (
            med6 < -0.012
            and breadth_trend <= 0.29
        )
    )

    if surge:
        regime = "surge"
    elif bull:
        regime = "bull"
    elif bear:
        regime = "bear"
    elif (
        breadth6 >= 0.43
        and breadth12 >= 0.43
        and med6 > -0.006
        and med12 > -0.008
    ):
        regime = "mixed"
    else:
        regime = "defensive"

    strength = clamp(
        0.40 * breadth6
        + 0.35 * breadth12
        + 0.25 * breadth_trend,
        0.0,
        1.0,
    )

    return regime, strength, med6, med12


def sell_order(symbol, qty):
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": int(qty),
        "max_slippage_bps": SELL_SLIP,
    }


def buy_order(symbol, amount):
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": int(amount),
        "max_slippage_bps": BUY_SLIP,
    }


def on_batch(state, batch):
    global live_bar, last_batch, last_rebalance
    global last_regime, equity_peak
    global risk_pause, hard_stop, participation_done

    seq = int(getattr(state, "seq", 0) or 0)

    if seq == last_batch:
        return []

    last_batch = seq

    warming = bool(getattr(state, "warming_up", False))

    for s in UNIVERSE:
        try:
            px = state.close(s)
        except Exception:
            px = None

        if px is not None and int(px) > 0:
            HIST[s].append(int(px))

    if warming or seq <= 0:
        return []

    if seq <= live_bar:
        return []

    live_bar = seq

    held = getattr(state, "positions", {}) or {}
    cash = max(0, int(getattr(state, "cash", 0) or 0))
    equity = max(
        1,
        int(getattr(state, "equity", 0) or 0),
    )

    equity_peak = max(equity_peak, equity)

    dd = (
        1.0 - equity / equity_peak
        if equity_peak
        else 0.0
    )

    orders = []
    sold = set()

    def liquidate(symbol):
        if symbol in held and symbol not in sold:
            qty = int(held[symbol].qty)
            if qty > 0:
                orders.append(sell_order(symbol, qty))
                sold.add(symbol)
                BLOCKED[symbol] = seq + 6

    # Hard drawdown stop.
    if dd >= 0.12:
        hard_stop = True

    if hard_stop:
        for s in list(held):
            liquidate(s)
        return orders[:16]

    if dd >= 0.08:
        risk_pause = max(risk_pause, seq + 12)

    f = {
        s: features(list(HIST[s]))
        for s in UNIVERSE
        if HIST[s]
    }

    if not f:
        return []

    regime, strength, med6, med12 = classify(f)

    # Per-position trailing and stop-loss exits.
    for s, h in list(held.items()):
        if s not in f:
            continue

        px = f[s]["p"]
        PEAKS[s] = max(PEAKS.get(s, px), px)

        age = seq - ENTERED.get(s, seq)
        peak_dd = px / PEAKS[s] - 1.0

        try:
            cost = int(h.cost)
            value = int(state.value(s, int(h.qty)))
        except Exception:
            cost = 0
            value = 0

        pnl = value / cost - 1.0 if cost > 0 else 0.0

        trail = 0.055 + 1.8 * f[s]["vol"]
        trail = clamp(trail, 0.06, 0.11)

        if (
            pnl <= -0.065
            or (
                age >= 3
                and peak_dd <= -trail
                and f[s]["r3"] < 0
            )
            or (
                regime == "bear"
                and f[s]["trend"] < 0
                and f[s]["r6"] < -0.01
            )
        ):
            liquidate(s)

    if regime == "bear":
        for s in list(held):
            liquidate(s)

        last_regime = regime
        return orders[:16]

    exposure_map = {
        "surge": 0.94,
        "bull": 0.82,
        "mixed": 0.36,
        "defensive": 0.16,
        "cold": 0.0,
    }

    exposure = exposure_map.get(regime, 0.0)

    if regime in ("surge", "bull"):
        exposure *= 0.88 + 0.12 * strength

    # Drawdown brake.
    if dd >= 0.04:
        exposure *= 0.65
    if dd >= 0.06:
        exposure *= 0.55
    if dd >= 0.08:
        exposure *= 0.35

    if seq < risk_pause and regime != "surge":
        exposure = min(exposure, 0.18)

    cadence = 8 if regime == "surge" else 12

    improved = (
        (last_regime == "cold" and regime != "cold")
        or (last_regime == "defensive" and regime in ("mixed", "bull", "surge"))
        or (last_regime == "mixed" and regime in ("bull", "surge"))
        or (last_regime == "bull" and regime == "surge")
    )

    due = (
        seq - last_rebalance >= cadence
        or improved
        or (
            regime == "surge"
            and seq - last_rebalance >= 4
        )
    )

    last_regime = regime

    if not due:
        return orders[:16]

    if regime == "cold":
        return orders[:16]

    last_rebalance = seq

    ranked = sorted(
        f,
        key=lambda s: (
            f[s]["score"]
            + (0.012 if s in held else 0.0)
        ),
        reverse=True,
    )

    if regime == "surge":
        slots = 5
        min_score = -0.01
    elif regime == "bull":
        slots = 5
        min_score = 0.0
    elif regime == "mixed":
        slots = 4
        min_score = 0.012
    else:
        slots = 3
        min_score = 0.025

    selected = []

    for s in ranked:
        x = f[s]

        if seq < BLOCKED.get(s, -1):
            continue

        if regime in ("surge", "bull"):
            ok = (
                x["n"] >= 7
                and x["score"] >= min_score
                and x["r6"] > -0.004
                and x["trend"] > -0.004
                and x["draw"] > -0.09
            )
        else:
            ok = (
                x["n"] >= 13
                and x["score"] >= min_score
                and x["r6"] > 0
                and x["r12"] > 0
                and x["trend"] > 0
                and x["draw"] > -0.07
            )

        if ok:
            selected.append(s)

        if len(selected) >= slots:
            break

    # Anti-zero-trade fallback after normal entry window.
    if (
        not selected
        and not held
        and not participation_done
        and seq >= 36
        and regime != "bear"
    ):
        selected = ranked[:4]
        exposure = 0.04
        participation_done = True

    if not selected:
        for s in list(held):
            if seq - ENTERED.get(s, seq) >= 6:
                liquidate(s)
        return orders[:16]

    weights = {}

    for s in selected:
        vol_factor = clamp(
            0.012 / max(f[s]["vol"], 0.006),
            0.72,
            1.18,
        )
        raw = max(0.15, 1.0 + 4.0 * f[s]["score"])
        weights[s] = raw * vol_factor

    total_w = sum(weights.values()) or 1.0

    targets = {
        s: min(
            MAX_WEIGHT,
            exposure * weights[s] / total_w,
        )
        for s in selected
    }

    # Exit holdings no longer selected.
    for s in list(held):
        if s in sold:
            continue

        age = seq - ENTERED.get(s, seq)

        if (
            s not in targets
            and (
                age >= 6
                or regime in ("surge", "bull")
                or len(selected) >= slots
            )
        ):
            liquidate(s)
            continue

        if s not in targets:
            continue

        current = int(state.value(s, held[s].qty))

        target = int(equity * targets[s])
        excess = current - target

        # Large reductions only, avoiding tiny rebalances.
        if excess >= max(MIN_ADJUST, int(equity * 0.045)):
            qty = int(held[s].qty) * excess // max(current, 1)
            qty = min(qty, int(held[s].qty))

            if qty > 0:
                orders.append(sell_order(s, qty))
                sold.add(s)

    budget = int(cash * 0.985)

    for s in selected:
        if len(orders) >= 16 or budget < MIN_ORDER:
            break

        if s in sold:
            continue

        current = (
            int(state.value(s, held[s].qty))
            if s in held else 0
        )

        target = int(equity * targets[s])
        gap = target - current
        threshold = MIN_ADJUST if s in held else MIN_ORDER

        if gap < threshold:
            continue

        room = max(0, int(state.weight_room(s)))

        amount = min(
            gap,
            int(room * 0.98),
            budget,
        )

        if amount < threshold:
            continue

        orders.append(buy_order(s, amount))
        budget -= amount

        if s not in held:
            ENTERED[s] = seq
            PEAKS[s] = f[s]["p"]

    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)

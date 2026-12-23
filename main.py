"""Bot paper-trading bar 1 jam untuk universe Solana.

Idenya sederhana dan sengaja dibuat mudah diaudit: ikuti momentum
multi-horizon hanya ketika pasar secara keseluruhan tidak sedang
jatuh, batasi ukuran tiap posisi, dan keluar cepat ketika tren
berbalik. Semua keputusan murni fungsi dari bar yang sudah terlihat,
jadi dua run dengan feed yang sama selalu menghasilkan order yang
sama persis.

Protokolnya bars-replay/v1 lewat shim vendor di sebelah file ini.
Order yang diputuskan pada bar k dieksekusi di open bar k+1, jadi
bot tidak pernah memakai harga masa depan.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

UNIVERSE = ("FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF")

# Horizon momentum dalam satuan bar (1 bar = 1 jam).
HORIZONS = (6, 12, 24)
HORIZON_WEIGHTS = (0.45, 0.35, 0.20)

# Jendela penilaian: 72 bar total, jadi bot harus cukup aktif di
# awal tetapi tidak menghabiskan modal untuk fee di akhir.
WINDOW_BARS = 72

# Batas risiko per simbol dan per reply.
MAX_WEIGHT_FRACTION = 0.235
SLIPPAGE_BPS = 220

# Ambang keluar: trailing stop dari harga tertinggi sejak masuk,
# plus stop keras terhadap harga rata-rata beli.
TRAIL_FRACTION = 0.055
HARD_STOP_FRACTION = 0.07

# Ukuran order terkecil yang masih masuk akal terhadap fee 10 bps.
# quote_scale diasumsikan 6 (USDC), tetapi nilai ini diskalakan ulang
# dari hello saat batch pertama tiba.
MIN_NOTIONAL_USDC = 45


class Memory:
    """Semua ingatan bot antar-bar, dikumpulkan di satu tempat."""

    def __init__(self):
        self.closes = {symbol: [] for symbol in UNIVERSE}
        self.ema_fast = {}
        self.peak_since_entry = {}
        self.entry_bar = {}
        self.orders_sent = 0
        self.last_rebalance_seq = -100
        self.peak_equity = 0
        self.quote_scale = 6
        self.min_notional = MIN_NOTIONAL_USDC * 1_000_000

    def observe(self, state, batch):
        """Catat close terbaru dari batch ini ke riwayat."""
        capital = state.hello.get("capital") or {}
        scale = capital.get("quote_scale")
        if isinstance(scale, int) and 0 <= scale <= 18:
            self.quote_scale = scale
            self.min_notional = MIN_NOTIONAL_USDC * (10 ** scale)
        for bar in batch.get("bars") or []:
            symbol = bar.get("symbol")
            if symbol not in self.closes:
                continue
            try:
                close = int(bar.get("c"))
            except (TypeError, ValueError):
                continue
            if close <= 0:
                continue
            series = self.closes[symbol]
            series.append(close)
            # Riwayat lama tidak lagi dipakai skor; potong agar tetap ramping.
            if len(series) > 96:
                del series[: len(series) - 96]
            previous = self.ema_fast.get(symbol)
            if previous is None:
                self.ema_fast[symbol] = float(close)
            else:
                # EMA span 8: alpha = 2 / (8 + 1).
                self.ema_fast[symbol] = previous + (close - previous) * (2.0 / 9.0)
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity

    def ready_symbols(self):
        """Simbol yang riwayatnya cukup panjang untuk dinilai."""
        return [s for s in UNIVERSE if len(self.closes[s]) >= 13]


MEM = Memory()


def lookback_return(series, bars_back):
    """Return sederhana dari bars_back bar lalu ke close terakhir."""
    if len(series) <= bars_back:
        return None
    then = series[-1 - bars_back]
    if then <= 0:
        return None
    return series[-1] / then - 1.0


def realised_volatility(series, span=12):
    """Simpangan baku return per bar pada span terakhir."""
    window = series[-(span + 1):]
    if len(window) < 4:
        return 0.02
    steps = []
    for older, newer in zip(window, window[1:]):
        if older > 0:
            steps.append(math.log(newer / older))
    if len(steps) < 3:
        return 0.02
    mean = sum(steps) / len(steps)
    variance = sum((step - mean) ** 2 for step in steps) / len(steps)
    return max(math.sqrt(variance), 0.0015)


def median(values):
    """Median daftar float; daftar kosong dianggap netral."""
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return 0.5 * (ordered[middle - 1] + ordered[middle])


def symbol_score(symbol):
    """Skor momentum ternormalisasi volatilitas untuk satu simbol.

    Return 6/12/24 bar ditimbang, lalu dibagi volatilitas supaya
    koin yang liar tidak selalu menang hanya karena geraknya besar.
    Bonus kecil bila harga di atas EMA cepatnya.
    """
    series = MEM.closes[symbol]
    blended = 0.0
    weight_used = 0.0
    for horizon, weight in zip(HORIZONS, HORIZON_WEIGHTS):
        value = lookback_return(series, horizon)
        if value is None:
            continue
        blended += weight * value
        weight_used += weight
    if weight_used == 0.0:
        return None
    blended /= weight_used
    vol = realised_volatility(series)
    score = blended / (vol * 6.0)
    ema = MEM.ema_fast.get(symbol)
    if ema and series[-1] > ema:
        score += 0.12
    elif ema:
        score -= 0.12
    return score


def read_regime(ready):
    """Klasifikasikan pasar dari breadth dan median return.

    Breadth adalah fraksi simbol yang close-nya di atas EMA cepat.
    Hasilnya pasangan (label, target_eksposur): label dipakai untuk
    keputusan kasar, target untuk ukuran posisi.
    """
    if not ready:
        return "cold", 0.0
    above = 0
    medians_input = []
    for symbol in ready:
        series = MEM.closes[symbol]
        ema = MEM.ema_fast.get(symbol)
        if ema is not None and series[-1] > ema:
            above += 1
        value = lookback_return(series, 12)
        if value is not None:
            medians_input.append(value)
    breadth = above / len(ready)
    drift = median(medians_input)
    if breadth >= 0.72 and drift > 0.02:
        return "surge", 0.92
    if breadth >= 0.55 and drift > 0.0:
        return "bull", 0.78
    if breadth >= 0.40 and drift > -0.03:
        return "mixed", 0.52
    if breadth >= 0.28 and drift > -0.07:
        return "defensive", 0.26
    return "bear", 0.0


def average_entry_price(state, symbol, holding):
    """Harga beli rata-rata dalam skala harga bar, atau None."""
    info = state.symbols.get(symbol) or {}
    qty_scale = info.get("qty_scale")
    price_scale = info.get("price_scale")
    if not isinstance(qty_scale, int) or not isinstance(price_scale, int):
        return None
    if holding.qty <= 0:
        return None
    # cost (quote units) -> harga per unit dalam skala price_scale.
    numerator = holding.cost * (10 ** (qty_scale + price_scale))
    denominator = holding.qty * (10 ** MEM.quote_scale)
    if denominator <= 0:
        return None
    return numerator / denominator


def exit_orders(state, regime, seq, bars_left):
    """Order jual untuk posisi yang harus ditutup bar ini.

    Alasan keluar, urut dari yang paling mendesak: regime bear,
    drawdown portofolio dalam, trailing stop, stop keras, momentum
    6 bar berbalik tajam, dan sisa jendela yang sudah terlalu pendek
    untuk menahan risiko. Posisi yang baru dibuka diberi napas dua
    bar sebelum aturan momentum boleh menutupnya, supaya bot tidak
    churn karena noise satu bar.
    """
    orders = []
    drawdown = 0.0
    if MEM.peak_equity > 0:
        drawdown = 1.0 - state.equity / MEM.peak_equity
    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        if holding.qty <= 0:
            continue
        close = state.close(symbol)
        if close is None or close <= 0:
            continue
        peak = MEM.peak_since_entry.get(symbol, close)
        if close > peak:
            peak = close
            MEM.peak_since_entry[symbol] = close
        held_for = seq - MEM.entry_bar.get(symbol, seq)
        reason = None
        if regime == "bear":
            reason = "regime"
        elif drawdown >= 0.12:
            reason = "drawdown"
        elif bars_left <= 2:
            reason = "window_end"
        elif peak > 0 and close <= peak * (1.0 - TRAIL_FRACTION) and held_for >= 2:
            reason = "trail"
        else:
            entry_price = average_entry_price(state, symbol, holding)
            if entry_price and close <= entry_price * (1.0 - HARD_STOP_FRACTION):
                reason = "hard_stop"
            elif held_for >= 3:
                momentum = lookback_return(MEM.closes.get(symbol, []), 6)
                if momentum is not None and momentum < -0.045:
                    reason = "momentum_flip"
        if reason is not None:
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": int(holding.qty),
                    "max_slippage_bps": SLIPPAGE_BPS,
                }
            )
    return orders


def buy_size(state, symbol, target_value, cash_budget):
    """Notional beli yang lolos semua batas, atau 0 bila terlalu kecil.

    Batas yang dihormati sekaligus: target nilai posisi, sisa ruang
    bobot maksimum dari shim, dan anggaran cash reply ini (hasil
    jual di reply yang sama tidak ikut mendanai beli).
    """
    held = state.positions.get(symbol)
    current_value = state.value(symbol, held.qty) if held else 0
    gap = int(target_value) - int(current_value)
    if gap <= 0:
        return 0
    room = state.weight_room(symbol)
    # Sisakan margin kecil di bawah cap bobot agar pembulatan dan
    # gerak harga semalam tidak membuat order ditolak max_weight.
    cap_value = int(state.equity * MAX_WEIGHT_FRACTION) - int(current_value)
    size = min(gap, room, cap_value, int(cash_budget))
    if size < MEM.min_notional:
        return 0
    return int(size)


def ranked_symbols(ready):
    """Simbol siap urut skor menurun; seri dipecah nama agar stabil."""
    scored = []
    for symbol in ready:
        score = symbol_score(symbol)
        if score is not None:
            scored.append((symbol, score))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored


def on_batch(state, batch):
    MEM.observe(state, batch)
    if state.warming_up:
        return []
    seq = int(batch.get("seq", state.seq))
    # Bar yang bisa ditradingkan dihitung dari akhir warm-up.
    trade_seq = seq - int(state.warmup_bars or 0)
    bars_left = WINDOW_BARS - trade_seq
    if bars_left <= 1:
        # Order di bar terakhir ditolak harness; posisi di-flatten
        # otomatis, jadi tidak ada gunanya mengirim apa pun.
        return []
    ready = MEM.ready_symbols()
    if len(ready) < 3 or state.equity <= 0:
        return []
    regime, exposure = read_regime(ready)

    # Rem drawdown bertahap: makin dalam turun dari puncak equity,
    # makin kecil eksposur yang diizinkan.
    if MEM.peak_equity > 0:
        drawdown = 1.0 - state.equity / MEM.peak_equity
        if drawdown >= 0.08:
            exposure = min(exposure, 0.18)
        elif drawdown >= 0.05:
            exposure = min(exposure, 0.40)

    orders = exit_orders(state, regime, seq, bars_left)
    sold = {order["symbol"] for order in orders}
    if regime == "bear" or exposure <= 0.0:
        MEM.orders_sent += len(orders)
        return orders

    # Rebalance berkala saja, kecuali belum punya posisi sama sekali
    # atau regime sedang surge. Ini menekan churn dan fee.
    has_position = any(
        holding.qty > 0 and symbol not in sold
        for symbol, holding in state.positions.items()
    )
    cadence = 6 if regime == "surge" else 9
    due = (seq - MEM.last_rebalance_seq) >= cadence
    # Fallback anti-pasif: kalau sampai pertengahan jendela belum ada
    # order sama sekali, paksa masuk kecil ke simbol terkuat supaya
    # syarat minimum trades tidak gagal karena terlalu hati-hati.
    forced = MEM.orders_sent == 0 and trade_seq >= 30
    if has_position and not due and not forced:
        MEM.orders_sent += len(orders)
        return orders

    ranking = ranked_symbols(ready)
    if not ranking:
        MEM.orders_sent += len(orders)
        return orders
    # Ambil 2-3 terkuat yang skornya positif; saat forced, longgarkan
    # syarat positif karena tujuannya sekadar tidak kosong total.
    picks = []
    for symbol, score in ranking:
        if symbol in sold:
            continue
        if score > 0.05 or (forced and len(picks) < 2):
            picks.append((symbol, score))
        if len(picks) >= 3:
            break
    if not picks:
        MEM.orders_sent += len(orders)
        return orders

    if forced and not has_position:
        exposure = max(exposure, 0.30)
    total_target = state.equity * exposure
    # Bobot relatif dari skor (digeser agar tetap positif) dibagi
    # volatilitas: yang kuat dan tenang dapat jatah lebih besar.
    weights = {}
    for symbol, score in picks:
        vol = realised_volatility(MEM.closes[symbol])
        weights[symbol] = max(score + 0.35, 0.05) / max(vol, 0.004)
    weight_sum = sum(weights.values()) or 1.0

    cash_budget = int(state.cash)
    # Jangan habiskan cash sampai nol; sisakan bantalan fee/slippage.
    cash_budget = int(cash_budget * 0.985)
    max_orders = 16
    caps = state.hello.get("caps") or {}
    if isinstance(caps.get("max_orders_per_bar"), int):
        max_orders = max(1, caps["max_orders_per_bar"])

    for symbol, _score in picks:
        if len(orders) >= max_orders:
            break
        target_value = total_target * weights[symbol] / weight_sum
        target_value = min(target_value, state.equity * MAX_WEIGHT_FRACTION)
        size = buy_size(state, symbol, target_value, cash_budget)
        if size <= 0:
            continue
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": int(size),
                "max_slippage_bps": SLIPPAGE_BPS,
            }
        )
        cash_budget -= size
        close = state.close(symbol)
        if close:
            MEM.peak_since_entry[symbol] = max(
                MEM.peak_since_entry.get(symbol, close), close
            )
        if symbol not in state.positions:
            MEM.entry_bar[symbol] = seq

    if any(order["side"] == "buy" for order in orders):
        MEM.last_rebalance_seq = seq
    MEM.orders_sent += len(orders)
    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bars.run(on_batch)

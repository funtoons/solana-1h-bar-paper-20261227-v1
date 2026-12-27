#!/usr/bin/env python3
"""Solana 1H bar paper-trading bot: volatility-filtered trend/momentum.

Protocol agent-fun/bars-replay/v1: read the hello line, then one batch
message per bar on stdin, and answer each batch with one reply line of
orders on stdout. Orders decided on a bar fill at the next bar's open.

Strategy (deterministic, long only, no network, stdlib only):
  * Multi-horizon momentum (3/6/12/24 bar returns) blended with EMA
    trend (6 vs 18, 12 vs 36), each normalised by realised volatility
    so a quiet steady climb outranks a noisy spike of the same size.
  * A market-regime filter sets gross exposure from breadth (share of
    symbols in an uptrend) and the median score: near fully invested
    in a broad advance, mostly cash in a broad decline, partial in
    between. Gross is also scaled down when median volatility is high.
  * The strongest few symbols (at most four) are held, sized by score
    with a mild inverse-volatility tilt, capped below the 25% weight
    limit, and entered in stages over consecutive confirming bars.
  * Exits use score/trend reversal plus a volatility-scaled trailing
    stop from the peak close since entry, with a short cooldown.
  * Rebalancing uses a hysteresis band so fees (10 bps) and slippage
    (5 bps) are not spent chasing small weight drift; the band narrows
    late in the window if the trade count is still low.
"""

import json
import math
import sys

MAX_POSITIONS = 4
WEIGHT_CAP = 0.24
SCORE_FLOOR = 0.15
BUY_BAND = 0.03
TRIM_BAND = 0.06
REVIEW_EVERY = 6
MAX_SLIPPAGE_BPS = 60


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(values):
    vals = sorted(values)
    n = len(vals)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return vals[mid]
    return 0.5 * (vals[mid - 1] + vals[mid])


def ema(values, period):
    if not values:
        return 0.0
    k = 2.0 / (period + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def ret(closes, n):
    if len(closes) <= n or closes[-1 - n] <= 0:
        return None
    return closes[-1] / closes[-1 - n] - 1.0


def realised_vol(closes, window=18):
    rets = []
    for i in range(max(1, len(closes) - window), len(closes)):
        if closes[i - 1] > 0 and closes[i] > 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 4:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


class SymbolState:
    def __init__(self, price_scale, qty_scale):
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.closes = []
        self.highs = []
        self.peak_since_entry = 0.0
        self.cooldown_until = -1
        self.candidate_streak = 0
        self.score = 0.0
        self.vol = 0.01
        self.ret6 = 0.0
        self.ret12 = 0.0
        self.ret24 = 0.0
        self.trend = 0.0

    def add_bar(self, bar):
        scale = 10 ** self.price_scale
        self.closes.append(int(bar["c"]) / scale)
        self.highs.append(int(bar["h"]) / scale)
        if len(self.closes) > 240:
            self.closes = self.closes[-240:]
            self.highs = self.highs[-240:]

    def analyse(self):
        closes = self.closes
        self.vol = realised_vol(closes)
        r3 = ret(closes, 3)
        r6 = ret(closes, 6)
        r12 = ret(closes, 12)
        r24 = ret(closes, 24)
        self.ret6 = r6 if r6 is not None else 0.0
        self.ret12 = r12 if r12 is not None else self.ret6
        self.ret24 = r24 if r24 is not None else self.ret12
        fast = ema(closes[-36:], 6)
        slow = ema(closes[-36:], 18)
        self.trend = fast / slow - 1.0 if slow > 0 else 0.0
        slow36 = ema(closes[-72:], 36)
        mid = ema(closes[-72:], 12)
        trend_long = mid / slow36 - 1.0 if slow36 > 0 else self.trend

        mom = 0.0
        weight = 0.0
        for value, w in ((r6, 0.45), (r12, 0.35), (r24, 0.20)):
            if value is not None:
                mom += w * value
                weight += w
        if weight > 0:
            mom /= weight
        vol = self.vol
        z_mom = mom / (vol * math.sqrt(12.0) + 0.004)
        z_trend = self.trend / (vol * 3.0 + 0.003)
        z_long = trend_long / (vol * 4.0 + 0.004)
        z_fast = (r3 or 0.0) / (vol * math.sqrt(3.0) + 0.002)
        score = (
            0.45 * math.tanh(z_mom)
            + 0.25 * math.tanh(z_trend)
            + 0.15 * math.tanh(z_long)
            + 0.15 * math.tanh(z_fast)
        )
        # Small breakout bonus: closing at a fresh 24-bar high confirms
        # the move instead of merely echoing old returns.
        if len(self.highs) >= 25 and closes[-1] >= max(self.highs[-25:-1]):
            score += 0.05
        self.score = clamp(score, -1.0, 1.0)
        return self.score


class Bot:
    def __init__(self, hello):
        self.symbols = {}
        for spec in hello.get("symbols", []):
            self.symbols[spec["symbol"]] = SymbolState(
                int(spec["price_scale"]), int(spec["qty_scale"])
            )
        caps = hello.get("caps", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.max_weight = int(caps.get("max_weight_bps", 2500)) / 10000.0
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        fees = hello.get("fees", {})
        self.min_notional = int(fees.get("min_notional_quote_units", "1000000"))
        self.trades = 0
        self.order_seq = 0
        self.cached_targets = {}
        self.last_review = -10 ** 9

    def next_id(self, seq, symbol, side):
        self.order_seq += 1
        return "%s-%d-%s-%d" % (side[0], seq, symbol.lower(), self.order_seq)

    def target_weights(self, seq, held=()):
        states = self.symbols
        for st in states.values():
            if st.closes:
                st.analyse()
        live = [s for s, st in states.items() if len(st.closes) >= 7]
        if not live:
            return {}
        scores = [states[s].score for s in live]
        med_score = median(scores)
        breadth = sum(1 for s in live if states[s].trend > 0) / len(live)
        med_vol = median([states[s].vol for s in live])
        med_ret24 = median([states[s].ret24 for s in live])

        # Asymmetric by design: beating buy-and-hold in an advance
        # needs near-full exposure, while in a decline any low
        # exposure already beats it, so lean in faster than out is
        # not the rule -- cut hard, but commit when breadth confirms.
        gross = clamp(0.48 + 0.85 * med_score + 0.40 * (breadth - 0.5), 0.0, 0.97)
        if med_ret24 < -0.04 and breadth < 0.3:
            gross = min(gross, 0.12)
        if med_score < -0.2:
            gross = min(gross, 0.15)
        if breadth >= 0.57 and med_score > 0.15:
            gross = max(gross, 0.88)
        if breadth >= 0.7 and med_score > 0.25:
            gross = max(gross, 0.95)
        if med_vol > 0.012:
            gross *= clamp(0.012 / med_vol, 0.55, 1.0)
        if gross < 0.06:
            for st in states.values():
                st.candidate_streak = 0
            return {}

        # Incumbents get a persistence bonus: swapping one hourly
        # leader for another rarely earns back the round-trip cost.
        ranked = sorted(
            live,
            key=lambda s: states[s].score + (0.20 if s in held else 0.0),
            reverse=True,
        )
        candidates = []
        for sym in ranked:
            st = states[sym]
            if len(candidates) >= MAX_POSITIONS:
                break
            if seq <= st.cooldown_until:
                continue
            if st.vol > 0.035:
                continue
            floor = 0.02 if sym in held else SCORE_FLOOR
            if st.score <= floor:
                continue
            if st.ret12 < -0.01 or st.trend < -0.002:
                continue
            candidates.append(sym)
        # In a broad advance, fill the book with the next-best names
        # rather than leaving the regime exposure uninvested.
        if breadth >= 0.7 and gross >= 0.7:
            for sym in ranked:
                if len(candidates) >= MAX_POSITIONS:
                    break
                st = states[sym]
                if sym in candidates or seq <= st.cooldown_until:
                    continue
                if st.score > 0.0 and st.vol <= 0.035:
                    candidates.append(sym)
        if not candidates:
            for st in states.values():
                st.candidate_streak = 0
            return {}

        cap = min(WEIGHT_CAP, self.max_weight - 0.01)
        raw = {}
        for sym in candidates:
            st = states[sym]
            raw[sym] = (max(st.score - 0.04, 0.01) ** 1.3) / (1.0 + 18.0 * st.vol)
        total_raw = sum(raw.values())
        weights = {s: gross * raw[s] / total_raw for s in candidates}
        # Cap each weight and redistribute the excess to uncapped names.
        for _ in range(len(candidates)):
            excess = sum(max(0.0, w - cap) for w in weights.values())
            if excess <= 1e-9:
                break
            uncapped = [s for s in candidates if weights[s] < cap - 1e-9]
            for s in candidates:
                weights[s] = min(weights[s], cap)
            if not uncapped:
                break
            share = excess / len(uncapped)
            for s in uncapped:
                weights[s] += share
        weights = {s: min(w, cap) for s, w in weights.items() if w >= 0.045}

        # Stage entries: a name must keep confirming for a few bars
        # before it reaches full size, which also spreads fill timing.
        for sym, st in states.items():
            if sym in weights:
                st.candidate_streak += 1
                ramp = min(1.0, 0.80 + 0.20 * (st.candidate_streak - 1))
                weights[sym] *= ramp
            else:
                st.candidate_streak = 0
        return weights

    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        for bar in msg.get("bars", []):
            st = self.symbols.get(bar.get("symbol"))
            if st is not None:
                st.add_bar(bar)
        for fill in msg.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1
        if seq < self.warmup:
            return {"type": "reply", "seq": seq, "orders": []}

        account = msg.get("account", {})
        cash = int(account.get("cash_quote_units", "0"))
        equity = int(account.get("equity_quote_units", "0"))
        if equity <= 0:
            return {"type": "reply", "seq": seq, "orders": []}
        held_qty = {}
        for pos in account.get("positions", []):
            qty = int(pos.get("qty", "0"))
            if qty > 0:
                held_qty[pos["symbol"]] = qty

        scored_bar = seq - self.warmup
        # Review the book every few bars; stops below still run on
        # every bar. Hourly re-ranking mostly trades noise.
        if seq - self.last_review >= REVIEW_EVERY:
            self.cached_targets = self.target_weights(seq, held=set(held_qty))
            self.last_review = seq
        targets = dict(self.cached_targets)

        # Forced exits override the target book: reversal or trailing
        # stop. A stopped name cools down before it can re-enter.
        for sym, qty in list(held_qty.items()):
            st = self.symbols[sym]
            if not st.closes:
                continue
            close = st.closes[-1]
            st.peak_since_entry = max(st.peak_since_entry, close)
            drawdown = 0.0
            if st.peak_since_entry > 0:
                drawdown = 1.0 - close / st.peak_since_entry
            stop = max(0.07, 7.0 * st.vol)
            reversal = st.score < -0.30 or st.ret6 < -0.05
            trend_break = st.trend < -0.01 and st.ret12 < 0
            if drawdown > stop or reversal or trend_break:
                targets.pop(sym, None)
                self.cached_targets.pop(sym, None)
                st.candidate_streak = 0
                if drawdown > stop:
                    st.cooldown_until = seq + 4
                    st.peak_since_entry = 0.0

        # Asymmetric bands: adds must not be blocked by the same wide
        # band that prevents trimming winners on noise, or a staged
        # entry never reaches its target weight.
        buy_band = BUY_BAND
        trim_band = TRIM_BAND
        if scored_bar >= 36 and self.trades < 8:
            buy_band = 0.02
            trim_band = 0.03
        # Late in a 72-bar window a fresh position has too few bars
        # left to earn back its round-trip cost.
        allow_new = scored_bar <= 66

        sells = []
        buys = []
        for sym in sorted(set(list(held_qty) + list(targets))):
            st = self.symbols[sym]
            if not st.closes:
                continue
            close = st.closes[-1]
            qty = held_qty.get(sym, 0)
            value_units = qty / (10 ** st.qty_scale) * close * 1e6
            current_w = value_units / equity
            target_w = targets.get(sym, 0.0)
            diff = target_w - current_w
            if qty > 0 and target_w <= 0.0:
                sells.append({
                    "side": "sell",
                    "client_id": self.next_id(seq, sym, "sell"),
                    "symbol": sym,
                    "qty": str(qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                st.peak_since_entry = 0.0
            elif qty > 0 and diff < -trim_band:
                sell_qty = int(qty * min(1.0, -diff / current_w)) if current_w > 0 else 0
                if sell_qty > 0:
                    sells.append({
                        "side": "sell",
                        "client_id": self.next_id(seq, sym, "sell"),
                        "symbol": sym,
                        "qty": str(sell_qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
            elif diff > buy_band and (qty > 0 or allow_new):
                notional = int(diff * equity)
                notional = min(notional, int(cash * 0.98))
                if notional >= max(self.min_notional, 50000000):
                    buys.append((diff, {
                        "side": "buy",
                        "client_id": self.next_id(seq, sym, "buy"),
                        "symbol": sym,
                        "notional_quote_units": str(notional),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }))
                    if qty == 0:
                        st.peak_since_entry = close
        buys.sort(key=lambda item: item[0], reverse=True)
        orders = sells + [order for _, order in buys]
        return {"type": "reply", "seq": seq, "orders": orders[: self.max_orders]}


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

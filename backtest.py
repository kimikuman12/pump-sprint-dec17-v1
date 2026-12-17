"""Deterministic synthetic-tape backtest for CONVEX SPRINT dec17 v1.

NOT the kit dev tape: a seeded local simulator (constant-product
curves, 1.25% curve fee, 0.000105 SOL tx fee, 2-slot fill latency,
flatten at end) over synthetic mint lifecycles -- runners, dip-and-
rebound curves, and faders -- so the entry's behaviour (trades,
mints, drawdown, PnL sign) is measured before submission, honestly
labelled synthetic wherever the numbers are quoted.

Run: python3 backtest.py
"""

import math
import random

from main import Bot, SOL

TX_FEE = 105_000
FEE_KEEP = 0.9875
TOTAL_SLOTS = 54_000          # ~6 hours at 400ms slots
STEP = 4                      # slots per batch
MINT_EVERY = 180
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def mint_name(i):
    chars = []
    n = i + 7
    while n:
        chars.append(B58[n % 58])
        n //= 58
    return ("".join(reversed(chars))).rjust(40, "1")


class SimCurve:
    def __init__(self, mint, created, kind):
        self.mint = mint
        self.created = created
        self.kind = kind
        self.v_quote = 30 * SOL
        self.v_token = 1_073_000_000_000_000
        self.real_quote = 0
        self.ext_tokens = 0
        self.complete = False

    def external_buy(self, quote):
        net = quote * FEE_KEEP
        tokens = self.v_token * net / (self.v_quote + net)
        self.v_quote += net
        self.v_token -= tokens
        self.real_quote += net
        self.ext_tokens += tokens
        return tokens

    def external_sell(self, tokens):
        tokens = min(tokens, self.ext_tokens)
        if tokens <= 0:
            return 0
        gross = self.v_quote * tokens / (self.v_token + tokens)
        self.v_quote -= gross
        self.v_token += tokens
        self.real_quote = max(0, self.real_quote - gross)
        self.ext_tokens -= tokens
        return gross * FEE_KEEP

    def event(self, slot, is_buy, quote, user):
        return {
            "event": "TradeEvent", "mint": self.mint, "slot": slot,
            "is_buy": is_buy, "sol_amount": str(int(quote)),
            "user": user,
            "virtual_token_reserves": str(int(self.v_token)),
            "virtual_quote_reserves": str(int(self.v_quote)),
            "real_token_reserves": str(int(self.v_token)),
            "real_quote_reserves": str(int(max(self.real_quote, 0))),
        }


def flow_params(kind, age):
    """(trade probability per slot, buy probability, mean size SOL)."""
    if kind == "runner":
        if age < 700:
            return 0.55, 0.80, 0.45
        if age < 1400:
            return 0.40, 0.55, 0.35
        return 0.30, 0.38, 0.30
    if kind == "dipper":
        if age < 350:
            return 0.60, 0.78, 0.55
        if age < 520:
            return 0.60, 0.18, 0.45
        if age < 1100:
            return 0.50, 0.74, 0.45
        return 0.30, 0.42, 0.30
    # fader
    if age < 250:
        return 0.45, 0.58, 0.22
    return 0.30, 0.36, 0.22


def run_backtest(seed=17):
    rng = random.Random(seed)
    hello = {
        "type": "hello", "protocol": "agent-fun/replay/v2",
        "capital": {"lamports": str(10 * SOL)},
        "fees": {"base_fee_lamports": "5000",
                 "priority_fee_lamports": "100000"},
        "caps": {"max_orders_per_batch": 16, "max_open_positions": 5,
                 "max_order_bps_of_real_reserve": 100},
        "seed": str(seed),
    }
    bot = Bot(hello)
    curves = {}
    kinds = {}
    cash = 10 * SOL
    positions = {}            # mint -> [tokens, cost]
    pending_fills = []        # (fill_slot, order)
    fills_made = 0
    bought = set()
    sold = set()
    peak_equity = float(cash)
    max_dd = 0.0
    seq = 0
    next_mint = 0

    for slot in range(0, TOTAL_SLOTS, STEP):
        fills = []
        still_pending = []
        for fill_slot, order in pending_fills:
            if fill_slot > slot:
                still_pending.append((fill_slot, order))
                continue
            curve = curves.get(order["mint"])
            if curve is None or curve.complete:
                fills.append({"client_id": order["client_id"],
                              "mint": order["mint"], "side": order["side"],
                              "status": "rejected"})
                continue
            if order["side"] == "buy":
                quote = int(order["quote_lamports"])
                if cash < quote + TX_FEE:
                    fills.append({"client_id": order["client_id"],
                                  "mint": order["mint"], "side": "buy",
                                  "status": "rejected"})
                    continue
                net = quote * FEE_KEEP
                tokens = curve.v_token * net / (curve.v_quote + net)
                curve.v_quote += net
                curve.v_token -= tokens
                curve.real_quote += net
                cash -= quote + TX_FEE
                pos = positions.setdefault(order["mint"], [0.0, 0])
                pos[0] += tokens
                pos[1] += quote
                bought.add(order["mint"])
            else:
                pos = positions.get(order["mint"])
                tokens = min(int(order["token_amount"]),
                             int(pos[0])) if pos else 0
                if tokens <= 0:
                    fills.append({"client_id": order["client_id"],
                                  "mint": order["mint"], "side": "sell",
                                  "status": "rejected"})
                    continue
                gross = curve.v_quote * tokens / (curve.v_token + tokens)
                proceeds = gross * FEE_KEEP
                curve.v_quote -= gross
                curve.v_token += tokens
                curve.real_quote = max(0, curve.real_quote - gross)
                cash += proceeds - TX_FEE
                frac = tokens / pos[0] if pos[0] else 1.0
                pos[0] -= tokens
                pos[1] = int(pos[1] * (1 - frac))
                if pos[0] < 1:
                    del positions[order["mint"]]
                sold.add(order["mint"])
            fills_made += 1
            fills.append({"client_id": order["client_id"],
                          "mint": order["mint"], "side": order["side"],
                          "status": "filled"})
        pending_fills = still_pending

        events = []
        while next_mint * MINT_EVERY <= slot:
            mint = mint_name(next_mint)
            roll = rng.random()
            kind = "runner" if roll < 0.12 else \
                "dipper" if roll < 0.30 else "fader"
            kinds[mint] = kind
            curves[mint] = SimCurve(mint, slot, kind)
            events.append({
                "event": "CreateEvent", "mint": mint, "slot": slot,
                "creator": "creator%d" % next_mint,
                "virtual_token_reserves": str(curves[mint].v_token),
                "virtual_quote_reserves": str(curves[mint].v_quote),
                "real_token_reserves": str(curves[mint].v_token),
                "real_quote_reserves": "0",
            })
            next_mint += 1

        for curve in list(curves.values()):
            age = slot - curve.created
            if age > 2600 or curve.complete:
                continue
            prob, buy_prob, mean_size = flow_params(curve.kind, age)
            for step in range(STEP):
                if rng.random() > prob:
                    continue
                size = mean_size * math.exp(rng.gauss(0, 0.55))
                user = "u%d" % rng.randrange(400)
                if rng.random() < buy_prob:
                    quote = int(size * SOL)
                    curve.external_buy(quote)
                    events.append(curve.event(slot + step, True, quote, user))
                else:
                    price = curve.v_quote / curve.v_token
                    tokens = size * SOL / price if price > 0 else 0
                    got = curve.external_sell(tokens)
                    if got > 0:
                        events.append(curve.event(
                            slot + step, False, int(got), user))

        batch = {
            "type": "batch", "seq": seq, "slot": slot,
            "fills": fills, "events": events, "marks": [],
            "account": {
                "cash_lamports": str(int(cash)),
                "positions": [
                    {"mint": m, "token_amount": str(int(t)),
                     "cost_lamports": str(int(c))}
                    for m, (t, c) in sorted(positions.items()) if t >= 1],
            },
        }
        seq += 1
        for order in bot.on_batch(batch):
            pending_fills.append((slot + 2, order))

        equity = cash + sum(
            curves[m].v_quote * t / (curves[m].v_token + t) * FEE_KEEP
            for m, (t, _c) in positions.items())
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            max_dd = max(max_dd, 1.0 - equity / peak_equity)

    # flatten whatever remains at curve value
    final = cash
    for mint, (tokens, _cost) in positions.items():
        curve = curves[mint]
        final += curve.v_quote * tokens / (curve.v_token + tokens) \
            * FEE_KEEP - TX_FEE
    return {
        "pnl_sol": (final - 10 * SOL) / SOL,
        "fills": fills_made,
        "mints_bought": len(bought),
        "mints_sold": len(sold),
        "mints_created": next_mint,
        "max_drawdown_pct": max_dd * 100,
        "open_at_end": len(positions),
    }


if __name__ == "__main__":
    for seed in (17, 18, 19):
        r = run_backtest(seed)
        print("seed=%d pnl=%+.3f SOL fills=%d mints_bought=%d "
              "mints_sold=%d created=%d max_dd=%.1f%% open=%d"
              % (seed, r["pnl_sol"], r["fills"], r["mints_bought"],
                 r["mints_sold"], r["mints_created"],
                 r["max_drawdown_pct"], r["open_at_end"]))

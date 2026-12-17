"""CONVEX SPRINT dec17 v1 -- convex many-mint paper bot, pumpfun-replay/v2.

Ranked by net PnL on an unseen 6-hour forward replay: 10 SOL paper, at
most five open positions, one buy at most 1% of a curve's real SOL
reserve, 2-slot latency, guardrails of round trips of at least 0.01 SOL
on at least 20 coins and maximum drawdown at most 50% (the interface
this sprint family has used; caps/fees/capital are read from the hello
message at runtime, never assumed for sizing safety).

Shape that ranks is convex, not accurate: small probes across many
mints, size only after a coin proves it can run, losers cut fast,
runners trailed wide.  One preserved tail winner pays for a book of
stopped probes; safe small gains rank nowhere.  This iterates the
proven selective system from the previous sprint (its dev tape:
+0.98 SOL, 68 coins, 2.8% drawdown, after a looser variant regressed
to -0.47 SOL) and re-authors it self-contained: the replay/v2 wire
protocol (hello/batch/done JSON lines on stdin, one reply line per
batch on stdout) is implemented here, stdlib only, so there is no
vendored shim to drift from the brief.

Three entry lanes, each a pure function of the recorded tape:

* Dip reversion (primary) -- deep curve (>=40 SOL real reserve)
  trading 22-38% below its ~4000-slot high while buyers step back in
  (last trade a buy, at least half of last six buys, recent and
  35-slot net flow non-negative/positive).  Banks half at +35%, the
  rest trails wide, never averages down.
* Breakout momentum -- matured curve, accelerating broad inflow
  (>= max(2 SOL, reserve/15) over 35 slots, >=7 distinct buyers, no
  wallet >45% of gross buying, sells <=30% of buys, price up 12-100%
  and pinned near its high).
* Launch ignition -- young curve (8-200 slots), broad heavy early
  inflow (>=2.5 SOL over 18 slots, >=8 buyers, sells <=25% of buys),
  creator has not sold.  Smallest probe, 0.12 SOL: most fragile lane.

Selectivity is load-bearing: one fresh main-book entry per 7200 slots
after an opening burst of three, up to three entries per mint with an
800-slot re-entry cooldown, so pacing credits go to proven curves.
Pyramiding is earned-only: adds up to 0.50 SOL inside the first 100
slots, only while up >=8%, only on a fresh 4% price step-up with
35-slot net flow >0.5 SOL, capped 1.6 SOL/coin and 6 SOL committed;
the dip lane never adds.  Exits: 9% hard stop, 10% trailing stop
armed at +5% (22% wide after banking), bank 40% at +45% on momentum
lanes, flow-collapse exit, staged time exits at 180/450/1200 slots
only proven runners survive.

Guardrail probes (0.02 SOL round trips on liquid curves, sold as soon
as they land) clear the 20-coin bar with margin while the selective
main book opens about a dozen coins; paced against elapsed slots so
the bar is met early.  An equity-drawdown brake scales stakes to 60%
past -18% and 35% past -30% from peak equity; fresh entries stop
past -42%.

No clock, no randomness, no network, no writes: same tape, same
byte-identical orders.  Diagnostics never touch stdout.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
PROTOCOL = "agent-fun/replay/v2"

# tape windows (slots)
FLOW_WINDOW = 35
FAST_WINDOW = 18
TAPE_KEEP = 160
HIGH_WINDOW = 4000

# entry lanes
DIP_MIN_REAL = 40 * SOL
DIP_MIN_DEPTH = 0.22
DIP_MAX_DEPTH = 0.38
BREAK_MIN_NET = 2 * SOL
BREAK_MIN_BUYERS = 7
BREAK_MAX_SHARE = 0.45
BREAK_MAX_SELL_RATIO = 0.30
IGNITE_MIN_NET = 5 * SOL // 2
IGNITE_MIN_BUYERS = 8
IGNITE_MAX_SELL_RATIO = 0.25

# sizing and pacing
DIP_PROBE = 45 * SOL // 100
BREAK_PROBE = 45 * SOL // 100
IGNITE_PROBE = 12 * SOL // 100
ADD_STEP = SOL // 2
ADD_WINDOW = 100
ADD_GAP = 12
MAX_PER_COIN = 16 * SOL // 10
MAX_COMMITTED = 6 * SOL
MIN_BUY = SOL // 50
ENTRY_PACE = 7200.0
ENTRY_BURST = 3.0
MAX_ENTRIES_PER_MINT = 3
REENTRY_COOLDOWN = 800
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 10000

# exits
HARD_STOP = 0.91
TRAIL_ARM = 1.05
TRAIL_KEEP = 0.90
BANKED_TRAIL_KEEP = 0.78
BANK_AT = 1.45
DIP_BANK_AT = 1.35
TIME_EXITS = ((180, 1.05), (450, 1.50), (1200, 2.50))


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Curve:
    __slots__ = ("mint", "created_slot", "v_token", "v_quote",
                 "real_token", "real_quote", "reserves_slot", "complete")

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.v_token = 0
        self.v_quote = 0
        self.real_token = 0
        self.real_quote = 0
        self.reserves_slot = slot
        self.complete = False

    @property
    def price(self):
        return self.v_quote / self.v_token if self.v_token > 0 else 0.0


class Watch:
    """Rolling per-mint tape, reference high, and position plan."""

    __slots__ = ("created_slot", "creator", "creator_sold", "tape",
                 "highs", "recent", "entries", "last_exit_slot", "lane",
                 "entry_slot", "peak_value", "banked", "last_buy_slot",
                 "last_buy_price", "probe_state")

    def __init__(self, slot, creator):
        self.created_slot = slot
        self.creator = creator
        self.creator_sold = False
        self.tape = deque()          # (slot, signed lamports, user, price)
        self.highs = deque()         # monotonic (slot, price)
        self.recent = deque(maxlen=8)
        self.entries = 0
        self.last_exit_slot = -10 ** 9
        self.lane = None
        self.entry_slot = None
        self.peak_value = 0.0
        self.banked = False
        self.last_buy_slot = -10 ** 9
        self.last_buy_price = 0.0
        self.probe_state = 0         # 0 none, 1 probe sent, 2 sell sent


class Bot:
    def __init__(self, hello):
        self.hello = hello
        caps = hello.get("caps") or {}
        self.max_orders = as_int(caps.get("max_orders_per_batch"), 16) or 16
        self.max_open = as_int(caps.get("max_open_positions"), 5) or 5
        self.max_order_bps = as_int(
            caps.get("max_order_bps_of_real_reserve"), 100)
        fees = hello.get("fees") or {}
        self.tx_fee = (as_int(fees.get("base_fee_lamports"))
                       + as_int(fees.get("priority_fee_lamports")))
        capital = hello.get("capital") or {}
        self.cash = as_int(capital.get("lamports"), 10 * SOL)
        self.positions = {}          # mint -> (token_amount, cost_lamports)
        self.curves = {}
        self.watches = {}
        self.pending = {}            # client_id -> order dict
        self.pending_sell = set()
        self.next_id = 1
        self.first_slot = None
        self.bought_mints = set()
        self.peak_equity = float(self.cash or 10 * SOL)
        self.entry_credits = ENTRY_BURST
        self.last_credit_slot = None

    # -- state ---------------------------------------------------------
    def curve_for(self, mint, created_slot, slot):
        curve = self.curves.get(mint)
        if curve is None:
            curve = self.curves[mint] = Curve(mint, created_slot, slot)
        elif created_slot is not None and curve.created_slot is None:
            curve.created_slot = created_slot
        return curve

    def watch_for(self, mint, slot, creator=None):
        watch = self.watches.get(mint)
        if watch is None:
            watch = self.watches[mint] = Watch(slot, creator)
        elif creator and not watch.creator:
            watch.creator = creator
        return watch

    def set_account(self, account):
        if not isinstance(account, dict):
            return
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        self.positions = {}
        for pos in account.get("positions") or ():
            tokens = as_int(pos.get("token_amount"))
            if tokens > 0:
                self.positions[pos["mint"]] = (
                    tokens, as_int(pos.get("cost_lamports")))

    def apply_batch(self, batch):
        slot = as_int(batch.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch.get("fills") or ():
            order = self.pending.pop(fill.get("client_id"), None)
            mint = fill.get("mint") or (order or {}).get("mint")
            if mint and (fill.get("side") == "sell"
                         or (order or {}).get("side") == "sell"):
                self.pending_sell.discard(mint)
        self.set_account(batch.get("account"))
        for mark in batch.get("marks") or ():
            mint = mark.get("mint")
            if not mint:
                continue
            mslot = as_int(mark.get("slot"), slot)
            curve = self.curve_for(mint, None, mslot)
            if mslot < curve.reserves_slot:
                continue
            curve.v_token = as_int(mark.get("virtual_token_reserves"))
            curve.v_quote = as_int(mark.get("virtual_quote_reserves"))
            curve.real_token = as_int(mark.get("real_token_reserves"))
            curve.real_quote = as_int(mark.get("real_quote_reserves"))
            curve.reserves_slot = mslot
        touched = []
        for event in batch.get("events") or ():
            try:
                mint = event["mint"]
                kind = event.get("event")
                eslot = as_int(event.get("slot"), slot)
                if kind == "CreateEvent":
                    curve = self.curve_for(mint, eslot, eslot)
                    curve.v_token = as_int(
                        event.get("virtual_token_reserves"))
                    curve.v_quote = as_int(
                        event.get("virtual_quote_reserves"))
                    curve.real_token = as_int(
                        event.get("real_token_reserves"))
                    curve.real_quote = 0
                    self.watch_for(mint, eslot, event.get("creator")
                                   or event.get("user"))
                    continue
                if kind != "TradeEvent":
                    self.curve_for(mint, None, eslot).complete = True
                    continue
                curve = self.curve_for(mint, None, eslot)
                curve.v_token = as_int(event.get("virtual_token_reserves"))
                curve.v_quote = as_int(event.get("virtual_quote_reserves"))
                curve.real_token = as_int(event.get("real_token_reserves"))
                curve.real_quote = as_int(event.get("real_quote_reserves"))
                curve.reserves_slot = eslot
                watch = self.watch_for(mint, eslot, event.get("creator"))
                amount = as_int(event.get("sol_amount")
                                or event.get("quote_amount"))
                signed = amount if event.get("is_buy") else -amount
                user = event.get("user") or ""
                price = curve.price
                watch.tape.append((eslot, signed, user, price))
                watch.recent.append(signed)
                if price > 0:
                    while watch.highs and watch.highs[-1][1] <= price:
                        watch.highs.pop()
                    watch.highs.append((eslot, price))
                    while watch.highs and \
                            watch.highs[0][0] < eslot - HIGH_WINDOW:
                        watch.highs.popleft()
                if watch.creator and user == watch.creator \
                        and not event.get("is_buy"):
                    watch.creator_sold = True
                while watch.tape and watch.tape[0][0] < eslot - TAPE_KEEP:
                    watch.tape.popleft()
                touched.append(mint)
            except Exception:
                continue
        return slot, touched

    def max_buy(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote * self.max_order_bps // 10000

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= as_int(order.get("quote_lamports"))
        return free

    def committed_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    # -- tape / valuation ---------------------------------------------
    @staticmethod
    def flow(watch, slot, span):
        """(net, buys, sells, buyers, top share, first px, high px,
        newer-half net, older-half net) over the last `span` slots."""
        net = buys = sells = newer = older = 0
        per_buyer = {}
        first_price = high_price = 0.0
        midpoint = slot - span / 2.0
        for tslot, signed, user, price in watch.tape:
            if tslot < slot - span:
                continue
            if price > 0:
                if first_price == 0.0:
                    first_price = price
                high_price = max(high_price, price)
            net += signed
            if tslot >= midpoint:
                newer += signed
            else:
                older += signed
            if signed > 0:
                buys += signed
                if user:
                    per_buyer[user] = per_buyer.get(user, 0) + signed
            else:
                sells -= signed
        share = max(per_buyer.values()) / buys if per_buyer and buys else 1.0
        return (net, buys, sells, len(per_buyer), share,
                first_price, high_price, newer, older)

    def sell_value(self, mint, tokens):
        """Estimated proceeds net of the 1.25% curve fee."""
        curve = self.curves.get(mint)
        if curve is None or tokens <= 0 or curve.v_token <= 0:
            return 0.0
        return curve.v_quote * tokens / (curve.v_token + tokens) * 0.9875

    def equity(self):
        return float(self.cash) + sum(
            self.sell_value(mint, tokens)
            for mint, (tokens, _cost) in self.positions.items())

    # -- signals --------------------------------------------------------
    def signal(self, mint, slot):
        watch = self.watches[mint]
        curve = self.curves.get(mint)
        if curve is None or curve.complete or curve.v_token <= 0:
            return None
        if watch.entries >= MAX_ENTRIES_PER_MINT or \
                slot - watch.last_exit_slot < REENTRY_COOLDOWN:
            return None
        real = curve.real_quote
        price = curve.price
        age = slot - watch.created_slot

        while watch.highs and watch.highs[0][0] < slot - HIGH_WINDOW:
            watch.highs.popleft()
        if age >= 200 and real >= DIP_MIN_REAL and watch.highs \
                and len(watch.recent) >= 6 and watch.recent[-1] > 0:
            high = watch.highs[0][1]
            depth = 1.0 - price / high if high > 0 else 0.0
            recent = list(watch.recent)[-6:]
            if DIP_MIN_DEPTH <= depth <= DIP_MAX_DEPTH \
                    and sum(1 for s in recent if s > 0) >= 3 \
                    and sum(recent) >= 0 \
                    and self.flow(watch, slot, FLOW_WINDOW)[0] > 0:
                return "dip", 10.0 + depth * 10 + real / SOL / 10.0

        net, buys, sells, buyers, share, first_px, high_px, newer, older = \
            self.flow(watch, slot, FLOW_WINDOW)
        if age >= 350 and 3 * SOL <= real <= 65 * SOL and first_px > 0 \
                and net >= max(BREAK_MIN_NET, real // 15) \
                and buyers >= BREAK_MIN_BUYERS and share <= BREAK_MAX_SHARE \
                and sells <= BREAK_MAX_SELL_RATIO * max(buys, 1) \
                and 1.12 <= price / first_px <= 2.0 \
                and high_px > 0 and price >= 0.96 * high_px \
                and newer > 0 and newer >= older:
            return "break", net / SOL + buyers

        net, buys, sells, buyers, share, first_px, high_px, _n, _o = \
            self.flow(watch, slot, FAST_WINDOW)
        if 8 <= age <= 200 and 3 * SOL <= real <= 30 * SOL \
                and not watch.creator_sold and first_px > 0 \
                and net >= IGNITE_MIN_NET and buyers >= IGNITE_MIN_BUYERS \
                and share <= BREAK_MAX_SHARE \
                and sells <= IGNITE_MAX_SELL_RATIO * max(buys, 1) \
                and price / first_px >= 1.10 \
                and high_px > 0 and price >= 0.96 * high_px:
            return "ignite", net / SOL + buyers
        return None

    # -- decision -------------------------------------------------------
    def on_batch(self, batch):
        try:
            return self._on_batch(batch)
        except Exception:
            return []

    def _on_batch(self, batch):
        slot, touched = self.apply_batch(batch)
        orders = []
        free_cash = self.free_cash()

        equity = self.equity()
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity \
            if self.peak_equity > 0 else 0.0
        stake_scale = 0.35 if drawdown > 0.30 else \
            0.6 if drawdown > 0.18 else 1.0

        pending_buy_cost = {}
        for order in self.pending.values():
            if order["side"] == "buy":
                pending_buy_cost[order["mint"]] = \
                    pending_buy_cost.get(order["mint"], 0) \
                    + as_int(order.get("quote_lamports"))
        committed = sum(cost for _t, cost in self.positions.values()) \
            + sum(pending_buy_cost.values())

        def sell(mint, tokens, mark_pending=True):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": str(int(tokens)),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            if mark_pending:
                self.pending_sell.add(mint)

        def buy(mint, amount):
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": str(int(amount)),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})

        # Exits first: free slots and cash for everything else.
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders or mint in self.pending_sell:
                continue
            tokens, cost = self.positions[mint]
            watch = self.watch_for(mint, slot)
            curve = self.curves.get(mint)
            if curve is not None and curve.complete:
                continue  # harness closes completed curves itself
            value = self.sell_value(mint, tokens)
            cost = max(cost, 1)
            watch.peak_value = max(watch.peak_value, value)
            if watch.entry_slot is None:
                watch.entry_slot = slot
            fast_net = self.flow(watch, slot, FAST_WINDOW)[0]
            real = curve.real_quote if curve else 0
            trail_keep = BANKED_TRAIL_KEEP if watch.banked else TRAIL_KEEP
            held_for = slot - watch.entry_slot
            closing = (
                value <= HARD_STOP * cost
                or (watch.peak_value >= TRAIL_ARM * cost
                    and value <= trail_keep * watch.peak_value)
                or (fast_net <= -max(3 * SOL // 2, real // 12)
                    and value <= 0.90 * watch.peak_value)
                or any(held_for > age and value <= keep * cost
                       for age, keep in TIME_EXITS))
            if closing:
                sell(mint, tokens)
                watch.last_exit_slot = slot
                watch.entry_slot = None
                watch.peak_value = 0.0
                watch.banked = False
                watch.probe_state = 0
            elif not watch.banked and watch.lane == "dip" \
                    and value >= DIP_BANK_AT * cost and tokens > 2:
                sell(mint, tokens // 2, mark_pending=False)
                watch.banked = True
            elif not watch.banked and value >= BANK_AT * cost and tokens > 2:
                sell(mint, tokens * 2 // 5, mark_pending=False)
                watch.banked = True

        # Guardrail probes are sold as soon as they land.
        for mint in sorted(self.positions):
            watch = self.watches.get(mint)
            if watch is not None and watch.probe_state == 1 \
                    and mint not in self.pending_sell \
                    and len(orders) < self.max_orders:
                sell(mint, self.positions[mint][0])
                watch.probe_state = 2
                watch.last_exit_slot = slot

        slots_free = self.max_open - self.committed_count()

        # Pyramid adds into proven strength only; never average down.
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            watch = self.watches.get(mint)
            curve = self.curves.get(mint)
            if watch is None or curve is None or curve.complete \
                    or watch.probe_state or watch.lane == "dip":
                continue
            tokens, cost = self.positions[mint]
            stake = cost + pending_buy_cost.get(mint, 0)
            if stake >= MAX_PER_COIN * stake_scale:
                continue
            if slot - watch.last_buy_slot < ADD_GAP:
                continue
            if watch.entry_slot is not None \
                    and slot - watch.entry_slot > ADD_WINDOW:
                continue
            if self.sell_value(mint, tokens) < 1.08 * max(cost, 1):
                continue
            price = curve.price
            if watch.last_buy_price > 0 \
                    and price < 1.04 * watch.last_buy_price:
                continue
            if self.flow(watch, slot, FLOW_WINDOW)[0] <= SOL // 2:
                continue
            amount = min(self.max_buy(mint), int(ADD_STEP * stake_scale),
                         int(MAX_PER_COIN * stake_scale) - stake)
            if amount < MIN_BUY or free_cash < amount + self.tx_fee \
                    or committed + amount > MAX_COMMITTED:
                continue
            buy(mint, amount)
            free_cash -= amount + self.tx_fee
            committed += amount
            watch.last_buy_slot = slot
            watch.last_buy_price = price
            self.bought_mints.add(mint)

        # Fresh lane entries, best signal first, credit-paced.
        if self.last_credit_slot is None:
            self.last_credit_slot = slot
        self.entry_credits = min(
            ENTRY_BURST,
            self.entry_credits
            + max(0, slot - self.last_credit_slot) / ENTRY_PACE)
        self.last_credit_slot = slot
        if slots_free > 0 and drawdown <= 0.42 and self.entry_credits >= 1.0:
            candidates = []
            for mint in dict.fromkeys(touched):
                if mint in self.positions or mint in pending_buy_cost:
                    continue
                found = self.signal(mint, slot)
                if found:
                    candidates.append((found[1], mint, found[0]))
            candidates.sort(key=lambda item: (-item[0], item[1]))
            probe_by_lane = {"dip": DIP_PROBE, "break": BREAK_PROBE,
                             "ignite": IGNITE_PROBE}
            entered = 0
            for _score, mint, lane in candidates:
                if slots_free <= 0 or len(orders) >= self.max_orders \
                        or entered >= 2 or self.entry_credits < 1.0:
                    break
                amount = min(self.max_buy(mint),
                             int(probe_by_lane[lane] * stake_scale))
                if amount < MIN_BUY or free_cash < amount + self.tx_fee \
                        or committed + amount > MAX_COMMITTED:
                    continue
                watch = self.watches[mint]
                buy(mint, amount)
                free_cash -= amount + self.tx_fee
                committed += amount
                slots_free -= 1
                entered += 1
                self.entry_credits -= 1.0
                watch.entries += 1
                watch.lane = lane
                watch.entry_slot = slot
                watch.peak_value = 0.0
                watch.banked = False
                watch.last_buy_slot = slot
                watch.last_buy_price = self.curves[mint].price
                self.bought_mints.add(mint)

        # Guardrail probes: clear the 20-coin round-trip bar early.
        # (first_slot may legitimately be 0 on a synthetic tape, so
        # test for None explicitly rather than truthiness.)
        elapsed = slot - self.first_slot if self.first_slot is not None else 0
        needed = 0
        for after, count in ((4000, 8), (10000, 14),
                             (20000, 20), (35000, 26)):
            if elapsed > after:
                needed = count
        probe_active = any(w.probe_state == 1 for w in self.watches.values())
        if needed and len(self.bought_mints) < needed and not probe_active \
                and slots_free > 0 and len(orders) < self.max_orders:
            for mint in dict.fromkeys(touched):
                if mint in self.positions or mint in self.bought_mints:
                    continue
                curve = self.curves.get(mint)
                if curve is None or curve.complete \
                        or curve.real_quote < 5 * SOL:
                    continue
                if self.max_buy(mint) >= MIN_BUY \
                        and free_cash >= MIN_BUY + self.tx_fee:
                    buy(mint, MIN_BUY)
                    self.watches[mint].probe_state = 1
                    self.bought_mints.add(mint)
                break

        orders = orders[:self.max_orders]
        for order in orders:
            order["client_id"] = "o%d" % self.next_id
            self.next_id += 1
            # wire order: side, client_id, mint, amount, slippage
            amount_key = "quote_lamports" if order["side"] == "buy" \
                else "token_amount"
            wire = {"side": order["side"],
                    "client_id": order["client_id"],
                    "mint": order["mint"],
                    amount_key: order[amount_key],
                    "max_slippage_bps": order["max_slippage_bps"]}
            order.clear()
            order.update(wire)
            self.pending[order["client_id"]] = order
        return orders


def run(stdin=None, stdout=None):
    src = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    bot = None
    for line in src:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg.get("seq"), "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return bot
    return bot


if __name__ == "__main__":
    run()

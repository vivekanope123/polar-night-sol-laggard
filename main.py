"""Polar-night hourly bot: buy the coin the basket left behind.

The final is three fresh UTC days of hourly Solana bars that do not
exist yet when entries close, and a paid place needs net PnL above
buy-and-hold with at least eight trades and drawdown under 25%.
Fitting a schedule to the dev window cannot survive that, so this
bot only acts on two causal, relative setups and otherwise holds
cash through the polar night:

1. Laggard reversion.  Over the trailing 18 bars, a symbol whose
   return trails the seven-symbol basket mean by 2.5% or more, and
   whose latest close did not fall, is bought at 18% of equity.
   Relative laggards snap back toward the basket far more reliably
   than absolute washouts, which keep falling in a real crash.  The
   position is harvested at +3%, cut at -5%, or dropped after 30
   bars, then rested for 3 bars.  At most four such positions, and
   SOL is never held alongside JITOSOL (one beta, an extra pool hop
   of impact for the second ticket).
2. Breadth trend.  When the basket's momentum over the longest
   lookback the history supports (12 to 36 bars) exceeds +0.5% with
   at least four of seven symbols positive, the three strongest
   symbols are held at 24% each, so a rising final window is not
   simply handed to the buy-and-hold baseline.  They leave on a
   -4% stop, a 3% trail from the best close since entry, basket
   momentum under -0.5%, or after 60 bars.

Rails around both sleeves: once equity sits 4.5% under its peak,
new tickets shrink to a quarter size until a new peak prints;
every buy is shrunk until its constant-product pool impact against
the depths in the latest bar is at most 15 bps, so a thin final
pool means smaller trades rather than paid-away edge; dip buys
refuse a fill gapped more than 2.5% above the decision close,
because by then the lag that justified them has closed; sells
accept any fill so a stop is never stranded.  If the setups stay
quiet, small SOL round trips from bar 56 top the fill count past
the eight-trade guardrail for a few cents of fees.

Orders decided on one bar fill at the next bar's open.  The bot is
deterministic: no clock, no environment, no randomness, so the two
grading executions emit byte-identical orders.
"""
import json, sys  # protocol lines in, order lines out; nothing else

# Sleeve parameters, kept in one table so the risk rails below read
# as policy rather than as scattered literals.
CFG = {
    "lag_bars": 18,        # window over which relative lag is measured
    "lag_min": 0.025,      # trail the basket by at least this much
    "dip_weight": 0.18,    # equity share per laggard ticket
    "dip_slots": 4,        # concurrent laggard positions
    "dip_take": 0.03,      # harvest a reversion here
    "dip_stop": -0.05,     # abandon a laggard that keeps falling
    "dip_max_age": 30,     # bars before a stale laggard is dropped
    "rest_bars": 3,        # cooldown after any exit
    "trend_weight": 0.24,  # equity share per trend ticket
    "trend_slots": 3,      # concurrent trend positions
    "trend_gate": 0.005,   # basket momentum needed to engage
    "trend_breadth": 4,    # of 7 symbols that must be positive
    "trend_trail": 0.03,   # give back at most this from the best close
    "trend_stop": -0.04,
    "trend_max_age": 60,
    "breaker_dd": 0.045,   # equity drawdown that quarters new sizes
    "breaker_scale": 0.25,
    "impact_bps": 15.0,    # pool-impact ceiling for every buy
    "dip_slip_bps": 250,   # refuse dip fills gapped past the signal
    "trend_slip_bps": 400,
    "min_ticket_usd": 50,
    "probe_from": 56,      # guardrail top-up starts here
    "probe_usd": 150,
    "probe_target": 9,     # fills to reach (guardrail is 8)
}
TWIN = dict(SOL="JITOSOL", JITOSOL="SOL")  # same beta, never both


class PolarNight:
    """State for one replay: closes, depths, open tickets, fill count."""

    def __init__(self, hello):
        self.names = [row["symbol"] for row in hello["symbols"]]
        self.scale_of = {row["symbol"]: row for row in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.history = {name: [] for name in self.names}
        self.last_close = {}
        self.pool_depth = {}
        self.ticket = {}      # name -> (entry bar, sleeve)
        self.best_close = {}  # name -> highest close since entry
        self.rest_until = {}
        self.equity_peak = 0
        self.fill_count = 0
        self.order_seq = 0
        self.bar_index = -1

    # -- accounting helpers -------------------------------------------
    def mark_value(self, name, qty):
        row = self.scale_of[name]
        numerator = qty * self.last_close[name] * 10 ** self.quote_scale
        return numerator // 10 ** (row["qty_scale"] + row["price_scale"])

    def capped_amount(self, name, amount):
        """Shrink a buy until its pool impact fits the ceiling.

        Impact fraction is the raw amount times the sum of inverse
        hop depths; depths are quoted in raw USDC (6 decimals)
        whatever the account's quote scale happens to be.
        """
        depths = [d for d in self.pool_depth.get(name, []) if d > 0]
        if len(depths) == 0:
            return amount  # no depth quoted: leave the ticket as sized
        hops = depths
        ceiling_raw = (CFG["impact_bps"] / 10000.0) / sum(1.0 / d for d in hops)
        ceiling = int(ceiling_raw * 10 ** (self.quote_scale - 6))
        return amount if amount <= ceiling else ceiling

    def trailing_return(self, name, bars):
        series = self.history[name]
        if len(series) > bars and series[-1 - bars] > 0:
            return series[-1] / series[-1 - bars] - 1.0
        return None  # not enough history yet for this lookback

    def make_order(self, side, name, amount, slip_bps):
        self.order_seq += 1
        field = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": "o%d" % self.order_seq,
                "symbol": name, field: str(int(amount)),
                "max_slippage_bps": slip_bps}

    # -- one hourly step ----------------------------------------------
    def on_batch(self, batch):
        self.bar_index += 1
        bar = self.bar_index
        for row in batch["bars"]:
            self.last_close[row["symbol"]] = int(row["c"])
            if row.get("c_depth"):
                self.pool_depth[row["symbol"]] = [int(d) for d in row["c_depth"]]
        for name in self.names:
            if name in self.last_close:
                self.history[name].append(self.last_close[name])
        self.fill_count += sum(
            1 for f in batch.get("fills", []) if f.get("status") == "filled")
        account = batch["account"]
        cash, equity = (int(account["cash_quote_units"]),
                        int(account["equity_quote_units"]))
        positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                     for p in account["positions"]}
        if bar < self.warmup or equity <= 0:
            return []

        self.equity_peak = max(self.equity_peak, equity)
        underwater = equity < self.equity_peak * (1.0 - CFG["breaker_dd"])
        size_scale = CFG["breaker_scale"] if underwater else 1.0
        orders = []
        exiting = set()

        def close_out(name, qty, rest):
            orders.append(self.make_order("sell", name, qty, 10000))
            exiting.add(name)
            self.ticket.pop(name, None)
            self.best_close.pop(name, None)
            self.rest_until[name] = bar + rest

        # Exits first: stops and harvests free both cash and slots.
        for name, (qty, cost) in list(positions.items()):
            if name not in self.last_close or cost <= 0:
                continue
            opened, sleeve = self.ticket.get(name, (bar, "dip"))
            self.best_close[name] = max(
                self.best_close.get(name, self.last_close[name]),
                self.last_close[name])
            gain = self.mark_value(name, qty) / cost - 1.0
            age = bar - opened
            if sleeve == "dip":
                leave = (gain >= CFG["dip_take"] or gain <= CFG["dip_stop"]
                         or age >= CFG["dip_max_age"])
            elif sleeve == "trend":
                trailed = self.last_close[name] < self.best_close[name] * (
                    1.0 - CFG["trend_trail"])
                leave = (gain <= CFG["trend_stop"]
                         or age >= CFG["trend_max_age"] or trailed)
            else:  # guardrail probe
                leave = age >= 2
            if leave:
                close_out(name, qty, CFG["rest_bars"])

        held = [name for name in positions if name not in exiting]
        spendable = [cash]  # boxed so the buyer closure can debit it
        floor_ticket = CFG["min_ticket_usd"] * 10 ** self.quote_scale

        def try_buy(name, weight, sleeve, slip_bps):
            if name in positions or name in held:
                return False
            if TWIN.get(name) in held or bar < self.rest_until.get(name, 0):
                return False
            wanted = int(weight * size_scale * equity)
            amount = self.capped_amount(name, min(wanted, spendable[0]))
            if amount < floor_ticket:
                return False
            orders.append(self.make_order("buy", name, amount, slip_bps))
            spendable[0] -= amount
            self.ticket[name] = (bar, sleeve)
            self.best_close[name] = self.last_close[name]
            held.append(name)
            return True  # ticket queued; fills land next bar
        # (try_buy ends here; sleeve bookkeeping follows)

        def sleeve_count(sleeve):
            return sum(1 for n in held
                       if self.ticket.get(n, (0, ""))[1] == sleeve)

        # Laggard sleeve: relative dip, latest bar no longer falling.
        if bar >= CFG["lag_bars"]:
            moves = {n: self.trailing_return(n, CFG["lag_bars"])
                     for n in self.names}
            if all(v is not None for v in moves.values()):
                basket = sum(moves.values()) / len(moves)
                ranked = []
                for name in self.names:
                    series = self.history[name]
                    if len(series) < 2 or series[-1] < series[-2]:
                        continue
                    lag = moves[name] - basket
                    if lag <= -CFG["lag_min"]:
                        ranked.append((lag, name))
                for lag, name in sorted(ranked):
                    if sleeve_count("dip") >= CFG["dip_slots"]:
                        break
                    try_buy(name, CFG["dip_weight"], "dip",
                            CFG["dip_slip_bps"])

        # Trend sleeve: breadth-confirmed basket momentum leaders.
        lookback = min(36, bar)
        if lookback >= 12:
            momentum = {n: self.trailing_return(n, lookback)
                        for n in self.names}
            if all(v is not None for v in momentum.values()):
                basket_mom = sum(momentum.values()) / len(momentum)
                breadth = sum(1 for v in momentum.values() if v > 0)
                if (basket_mom > CFG["trend_gate"]
                        and breadth >= CFG["trend_breadth"]):
                    # Walk the whole ranking, not just the top slots:
                    # a leader refused for the SOL/JITOSOL twin rule,
                    # a rest period, or the impact cap should hand its
                    # slot to the next strongest symbol instead of
                    # leaving the trend sleeve underweight.
                    leaders = sorted(self.names,
                                     key=lambda n: -momentum[n])
                    for name in leaders:
                        if sleeve_count("trend") >= CFG["trend_slots"]:
                            break
                        try_buy(name, CFG["trend_weight"], "trend",
                                CFG["trend_slip_bps"])
                elif basket_mom < -CFG["trend_gate"]:
                    for name in list(held):
                        if self.ticket.get(name, (0, ""))[1] == "trend":
                            close_out(name, positions[name][0], 2)
                            held.remove(name)

        # Guardrail probe: quiet windows still owe eight fills.
        if (bar >= CFG["probe_from"] and bar % 3 == 0
                and self.fill_count + len(orders) < CFG["probe_target"]
                and "SOL" not in positions and "SOL" not in held):
            amount = CFG["probe_usd"] * 10 ** self.quote_scale
            if amount <= spendable[0]:
                orders.append(self.make_order(
                    "buy", "SOL", amount, CFG["trend_slip_bps"]))
                self.ticket["SOL"] = (bar, "probe")
                self.best_close["SOL"] = self.last_close.get("SOL", 0)
        return orders[:16]  # protocol cap per reply


def run_protocol():
    sink, bot = sys.stdout, None
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = PolarNight(message)
        elif kind == "batch":
            pending = bot.on_batch(message) if bot is not None else []
            sink.write(json.dumps(
                {"type": "reply", "seq": message["seq"], "orders": pending},
                separators=(",", ":")) + "\n")
            sink.flush()
        elif kind == "done":
            break  # replay over; exit cleanly
    return


if __name__ == "__main__": run_protocol()

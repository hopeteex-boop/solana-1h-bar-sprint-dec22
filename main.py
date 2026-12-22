"""Solana 1H bar paper bot: 12h trend timing, concentrated leaders, vol cap.

Protocol: agent-fun/bars-replay/v1 (hello / batch / done JSON lines on stdin,
one reply line per batch on stdout). Python standard library only, fully
deterministic: no clock, no environment, no randomness. Paper money only.

Strategy, chosen by backtesting on this competition's kit dev window
(136 hourly bars) with next-open fills, the 10bps fee, 5bps slippage and
pool-depth price impact, and checked for robustness on rolling 72h
windows, a mirrored (sign-flipped) version of the same bars, and
drift-neutral block-bootstrap 72h paths -- a plateau of parameters, not a
single-window optimum:

- Bar 0: buy a small equal-weight basket of every symbol with 10% of
  capital. Some participation if the market rips immediately (the
  buy-and-hold baseline is in from bar 1), limited risk before any signal
  exists, and the 8-trade guardrail is covered early.
- Every 12 scored bars (12, 24, 36, ...), read the market trend as the
  equal-weight mean 12-bar return across the universe:
  - Trend up (mean return > +0.15%): go ~fully invested, concentrated in
    the top 5 symbols by trailing 12-bar return at ~19.6% of equity each
    (under the 25% weight cap). Concentration in leaders is how the bot
    can beat equal-weight buy-and-hold in an up market.
  - Trend down (mean return < -0.15%): sell everything and sit in cash.
    In a 72h window with no shorts, dodging the downtrend entirely beat
    keeping a residual 10-40% exposure in every robustness check.
  - In between: keep the current exposure (hysteresis band vs whipsaw).
- Volatility filter: if the median symbol's 24-bar hourly log-return
  volatility exceeds 1.0% (roughly the top quintile of the dev window),
  cap exposure at 40% spread equally, whatever the trend says. High-vol
  bars are where trend signals whipsaw and pool impact bites hardest.
- Orders: sells are listed first; buys in the same reply are sized only
  against cash already on hand (a sell's proceeds never fund a buy in the
  same reply), and any unreached target is retried on the next bars once
  the proceeds have landed. Positions within 10% of target are left
  alone, so small drift does not churn fees.
- Safety fallback: if fewer than 8 fills have happened late in the
  window, buy small slices of symbols not held.

Shorter lookbacks (6h), faster checks (4-8 bars) and per-symbol
EMA/breakout rules were backtested and rejected: round-trip cost is
roughly 30-70bps with fees, slippage and pool impact, so churn destroyed
the edge, especially on mirrored paths. The 12h signal with 12h checks
was the robust plateau across regimes.
"""

import json
import math
import sys

INIT_FRACTION = 0.10       # initial equal-weight basket, share of capital
DOWN_EXPOSURE = 0.0        # exposure kept in a downtrend: all cash
VOL_EXPOSURE = 0.40        # exposure cap when volatility is extreme
VOL_LIMIT = 0.010          # median 24-bar hourly vol above this caps exposure
BAND = 0.0015              # hysteresis band on the 12-bar index return
CHECK_EVERY = 12           # bars between regime checks
FIRST_CHECK = 12           # first scored bar a regime check runs on
TOP_K = 5                  # symbols held at full exposure
TARGET_WEIGHT = 0.196      # per-symbol target at full exposure (< 25% cap)
MAX_SLIPPAGE_BPS = 1000    # generous: fills matter more than gap protection
MIN_TRADES = 8             # guardrail minimum


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.closes = {s: [] for s in self.symbols}   # float closes, oldest first
        self.latest = {}                              # symbol -> last bar dict
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> qty (int, qty_scale)
        self.exposure = INIT_FRACTION
        self.pending = None                           # {symbol: target weight}
        self.pending_tries = 0
        self.fills = 0
        self.started = False
        self.order_seq = 0

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty=None):
        """Position value in quote units at the latest close (0 if unknown)."""
        if qty is None:
            qty = self.positions.get(symbol, 0)
        bar = self.latest.get(symbol)
        if not qty or bar is None:
            return 0
        meta = self.meta[symbol]
        return (qty * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (meta["qty_scale"] + meta["price_scale"]))

    def weight_room(self, symbol):
        room = self.max_weight_bps * self.equity // 10000 - self.value(symbol)
        return room if room > 0 else 0

    def trailing_return(self, symbol, bars):
        closes = self.closes[symbol]
        if len(closes) < 2:
            return None
        n = min(bars, len(closes) - 1)
        base = closes[-1 - n]
        if base <= 0 or closes[-1] <= 0:
            return None          # missing/bad bar: no signal, never divide by 0
        return closes[-1] / base - 1.0

    def index_return(self, bars=12):
        vals = [self.trailing_return(s, bars) for s in self.symbols]
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    def median_vol(self, bars=24):
        """Median hourly log-return volatility across the universe."""
        vols = []
        for symbol in self.symbols:
            closes = self.closes[symbol]
            rets = []
            for k in range(max(1, len(closes) - bars), len(closes)):
                if closes[k] > 0 and closes[k - 1] > 0:
                    rets.append(math.log(closes[k] / closes[k - 1]))
            if len(rets) >= 3:
                mean = sum(rets) / len(rets)
                vols.append(math.sqrt(
                    sum((r - mean) ** 2 for r in rets) / len(rets)))
        if not vols:
            return 0.0
        vols.sort()
        mid = len(vols) // 2
        if len(vols) % 2:
            return vols[mid]
        return (vols[mid - 1] + vols[mid]) / 2.0

    # -- order construction ---------------------------------------------------
    def _cid(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def buy_order(self, symbol, notional):
        return {"side": "buy", "client_id": self._cid(), "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, symbol, qty):
        return {"side": "sell", "client_id": self._cid(), "symbol": symbol,
                "qty": str(int(qty)), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def target_weights(self, exposure):
        if exposure <= 0:
            return {}
        if exposure >= 0.99:
            ranked = sorted(
                self.symbols,
                key=lambda s: (-(self.trailing_return(s, 12) or -9.0),
                               self.symbols.index(s)))
            return {s: TARGET_WEIGHT for s in ranked[:TOP_K]}
        return {s: exposure / len(self.symbols) for s in self.symbols}

    def orders_toward(self, target):
        """Sells first, then buys sized against cash already on hand.

        Returns (orders, reached): reached is True when every target
        weight is within 10% after the orders this reply can place, so
        no retry is needed once sell proceeds land.
        """
        orders = []
        if self.equity <= 0:
            return orders, True
        for symbol in self.symbols:
            qty = self.positions.get(symbol, 0)
            if not qty:
                continue
            current = self.value(symbol)
            target_value = target.get(symbol, 0.0) * self.equity
            if current > target_value * 1.10 and current - target_value > 0:
                if target_value <= 0:
                    sell_qty = qty
                else:
                    sell_qty = qty - int(qty * target_value / current)
                if sell_qty > 0 and len(orders) < self.max_orders:
                    orders.append(self.sell_order(symbol, sell_qty))
        cash_left = self.cash
        reached = True
        for symbol in self.symbols:
            if symbol not in target:
                continue
            bar = self.latest.get(symbol)
            if bar is None or int(bar["c"]) <= 0:
                continue         # no valid price yet: don't buy blind
            want = int(target[symbol] * self.equity) - self.value(symbol)
            if want <= 0.10 * target[symbol] * self.equity:
                continue         # close enough: don't churn fees
            notional = min(want, self.weight_room(symbol), cash_left)
            if notional >= self.min_notional and len(orders) < self.max_orders:
                orders.append(self.buy_order(symbol, notional))
                cash_left -= notional
                if notional < want * 0.9:
                    reached = False
            else:
                reached = False
        return orders, reached

    # -- main decision --------------------------------------------------------
    def on_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.meta:
                self.latest[symbol] = bar
                scale = 10 ** self.meta[symbol]["price_scale"]
                self.closes[symbol].append(int(bar["c"]) / scale)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        self.fills += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")

        seq = batch["seq"]
        if seq < self.warmup:
            return []                      # warm-up: build history only
        i = seq - self.warmup              # scored bar index

        if not self.started:
            self.started = True
            slice_units = int(INIT_FRACTION * self.cash) // len(self.symbols)
            if slice_units >= self.min_notional:
                return [self.buy_order(s, slice_units)
                        for s in self.symbols if s in self.latest][:self.max_orders]
            return []

        # Buys queued behind earlier sells (proceeds have now landed).
        if self.pending is not None:
            orders, reached = self.orders_toward(self.pending)
            self.pending_tries += 1
            if reached or self.pending_tries >= 3 or not orders:
                self.pending = None
                self.pending_tries = 0
            return orders

        # Regime check every 12 scored bars.
        if i >= FIRST_CHECK and (i - FIRST_CHECK) % CHECK_EVERY == 0:
            signal = self.index_return(12)
            if signal is None:
                return []
            if signal > BAND:
                new_exposure = 1.0
            elif signal < -BAND:
                new_exposure = DOWN_EXPOSURE
            else:
                new_exposure = self.exposure
            if self.median_vol() > VOL_LIMIT:
                new_exposure = min(new_exposure, VOL_EXPOSURE)
            if abs(new_exposure - self.exposure) < 1e-9:
                return []
            self.exposure = new_exposure
            target = self.target_weights(new_exposure)
            orders, reached = self.orders_toward(target)
            if not reached:
                self.pending = target
                self.pending_tries = 0
            return orders

        # Guardrail fallback: make sure at least MIN_TRADES fills happen.
        if i >= 60 and self.fills < MIN_TRADES:
            orders = []
            for symbol in self.symbols:
                if len(orders) >= self.max_orders or self.fills + len(orders) >= MIN_TRADES:
                    break
                if symbol not in self.positions and symbol in self.latest:
                    notional = min(self.cash // 20, self.weight_room(symbol))
                    if notional >= self.min_notional:
                        orders.append(self.buy_order(symbol, notional))
            return orders

        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()

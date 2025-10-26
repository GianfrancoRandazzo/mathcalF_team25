# etf_arb.py
from huqt_oracle_pysdk import OracleClient, Side, Tif
from dotenv import load_dotenv
import asyncio, os, math, time
from typing import Dict, Optional

############################################################
# ▶▶ EDIT THIS: ETF composition per 1 ETF unit
# Use integers or floats = units of each component per 1 ETF.
# Example: ETF = 1*AAA + 2*BBB + 0.5*CCC
ETF_COMPOSITION: Dict[str, float] = {
    "AAA": 3.0,
    "BBB": 2.0,
    "CCC": 1.0,
}
############################################################

# Trading params (tune these)
EDGE_BPS = 10                 # trigger when |ETF - implied| / implied > 10 bps
BASE_SIZE = 1                 # trade 1 ETF unit per opportunity
MAX_COMPONENT_SLIPPAGE = 5    # allowed cents away from mid for hedges
LOOP_SLEEP_SEC = 0.2          # polling loop period
DOMAIN = "test"               # "test" or "prod"

MARKETS = ["AAA", "BBB", "CCC", "ETF"]

class MarketQuote:
    def __init__(self, bid: Optional[float], ask: Optional[float]):
        self.bid = bid
        self.ask = ask

    @property
    def mid(self) -> Optional[float]:
        if self.bid is None or self.ask is None: return None
        return 0.5 * (self.bid + self.ask)

def best_quotes_from_book(raw_book_for_symbol) -> MarketQuote:
    """
    raw_book_for_symbol format (per your SDK book):
        {'bids': [{'price': ...,'size': ...}, ...],
         'asks': [{'price': ...,'size': ...}, ...]}
    """
    if not raw_book_for_symbol:
        return MarketQuote(None, None)
    bids = raw_book_for_symbol.get("bids", []) or []
    asks = raw_book_for_symbol.get("asks", []) or []
    best_bid = bids[0]["price"] if bids else None
    best_ask = asks[0]["price"] if asks else None
    return MarketQuote(best_bid, best_ask)

def compute_implied_etf_mid(quotes: Dict[str, MarketQuote]) -> Optional[float]:
    """
    Implied ETF mid = sum_i (weight_i * mid_i) over AAA/BBB/CCC.
    """
    total = 0.0
    for comp, w in ETF_COMPOSITION.items():
        q = quotes.get(comp)
        if q is None or q.mid is None:
            return None
        total += w * q.mid
    return total

def pct_diff(a: float, b: float) -> float:
    if b == 0: return 0.0
    return (a - b) / b

async def ioc_cross(client: OracleClient, market: str, side: Side, price: float, size: float):
    """
    Place an IOC limit that should cross the spread:
      - Buy at current best ask (to lift)
      - Sell at current best bid (to hit)
    """
    try:
        await client.place_limit_order(
            market=market, side=side,
            price=price, size=size,
            tif=Tif.Ioc
        )
        print(f"[{time.strftime('%H:%M:%S')}] IOC {side.name} {size} {market} @ {price}")
    except Exception as e:
        print(f"Order error {market} {side.name}: {e}")

async def hedge_basket(client: OracleClient,
                       quotes: Dict[str, MarketQuote],
                       buy_components: bool,
                       etf_units: float):
    """
    Hedge legs for basket:
      - If we SOLD ETF, we BUY the basket (buy_components=True).
      - If we BOUGHT ETF, we SELL the basket (buy_components=False).
    Uses IOC orders near best quotes, with small slippage guard.
    """
    for comp, units_per_etf in ETF_COMPOSITION.items():
        qty = etf_units * units_per_etf
        if qty <= 0: 
            continue
        q = quotes.get(comp)
        if not q or (q.bid is None and not buy_components) or (q.ask is None and buy_components):
            print(f"Skip hedge {comp}: no quote")
            continue

        if buy_components:
            # lift ask, but do not exceed ask + slippage
            px = q.ask
            await ioc_cross(client, comp, Side.Buy, px, qty)
        else:
            # hit bid, but do not go below bid - slippage
            px = q.bid
            await ioc_cross(client, comp, Side.Sell, px, qty)

async def trade_loop(client: OracleClient):
    """
    Core arbitrage logic:
      - Get best quotes for all markets
      - Compute implied ETF mid
      - If ETF bid >> implied (by EDGE), sell ETF / buy basket
      - If ETF ask << implied (by EDGE), buy ETF / sell basket
    """
    edge = EDGE_BPS / 10_000.0

    while True:
        try:
            book = client.get_book()  # assumed sync accessor
        except Exception as e:
            print("Book error:", e)
            await asyncio.sleep(LOOP_SLEEP_SEC)
            continue

        # Extract quotes
        quotes: Dict[str, MarketQuote] = {}
        for m in MARKETS:
            try:
                quotes[m] = best_quotes_from_book(book.get(m, {}))
            except Exception:
                quotes[m] = MarketQuote(None, None)

        etf_q = quotes.get("ETF")
        implied = compute_implied_etf_mid(quotes)

        if etf_q and implied is not None:
            # Opportunity 1: ETF overpriced vs basket (sell ETF / buy basket)
            # Condition: ETF bid > implied * (1 + edge)
            if etf_q.bid is not None and etf_q.bid > implied * (1.0 + edge):
                print(f"[Signal] ETF rich: bid={etf_q.bid:.2f} implied={implied:.2f} (+{pct_diff(etf_q.bid, implied)*1e4:.0f} bps)")
                # Sell ETF @ bid (IOC), buy components @ ask (IOC)
                await ioc_cross(client, "ETF", Side.Sell, etf_q.bid, BASE_SIZE)
                await hedge_basket(client, quotes, buy_components=True, etf_units=BASE_SIZE)

            # Opportunity 2: ETF underpriced vs basket (buy ETF / sell basket)
            # Condition: ETF ask < implied * (1 - edge)
            if etf_q.ask is not None and etf_q.ask < implied * (1.0 - edge):
                print(f"[Signal] ETF cheap: ask={etf_q.ask:.2f} implied={implied:.2f} (-{abs(pct_diff(etf_q.ask, implied))*1e4:.0f} bps)")
                # Buy ETF @ ask (IOC), sell components @ bid (IOC)
                await ioc_cross(client, "ETF", Side.Buy, etf_q.ask, BASE_SIZE)
                await hedge_basket(client, quotes, buy_components=False, etf_units=BASE_SIZE)

        await asyncio.sleep(LOOP_SLEEP_SEC)

##########################
# Boilerplate & startup
##########################

client = OracleClient()

async def main():
    load_dotenv()
    account_address = os.getenv("ACCOUNT_ADDRESS")
    api_key = os.getenv("API_KEY")

    if not account_address or not api_key:
        raise RuntimeError("Missing ACCOUNT_ADDRESS or API_KEY in environment.")

    await client.start_client(
        account=account_address,
        api_key=api_key,
        domain=DOMAIN
    )

    for m in MARKETS:
        await client.subscribe_market(m)

    task = asyncio.create_task(trade_loop(client))
    try:
        # CTRL-C to stop
        await asyncio.Event().wait()
    except:
        pass
    finally:
        task.cancel()
        await client.stop_client()
        print("\033[1;31mOracleClient stopped. See ya next time...\033[0m\n")

if __name__ == "__main__":
    asyncio.run(main())

"""IBKR-Adapter ohne TWS: Symbol-Zuordnung und wartende Orders."""

import sys
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from tradingbot.broker import OrderPending
from tradingbot.broker.ibkr import IbkrBroker


class Stock(NS):
    def __init__(self, symbol, exchange, currency):
        super().__init__(symbol=symbol, exchange=exchange, currency=currency,
                         primaryExchange="", conId=0)


FAKE = NS(Stock=Stock, MarketOrder=lambda action, qty: NS(action=action, totalQuantity=qty))


class FakeIB:
    def __init__(self, positions=(), status="Filled", fills=(), summary=()):
        self._pos, self._summary = positions, summary
        self.status, self.fills = status, list(fills)

    def isConnected(self):
        return True

    def positions(self):
        return [NS(contract=c, position=10, avgCost=100.0) for c in self._pos]

    def qualifyContracts(self, c):
        c.conId = c.conId or 99
        c.primaryExchange = c.primaryExchange or {"MC": "SBF", "SAP": "IBIS"}.get(c.symbol, "NASDAQ")
        return [c]

    def placeOrder(self, contract, order):
        return NS(contract=contract, fills=self.fills, isDone=lambda: self.status == "Filled",
                  orderStatus=NS(status=self.status))

    def sleep(self, _):
        pass

    def openTrades(self):
        return []

    def accountSummary(self):
        return self._summary


def contract(symbol, currency, con_id):
    c = Stock(symbol, "", currency)
    c.conId = con_id
    return c


class IbkrTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(sys.modules, {"ib_async": FAKE})
        p.start()
        self.addCleanup(p.stop)

    def broker(self, **kw):
        b = IbkrBroker()
        b._ib = FakeIB(**kw)
        return b

    def test_positions_come_back_as_yahoo_symbols(self):
        b = self.broker(positions=[contract("SAP", "EUR", 1), contract("MC", "EUR", 2),
                                   contract("NOVN", "CHF", 3), contract("BRK B", "USD", 4)])
        self.assertEqual([p.symbol for p in b.positions()],
                         ["SAP.DE", "MC.PA", "NOVN.SW", "BRK-B"])

    def test_waiting_order_is_reported_as_pending(self):
        with self.assertRaises(OrderPending):
            self.broker(status="PreSubmitted").market_order("AAPL", 5)

    def test_rejected_order_is_an_error(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.broker(status="Inactive").market_order("AAPL", 5)
        self.assertNotIsInstance(ctx.exception, OrderPending)

    def test_unknown_exchange_is_refused(self):
        with self.assertRaises(ValueError):
            self.broker().market_order("SAN.MC", 5)

    def test_missing_equity_raises(self):
        with self.assertRaises(ConnectionError):
            self.broker().equity()


if __name__ == "__main__":
    unittest.main()

"""Two bridge instances (stocks, crypto) on one platform account: separate portfolios."""

from decimal import Decimal

from signal_bridge.config import Config, Strategy
from signal_bridge.runner import Bridge

from test_runner import SIGNAL_DAY, TODAY, FakeClient, make_db


class MultiPortfolioClient(FakeClient):
    """FakeClient with several portfolios; each has its own cash, positions and orders."""

    def __init__(self):
        super().__init__()
        self.books = {}        # id -> {"name", "cash", "positions", "orders"}
        self.placed_in = []    # (portfolio_id, asset_id, side, qty, client_order_id)
        self.assets_list += [
            {"id": 10 + i, "symbol": f"S{i}", "asset_class": "stocks", "quantity_step": "1",
             "min_order_size": None, "available": True} for i in range(4)]
        self.assets_list += [
            {"id": 20 + i, "symbol": f"C{i}", "asset_class": "crypto", "quantity_step": "0.001",
             "min_order_size": None, "available": True} for i in range(3)]

    def price(self, asset_id):
        return Decimal(100)

    def portfolios(self):
        return [{"id": i, "name": b["name"]} for i, b in self.books.items()]

    def create_portfolio(self, name, currency, cash):
        pid = len(self.books) + 1
        self.books[pid] = {"name": name, "cash": Decimal(cash), "positions": {}, "orders": []}
        return {"id": pid, "name": name}

    def portfolio(self, pid):
        b = self.books[pid]
        value = b["cash"] + sum(q * 100 for q in b["positions"].values())
        return {"id": pid, "available_cash": str(b["cash"]), "total_value": str(value),
                "positions": [{"asset": {"id": a}, "quantity": str(q), "committed": "0"}
                              for a, q in b["positions"].items()]}

    def orders(self, pid):
        return self.books[pid]["orders"]

    def market_order(self, pid, asset_id, side, qty, client_order_id):
        b = self.books[pid]
        sign = 1 if side == "buy" else -1
        b["cash"] -= sign * qty * 100 * Decimal("1.001")
        b["positions"][asset_id] = b["positions"].get(asset_id, 0) + sign * qty
        if b["positions"][asset_id] == 0:
            del b["positions"][asset_id]
        self.placed_in.append((pid, asset_id, side, qty, client_order_id))
        order = {"id": len(self.placed_in), "status": "filled", "client_order_id": client_order_id}
        b["orders"].append(order)
        return order


def cfg(tmp_path, db, name, classes, size, max_positions):
    return Config(src_db=db, ptp_url="http://x", email="e", password="p", portfolio_name=name,
                  strategy=Strategy(position_size_pct=Decimal(size), max_positions=max_positions,
                                    asset_classes=classes),
                  journal=tmp_path / f"{name}.jsonl")


def test_two_configs_run_two_separate_portfolios(tmp_path):
    db = tmp_path / "src.duckdb"
    make_db(db, [("stock:S0", SIGNAL_DAY, "BUY", 80, 0.7), ("stock:S1", SIGNAL_DAY, "BUY", 70, 0.7),
                 ("stock:S2", SIGNAL_DAY, "BUY", 60, 0.7), ("stock:S3", SIGNAL_DAY, "SELL", 20, 0.7),
                 ("crypto:C0", SIGNAL_DAY, "BUY", 90, 0.7), ("crypto:C1", SIGNAL_DAY, "BUY", 85, 0.7),
                 ("crypto:C2", SIGNAL_DAY, "SELL", 10, 0.7)])
    aktien = cfg(tmp_path, db, "SRC Aktien", ["stock"], 5, 2)
    krypto = cfg(tmp_path, db, "SRC Krypto", ["crypto"], 10, 1)
    client = MultiPortfolioClient()
    # Pre-existing positions the SELL signals must only hit in their own portfolio.
    client.create_portfolio("SRC Aktien", "USD", 100000)
    client.create_portfolio("SRC Krypto", "USD", 100000)
    client.books[1]["positions"][13] = Decimal(5)    # S3 in Aktien
    client.books[2]["positions"][22] = Decimal(5)    # C2 in Krypto

    Bridge(aktien, client, today=TODAY).run()
    Bridge(krypto, client, today=TODAY).run()

    stock_ids, crypto_ids = {10, 11, 12, 13}, {20, 21, 22}
    by_portfolio = {1: [], 2: []}
    for pid, asset_id, side, *_ in client.placed_in:
        by_portfolio[pid].append((asset_id, side))
    # Stock instance only touches stocks, crypto instance only crypto, in their own portfolios.
    assert all(a in stock_ids for a, _ in by_portfolio[1])
    assert all(a in crypto_ids for a, _ in by_portfolio[2])
    assert (13, "sell") in by_portfolio[1] and (22, "sell") in by_portfolio[2]
    assert 13 not in by_portfolio[2] and not any(a in crypto_ids for a, _ in by_portfolio[1])
    # max_positions per portfolio: 2 stocks (S3 sold first frees its slot), 1 crypto.
    assert set(client.books[1]["positions"]) == {10, 11}
    assert set(client.books[2]["positions"]) == {20}      # C2 sold, only the best crypto BUY (C0)
    # Position sizes follow each portfolio's own value (both start at 100k plus 5 held at 100).
    buys = {(pid, a): q for pid, a, side, q, _ in client.placed_in if side == "buy"}
    cost = lambda key: buys[key] * 100 * Decimal("1.001")
    assert Decimal("4900") < cost((1, 10)) <= Decimal("5025")      # 5 % of 100,500
    assert Decimal("9900") < cost((2, 20)) <= Decimal("10050")     # 10 % of 100,500
    # Cash is not shared: each book's cash is its 100k plus its own orders, nothing else.
    for pid in (1, 2):
        net = sum((1 if side == "buy" else -1) * q * 100 * Decimal("1.001")
                  for p_, _, side, q, _ in client.placed_in if p_ == pid)
        assert client.books[pid]["cash"] == Decimal(100000) - net
    # Idempotent per portfolio: a second run places nothing new.
    n = len(client.placed_in)
    Bridge(aktien, client, today=TODAY).run()
    Bridge(krypto, client, today=TODAY).run()
    assert len(client.placed_in) == n

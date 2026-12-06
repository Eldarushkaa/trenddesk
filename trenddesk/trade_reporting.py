"""Pure reporting of complete, exchange-confirmed strategy trade results."""
import math


def strategy_trade(trade: dict, exchange_by_id: dict) -> dict:
    """Combine maker/taker exit legs only when the entire owned quantity matches."""
    ids = list(dict.fromkeys([leg.get("order_id") for leg in trade.get("exit_orders", [])
                              if leg.get("order_id") and float(leg.get("filled_quantity", 1)) > 0]
                             + ([trade["exit_order_id"]] if trade.get("exit_order_id") else [])))
    rows = [exchange_by_id[i] for i in ids if i in exchange_by_id]
    quantity = float(trade.get("initial_quantity", trade.get("quantity", 0)))
    matched_quantity = sum(float(row.get("quantity", 0)) for row in rows)
    complete = bool(ids) and len(rows) == len(ids) and math.isclose(matched_quantity, quantity, rel_tol=1e-8, abs_tol=1e-9)
    exit_price = sum(row["exit_price"] * row["quantity"] for row in rows) / matched_quantity if complete and matched_quantity else None
    fees = sum(row["fees"] for row in rows) if complete and all(row.get("fees") is not None for row in rows) else None
    return {"id": trade["id"], "symbol": "ETHUSDT", "side": trade.get("direction"),
            "quantity": quantity, "entry_price": trade.get("entry_price"), "exit_price": exit_price,
            "pnl": sum(row["pnl"] for row in rows) if complete else None, "fees": fees,
            "opened_at": trade.get("entry_time"),
            "closed_at": max(row["closed_at"] for row in rows) if complete else trade.get("exit_confirmed_at"),
            "status": "CLOSED" if complete else "CLOSED · PNL PENDING", "source": "strategy",
            "provenance": "Matched all exchange exit order IDs and total quantity" if complete else "Owned position confirmed flat; see exchange ledger for complete fills"}

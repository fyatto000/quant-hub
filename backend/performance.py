"""Paper execution estimates and inception-to-date attribution in account currency."""
from collections import defaultdict

from .forecast_exit import sell_amounts


def buy_amounts(price, qty, account):
    fill = round(price * (1 + float(account["slippage_bps"]) / 10000), 4)
    gross = round(fill * qty, 2)
    fee = round(max(float(account["min_commission"]), gross * float(account["commission_rate"])), 2)
    return fill, gross, fee, 0., round(gross + fee, 2)


def roundtrip(price, qty, account, is_etf):
    paid = buy_amounts(price, qty, account)[-1]
    proceeds = sell_amounts(price, qty, account, is_etf)[-1]
    cost = round(paid - proceeds, 2)
    return {"cash_required": paid, "roundtrip_cost": cost, "roundtrip_bps": cost * 10000 / (price * qty)}


def attribution(orders, positions, models, initial, equity):
    """Allocate exits pro rata across remaining entry sources, regardless of exit trigger."""
    books = defaultdict(dict)
    marks = {p["canonical_key"]: (p["total_qty"], p["last_price"]) for p in positions}
    issues = set()
    for o in orders:
        symbol = o["canonical_key"]
        ledger = books[symbol]
        buying = o["side"] == "buy"
        qty = o["qty"]
        if buying:
            source = o["source"]
            if source == "auto_quant":
                source = models.get(o["id"], "unlinked")
            if source not in ledger:
                ledger[source] = dict(qty=0., basis=0., realized=0., commission=0., tax=0., slippage=0.)
            shares = [(ledger[source], 1.)]
        else:
            held = sum(b["qty"] for b in ledger.values())
            if qty > held + 1e-6:
                issues.add(symbol)
                continue
            shares = [(b, b["qty"] / held) for b in ledger.values() if b["qty"] > 0]
        slip = (o["gross_amount"] - o["ref_price"] * qty) * (1 if buying else -1)
        for book, fraction in shares:
            book["commission"] += o["fee"] * fraction
            book["tax"] += o["tax"] * fraction
            book["slippage"] += slip * fraction
            if buying:
                book["qty"] += qty
                book["basis"] -= o["net_amount"]
            else:
                released = book["basis"] * min(1., qty / held)
                book["realized"] += o["net_amount"] * fraction - released
                book["basis"] -= released
                book["qty"] = max(0., book["qty"] - qty * fraction)
                if book["qty"] < 1e-8:
                    book["qty"] = book["basis"] = 0.

    by_source = defaultdict(lambda: defaultdict(float))
    by_symbol = defaultdict(lambda: defaultdict(float))
    totals = defaultdict(float)
    for symbol in sorted(set(books) | set(marks)):
        qty, price = marks.get(symbol, (0, 0.))
        if abs(sum(b["qty"] for b in books[symbol].values()) - qty) > 1e-6:
            issues.add(symbol)
        for source, b in books[symbol].items():
            unrealized = b["qty"] * price - b["basis"]
            net = unrealized + b["realized"]
            cost = b["commission"] + b["tax"] + b["slippage"]
            for row in (by_source[source], by_symbol[symbol], totals):
                for k in ("realized", "commission", "tax", "slippage"):
                    row[k] += b[k]
                row["unrealized"] += unrealized
                row["net"] += net
                row["cost"] += cost
                row["price_pnl"] += net + cost

    def report(row):
        result = {k: round(row[k], 2) for k in ("price_pnl", "cost", "commission", "tax", "slippage",
                                                "realized", "unrealized", "net")}
        result["contribution_pp"] = round(row["net"] * 100 / initial, 4) if initial else None
        return result

    def ranked(rows):
        return sorted((dict(key=k, **report(v)) for k, v in rows.items()), key=lambda r: -r["net"])

    difference = round(equity - initial - totals["net"], 2)
    return {"total": report(totals), "sources": ranked(by_source), "symbols": ranked(by_symbol),
            "difference": difference, "reconciled": not issues and abs(difference) <= .01,
            "unmatched": sorted(issues)}

"""Parse an Interactive Brokers activity statement (CSV, in English).

The file holds many tables. Each line starts with the table name and a row
kind; a "Header" row names the columns of the "Data" rows that follow, and a
table can have several headers:

    Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,...
    Trades,Data,Order,Stocks,USD,ACME,"2026-07-16, 12:14:38",-95,...

Supported: sales of US shares, US dividends, interest on cash, and shares
transferred in. Anything else that would change the declaration (purchases,
options, other currencies, payments in lieu of dividends, ...) raises an error
instead of being left out. Currency conversions are ignored.
"""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .interest import InterestPayment
from .statement import DividendPayment, ShareTransfer, as_quantity
from .us_settlement import us_settlement_date

BROKER = "IBKR"


@dataclass(frozen=True)
class IbkrSale:
    trade_date: date
    settlement_date: date
    order_number: str  # made up: the export has none
    fund: str
    quantity: int | Decimal
    price_usd: Decimal
    fee_usd: Decimal
    cost_basis_usd: Decimal


@dataclass(frozen=True)
class IbkrStatement:
    period_start: date
    period_end: date
    sales: list[IbkrSale]
    dividends: list[DividendPayment]
    interest: list[InterestPayment]
    transfers_in: list[ShareTransfer]
    positions: dict[str, int | Decimal]  # fund → shares held at period_end


def is_activity_statement(path: Path) -> bool:
    with open(path, encoding="utf-8-sig", errors="replace") as fp:
        return fp.readline().startswith("Statement,Header,")


def parse(path: Path | str) -> IbkrStatement:
    tables = _read_tables(path)
    title = {r["Field Name"]: r["Field Value"] for r in tables["Statement"]}
    try:
        start, end = (
            datetime.strptime(part.strip(), "%B %d, %Y").date()
            for part in title["Period"].split(" - ")
        )
    except (KeyError, ValueError) as e:
        raise ValueError(
            f"{path}: no period found. Export the IBKR activity statement in English, "
            f"for a range of dates."
        ) from e
    exchanges = {
        r["Symbol"]: r["Listing Exch"] for r in tables["Financial Instrument Information"]
    }

    def fund(symbol: str) -> str:
        return f"{symbol} - {exchanges.get(symbol) or 'US'}"

    return IbkrStatement(
        period_start=start,
        period_end=end,
        sales=_sales(tables["Trades"], fund),
        dividends=_dividends(tables, fund),
        interest=_interest(tables),
        transfers_in=_transfers(tables["Transfers"], fund),
        positions=_positions(tables["Open Positions"], fund),
    )


def _read_tables(path: Path | str) -> dict[str, list[dict[str, str]]]:
    tables: dict[str, list[dict[str, str]]] = defaultdict(list)
    headers: dict[str, list[str]] = {}
    with open(path, newline="", encoding="utf-8-sig") as fp:
        for row in csv.reader(fp):
            if len(row) < 3:
                continue
            table, kind, values = row[0], row[1], row[2:]
            if kind == "Header":
                headers[table] = values
            elif kind == "Data" and table in headers:
                tables[table].append(dict(zip(headers[table], values)))
    return tables


def _number(text: str) -> Decimal:
    return Decimal(text.replace(",", "") or "0")


def _is_total(row: dict[str, str]) -> bool:
    """Total rows have their label in the first column and no date."""
    return next(iter(row.values())).startswith("Total")


def _sales(rows, fund) -> list[IbkrSale]:
    sales = []
    for row in rows:
        if row["DataDiscriminator"] != "Order" or row["Asset Category"] == "Forex":
            continue
        what = f"{row['Asset Category']} {row['Symbol']} on {row['Date/Time']}"
        if row["Asset Category"] != "Stocks" or row["Currency"] != "USD":
            raise ValueError(f"IBKR trade not supported: {what} ({row['Currency']})")
        quantity = _number(row["Quantity"])
        if quantity > 0 or "O" in row["Code"].split(";"):
            raise ValueError(f"IBKR purchases and short sales are not supported: {what}")
        trade_date = datetime.strptime(row["Date/Time"][:10], "%Y-%m-%d").date()
        sales.append(
            IbkrSale(
                trade_date=trade_date,
                settlement_date=us_settlement_date(trade_date),
                order_number=f"IBKR-{trade_date:%Y%m%d}-{len(sales) + 1}",
                fund=fund(row["Symbol"]),
                quantity=as_quantity(-quantity),
                price_usd=_number(row["T. Price"]),
                fee_usd=-_number(row["Comm/Fee"]),
                cost_basis_usd=-_number(row["Basis"]),
            )
        )
    return sales


_SYMBOL_RE = re.compile(r"^([^\s(]+)\s*\((\w{2})\w*\)")


def _dividends(tables, fund) -> list[DividendPayment]:
    """Pair dividends with the US tax withheld on the same day.

    Corrections have their own rows, so amounts are summed per day and share.
    """
    gross: dict[tuple[date, str], Decimal] = defaultdict(Decimal)
    tax: dict[tuple[date, str], Decimal] = defaultdict(Decimal)

    def key(row) -> tuple[date, str]:
        text = row["Description"]
        match = _SYMBOL_RE.match(text)
        if not match or match.group(2) != "US" or row["Currency"] != "USD":
            raise ValueError(f"Only dividends on US shares in USD are supported: {text}")
        return date.fromisoformat(row["Date"]), fund(match.group(1))

    for row in tables["Dividends"]:
        if _is_total(row):
            continue
        if "Cash Dividend" not in row["Description"]:
            raise ValueError(f"IBKR payment not supported as a dividend: {row['Description']}")
        gross[key(row)] += _number(row["Amount"])
    if tables["Payment In Lieu Of Dividends"]:
        raise ValueError("IBKR payments in lieu of dividends are not supported")
    for row in tables["Withholding Tax"]:
        if _is_total(row) or "Credit Interest" in row["Description"]:
            continue
        if not row["Description"].endswith("US Tax"):
            raise ValueError(f"IBKR withholding tax not supported: {row['Description']}")
        tax[key(row)] -= _number(row["Amount"])

    for day, share in tax.keys() - gross.keys():
        raise ValueError(f"IBKR withheld tax on {share} on {day}, but there is no dividend that day")
    for (day, share), amount in gross.items():
        if amount < 0:
            raise ValueError(f"IBKR reversed a dividend on {share} on {day}: correct it by hand")
    return [
        DividendPayment(day, share, amount, tax[day, share], broker=BROKER)
        for (day, share), amount in gross.items()
        if amount
    ]


def _interest(tables) -> list[InterestPayment]:
    """Credit interest with the Irish tax withheld. Interest paid by the client
    is not deductible and is left out."""
    tax: dict[tuple[date, str], Decimal] = defaultdict(Decimal)
    for row in tables["Withholding Tax"]:
        if not _is_total(row) and "Credit Interest" in row["Description"]:
            tax[date.fromisoformat(row["Date"]), row["Currency"]] -= _number(row["Amount"])
    gross: dict[tuple[date, str], Decimal] = defaultdict(Decimal)
    for row in tables["Interest"]:
        if _is_total(row) or _number(row["Amount"]) <= 0:
            continue
        if row["Currency"] not in ("USD", "EUR"):
            raise ValueError(f"IBKR interest in {row['Currency']} is not supported")
        gross[date.fromisoformat(row["Date"]), row["Currency"]] += _number(row["Amount"])
    if tax.keys() - gross.keys():
        raise ValueError("IBKR withheld tax on interest that is not in the statement")
    return [
        InterestPayment(day, currency, amount, tax[day, currency], broker=BROKER)
        for (day, currency), amount in gross.items()
    ]


def _transfers(rows, fund) -> list[ShareTransfer]:
    transfers = []
    for row in rows:
        if _is_total(row) or row["Asset Category"] != "Stocks":
            continue
        if row["Direction"] != "In":
            raise ValueError(f"Transfers out of IBKR are not supported: {row['Symbol']}")
        transfers.append(
            ShareTransfer(
                date=date.fromisoformat(row["Date"]),
                fund=fund(row["Symbol"]),
                quantity=as_quantity(_number(row["Qty"])),
                cost_basis_usd=None,
            )
        )
    return transfers


def _positions(rows, fund) -> dict[str, int | Decimal]:
    return {
        fund(row["Symbol"]): as_quantity(_number(row["Quantity"]))
        for row in rows
        if row["DataDiscriminator"] == "Summary" and row["Asset Category"] == "Stocks"
    }

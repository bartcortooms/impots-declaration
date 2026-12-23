"""Which lots did each sale consume?

The broker statement doesn't say, but comparing last year's holdings with this
year's shows how many shares left each lot during the year. Those shares are
then divided over the year's sales and transfers to another broker:

1. By cost. The statement gives the cost basis of every sale and transfer, and
   the lots have different costs, so normally one run of lots matches to the
   cent. This follows the lots the broker really used, even if the seller chose
   recent ones.
2. If no run of lots matches, oldest lot first (FIFO), with a warning.

Transferred lots keep their acquisition date and cost, and form the pool for the
sales at the new broker, where the same steps apply.

This gives every sale an exact per-lot breakdown, so the abattement rate
(0% / 50% / 65%) can be applied at lot granularity rather than at the sale
or portfolio level.

Assumptions:
- Lots are identified by `lot_id`, which is stable across yearly statements
  (verified empirically: same Vest ID stays put as long as there are shares
  left in the lot).
- No shares vested and were sold in the same year: such lots are in neither
  statement. The quantity check catches this.
- Lots are class-specific: GOOGL sales only consume GOOGL lots.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path

from .ibkr import IbkrStatement
from .sales import LotChunk, StockSale
from .statement import Lot, ShareTransfer, as_quantity


@dataclass(frozen=True)
class ConsumedLot:
    """A lot, with how many of its shares were consumed during the year."""

    lot_id: str
    fund: str
    acquisition_date: date
    cost_per_share_usd: Decimal
    shares_consumed: int | Decimal


@dataclass(frozen=True)
class SaleAttribution:
    """A sale plus the lot chunks it consumed."""

    order_number: str
    execution_date: date
    fund: str
    quantity: int | Decimal
    chunks: list[LotChunk]
    matched_by_cost: bool = False  # False: oldest lots assumed

    def __post_init__(self) -> None:
        chunk_qty = sum(c.shares for c in self.chunks)
        if chunk_qty != self.quantity:
            raise ValueError(
                f"Attribution mismatch for {self.order_number}: sale qty {self.quantity}, "
                f"chunks sum to {chunk_qty}"
            )


def compute_consumed_lots(
    prior_lots: list[Lot], current_lots: list[Lot]
) -> list[ConsumedLot]:
    """Return per-lot consumption between two yearly snapshots.

    Lots present in `prior_lots` but absent from `current_lots` count as
    fully consumed. Lots present in both with reduced share count count
    as partially consumed.
    """
    current_by_id = {lot.lot_id: lot for lot in current_lots}
    consumed: list[ConsumedLot] = []
    for prior in prior_lots:
        current = current_by_id.get(prior.lot_id)
        current_shares = current.shares if current else 0
        delta = prior.shares - current_shares
        if delta <= 0:
            continue
        if current and current.acquisition_date != prior.acquisition_date:
            raise ValueError(
                f"Lot {prior.lot_id} changed acquisition date between snapshots "
                f"({prior.acquisition_date} → {current.acquisition_date})"
            )
        consumed.append(
            ConsumedLot(
                lot_id=prior.lot_id,
                fund=prior.fund,
                acquisition_date=prior.acquisition_date,
                cost_per_share_usd=_exact_cost_per_share(prior),
                shares_consumed=delta,
            )
        )
    return consumed


def _exact_cost_per_share(lot: Lot) -> Decimal:
    """The statement rounds the cost per share to cents; the lot's total is exact.

    The total is only used when it agrees with the rounded figure."""
    if lot.shares:
        exact = lot.cost_basis_usd / lot.shares
        if abs(exact - lot.cost_basis_per_share_usd) <= Decimal("0.01"):
            return exact
    return lot.cost_basis_per_share_usd


@dataclass(frozen=True)
class _Outflow:
    """Shares leaving the pool: a sale or a transfer."""

    key: str
    fund: str
    quantity: int | Decimal
    cost_basis_usd: Decimal


# Rounding differences between a statement's lot and sale figures.
_COST_TOLERANCE_USD = Decimal("0.05")


def _ticker(fund: str) -> str:
    """Brokers name the exchange differently, so compare the ticker only."""
    return fund.split(" - ")[0]


def _allocate(
    outflows: list[_Outflow], lots: list[ConsumedLot]
) -> tuple[dict[str, list[ConsumedLot]], list[ConsumedLot], set[str]]:
    """Divide the lots over the outflows.

    Returns the lots per outflow, what is left of the pool, and the keys of the
    outflows that were matched by cost.
    """
    pool = sorted(lots, key=lambda l: (l.acquisition_date, l.lot_id))
    taken: dict[str, list[ConsumedLot]] = {}

    def take(outflow: _Outflow, start: int) -> list[tuple[int, int | Decimal]] | None:
        """(index, shares) of the run of lots from `start` that fills the outflow."""
        run, remaining = [], outflow.quantity
        for i in range(start, len(pool)):
            if _ticker(pool[i].fund) != _ticker(outflow.fund) or not pool[i].shares_consumed:
                continue
            shares = min(pool[i].shares_consumed, remaining)
            run.append((i, shares))
            remaining -= shares
            if not remaining:
                return run
        return None

    def commit(outflow: _Outflow, run: list[tuple[int, int | Decimal]]) -> None:
        taken[outflow.key] = [replace(pool[i], shares_consumed=n) for i, n in run]
        for i, n in run:
            pool[i] = replace(pool[i], shares_consumed=pool[i].shares_consumed - n)

    # All cost matches first, so that a guess never takes the lots of a sure match.
    unmatched = []
    for outflow in outflows:
        for start in range(len(pool)):
            run = take(outflow, start)
            if run and abs(
                sum(n * pool[i].cost_per_share_usd for i, n in run) - outflow.cost_basis_usd
            ) <= _COST_TOLERANCE_USD:
                commit(outflow, run)
                break
        else:
            unmatched.append(outflow)
    matched = set(taken)
    for outflow in unmatched:
        run = take(outflow, 0)
        if run is None:
            raise ValueError(f"Not enough lots to cover {outflow.key} ({outflow.fund}).")
        commit(outflow, run)
    return taken, [l for l in pool if l.shares_consumed], matched


def _sale_outflows(sales: list[StockSale]) -> list[_Outflow]:
    return [
        _Outflow(s.order_number, s.fund, s.quantity, s.cost_basis_usd)
        for s in sorted(sales, key=lambda s: (s.execution_date, s.order_number))
    ]


def _attributions(sales, taken, matched) -> list[SaleAttribution]:
    return [
        SaleAttribution(
            order_number=s.order_number,
            execution_date=s.execution_date,
            fund=s.fund,
            quantity=s.quantity,
            chunks=[
                LotChunk(l.acquisition_date, l.shares_consumed, l.cost_per_share_usd)
                for l in taken[s.order_number]
            ],
            matched_by_cost=s.order_number in matched,
        )
        for s in sorted(sales, key=lambda s: (s.execution_date, s.order_number))
    ]


def _per_ticker(items) -> dict[str, int | Decimal]:
    """Total shares per ticker of (fund, quantity) pairs, without zeros."""
    totals: dict[str, int | Decimal] = {}
    for fund, quantity in items:
        totals[_ticker(fund)] = totals.get(_ticker(fund), 0) + quantity
    return {ticker: n for ticker, n in totals.items() if n}


def attribute_sales(
    *, sales: list[StockSale], consumed_lots: list[ConsumedLot]
) -> list[SaleAttribution]:
    """Attribute lots to sales when no shares were transferred."""
    return attribute_with_transfers(sales=sales, transfers=[], consumed_lots=consumed_lots)[0]


def attribute_with_transfers(
    *,
    sales: list[StockSale],
    transfers: list[ShareTransfer],
    consumed_lots: list[ConsumedLot],
) -> tuple[list[SaleAttribution], list[ConsumedLot]]:
    """Attribute lots to the sales, and return the lots that were transferred out.

    Raises if the shares that left the lots don't add up to the sales and
    transfers (per fund) — a signal that the prior/current statements aren't a
    clean diff (e.g., mid-year vest or wrong year files).
    """
    sold = _per_ticker((s.fund, s.quantity) for s in sales)
    moved = _per_ticker((t.fund, t.quantity) for t in transfers)
    vanished = _per_ticker((l.fund, l.shares_consumed) for l in consumed_lots)
    for ticker in sorted(sold.keys() | moved.keys()):
        out = sold.get(ticker, 0) + moved.get(ticker, 0)
        if out != vanished.get(ticker, 0):
            raise ValueError(
                f"Fund '{ticker}': sold {sold.get(ticker, 0)} shares this year"
                f"{f' and transferred {moved[ticker]}' if ticker in moved else ''} but "
                f"consumed-lot diff shows {vanished.get(ticker, 0)} shares vanished from "
                f"inventory. The prior/current statements may not be a clean diff "
                f"(mid-year vest, transfer, or wrong files)."
            )
    moves = [
        _Outflow(f"transfer {i} of {t.date}", t.fund, t.quantity, t.cost_basis_usd or Decimal(0))
        for i, t in enumerate(transfers, 1)
    ]
    taken, _, matched = _allocate(_sale_outflows(sales) + moves, consumed_lots)
    return (
        _attributions(sales, taken, matched),
        [lot for move in moves for lot in taken[move.key]],
    )


def attribute_ibkr_sales(
    *,
    sales: list[StockSale],
    lots: list[ConsumedLot],
    statement: IbkrStatement,
    not_yet_settled: dict[str, int | Decimal],
) -> tuple[list[SaleAttribution], list[ConsumedLot]]:
    """Attribute lots to the IBKR sales; also return the lots still held.

    `not_yet_settled` has the shares sold but settling next year: IBKR no longer
    counts them, while for tax they are still held.
    """
    held = _per_ticker((l.fund, l.shares_consumed) for l in lots)
    sold = _per_ticker((s.fund, s.quantity) for s in sales)
    left = _per_ticker([*statement.positions.items(), *not_yet_settled.items()])
    for ticker in sorted(held.keys() | sold.keys() | left.keys()):
        if held.get(ticker, 0) != sold.get(ticker, 0) + left.get(ticker, 0):
            raise ValueError(
                f"IBKR {ticker}: {held.get(ticker, 0)} shares have a known lot, but "
                f"{sold.get(ticker, 0)} were sold and {left.get(ticker, 0)} are left. Shares "
                f"bought at IBKR or transferred from an account without a statement here "
                f"are not supported."
            )
    taken, remaining, matched = _allocate(_sale_outflows(sales), lots)
    return _attributions(sales, taken, matched), remaining


def check_transfers(sent: list[ShareTransfer], received: list[ShareTransfer]) -> None:
    out = _per_ticker((t.fund, t.quantity) for t in sent)
    into = _per_ticker((t.fund, t.quantity) for t in received)
    if out != into:
        show = lambda d: ", ".join(f"{n} {t}" for t, n in sorted(d.items())) or "none"
        raise ValueError(
            f"Shares transferred out of Morgan Stanley ({show(out)}) differ from those "
            f"received at IBKR ({show(into)})."
        )


_LOT_COLUMNS = ["as_of", "fund", "lot_id", "acquisition_date", "shares", "cost_per_share_usd"]


def write_lots(path: Path, lots: list[ConsumedLot], as_of: date) -> None:
    """Save the lots held at IBKR: its statement doesn't list them, and next
    year's declaration needs their dates and costs."""
    with open(path, "w", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow(_LOT_COLUMNS)
        writer.writerow([as_of, "", "", "", "", ""])  # keeps the date if no lot is left
        for lot in lots:
            writer.writerow([
                as_of, lot.fund, lot.lot_id, lot.acquisition_date,
                lot.shares_consumed, lot.cost_per_share_usd,
            ])


def read_lots(path: Path, *, year: int) -> list[ConsumedLot]:
    with open(path, newline="") as fp:
        rows = list(csv.DictReader(fp))
    if not rows or rows[0]["as_of"] != f"{year}-12-31":
        raise ValueError(
            f"{path} was made from a partial-year statement. Run the tool for {year} "
            f"again with the full-year files."
        )
    return [
        ConsumedLot(
            lot_id=r["lot_id"],
            fund=r["fund"],
            acquisition_date=date.fromisoformat(r["acquisition_date"]),
            cost_per_share_usd=Decimal(r["cost_per_share_usd"]),
            shares_consumed=as_quantity(Decimal(r["shares"])),
        )
        for r in rows
        if r["fund"]
    ]

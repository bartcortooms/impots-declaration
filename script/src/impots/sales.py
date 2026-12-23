"""Stock sales: join CSV rows with statement cost basis, compute form fields.

Joining strategy:
  CSV row's order_number   → statement WithdrawalBlock (has fund + settlement date)
  WithdrawalBlock          → statement Sale (matches by fund + settlement date + qty)
  statement Sale           → cost_basis_usd

Abattement rate: by default we assume every sold lot is ≥ 8 years old AND
acquired before 2018-01-01, so the rate is 65% across the board. If the
caller passes `acquired_before=<date>`, we instead compute the rate per
sale conservatively from `sale_date − acquired_before` (date-to-date),
giving 0% / 50% / 65% per the holding-period brackets — or 0% when the
cutoff is after 2018-01-01, since the lots may then be ineligible.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from .fx import FxRates
from .ibkr import BROKER as IBKR, IbkrSale
from .statement import Sale as StatementSale, Statement, WithdrawalBlock, as_quantity
from .tax_rules import ABATTEMENT_ACQUISITION_CUTOFF
from .withdrawals import WithdrawalRow


# Per notice 2074-ABT, droit commun rates:
#   < 2 years held → 0%
#   2 to < 8 years → 50%
#   ≥ 8 years      → 65%
ABATTEMENT_RATE_8YR = Decimal("0.65")
ABATTEMENT_RATE_2YR = Decimal("0.50")
ABATTEMENT_RATE_NONE = Decimal("0")

# 2074-ABT N01 limit (form 2074 field 511 allows 40).
MAX_DESCRIPTION = 30


def _round(value: Decimal, places: int) -> Decimal:
    """Standard ROUND_HALF_UP to `places` decimal places."""
    q = Decimal(10) ** -places
    return value.quantize(q, rounding=ROUND_HALF_UP)


def years_held_date_to_date(acquisition_date: date, sale_date: date) -> int:
    """Integer 'de date à date' year count, per notice 2074-ABT.

    Returns the number of full anniversaries elapsed: 8 years exactly is
    8; one day short is 7.
    """
    years = sale_date.year - acquisition_date.year
    if (sale_date.month, sale_date.day) < (acquisition_date.month, acquisition_date.day):
        years -= 1
    return years


def abattement_rate_for(years_held: int) -> Decimal:
    """Map a holding period (in full years, date-to-date) to a droit-commun rate."""
    if years_held < 2:
        return ABATTEMENT_RATE_NONE
    if years_held < 8:
        return ABATTEMENT_RATE_2YR
    return ABATTEMENT_RATE_8YR


def abattement_rate_for_lot(acquisition_date: date, sale_date: date) -> Decimal:
    """Droit-commun rate for one lot: 0 % if acquired from 2018-01-01 onwards,
    otherwise by holding period."""
    if acquisition_date >= ABATTEMENT_ACQUISITION_CUTOFF:
        return ABATTEMENT_RATE_NONE
    return abattement_rate_for(years_held_date_to_date(acquisition_date, sale_date))


def abattement_rate_for_cutoff(acquired_before: date, sale_date: date) -> Decimal:
    """Conservative rate when all lots were acquired strictly before a date.

    A cutoff of exactly 2018-01-01 is still eligible ("strictly before"); any
    later cutoff may include ineligible lots, so it gets 0 %.
    """
    if acquired_before > ABATTEMENT_ACQUISITION_CUTOFF:
        return ABATTEMENT_RATE_NONE
    return abattement_rate_for(years_held_date_to_date(acquired_before, sale_date))


@dataclass(frozen=True)
class LotChunk:
    """One chunk of one acquisition lot attributed to a sale."""

    acquisition_date: date
    shares: int | Decimal
    cost_per_share_usd: Decimal
    # USD→EUR rate on the acquisition (vesting) date. The acquisition price
    # must be converted at this rate, not the sale-date rate (CE 13/09/2021
    # n° 443914; BOI-RPPM-PVBMI-20-10-20-20 § 170).
    fx_rate: Decimal | None = None

    @property
    def cost_eur(self) -> Decimal:
        if self.fx_rate is None:
            raise ValueError(f"No acquisition-date FX rate for lot {self.acquisition_date}")
        return self.cost_per_share_usd * self.shares * self.fx_rate


@dataclass(frozen=True)
class BracketSlice:
    """A sale's gain in one abattement bracket (after lot-FIFO attribution)."""

    rate: Decimal  # 0.00 / 0.50 / 0.65
    quantity: int | Decimal
    gain_eur: Decimal


@dataclass(frozen=True)
class StockSale:
    """One share sale, with all values needed for form 2074 + 2074-ABT.

    Currency convention: `*_usd` are source-currency amounts. Sale-side
    `*_eur` values use the FX rate on the settlement date; the acquisition
    cost uses each lot's acquisition-date rate when `lot_breakdown` is set
    (the legal rule), and falls back to the settlement-date rate otherwise.
    """

    # source
    execution_date: date
    order_number: str
    plan: str  # broker-specific plan label, e.g. 'RSU Class A'
    fund: str  # broker-specific fund label, e.g. '<TICKER> - <EXCHANGE>'
    quantity: int | Decimal

    # USD numbers
    sell_price_usd_per_share: Decimal
    cost_basis_usd: Decimal
    fx_rate: Decimal

    # Settlement date (règlement-livraison); None only when unknown.
    settlement_date: date | None = None

    # Broker abbreviation shown on the forms, and its commission on the sale.
    broker: str = "MSSB"
    fee_usd: Decimal = Decimal(0)

    # Sale-level abattement rate (used when there's no lot-level breakdown).
    abattement_rate: Decimal = ABATTEMENT_RATE_8YR

    # Per-lot breakdown — set when prior-year-statement reconciliation runs.
    # When present, abattement_eur is computed per-bracket from the chunks
    # rather than as a flat rate × gain.
    lot_breakdown: tuple[LotChunk, ...] | None = None

    @property
    def cession_date(self) -> date:
        """Tax date of the sale: for listed shares, the settlement date (notice
        2074 line 512; BOI-RPPM-PVBMI-20-20-20-20 § 20). It sets the tax year,
        the exchange rate and the end of the holding period."""
        return self.settlement_date or self.execution_date

    # derived USD totals
    @property
    def total_sell_usd(self) -> Decimal:
        return self.sell_price_usd_per_share * self.quantity

    @property
    def gain_usd(self) -> Decimal:
        return self.total_sell_usd - self.cost_basis_usd

    @property
    def cost_per_share_usd(self) -> Decimal:
        return self.cost_basis_usd / self.quantity

    # EUR values, rounded to match the fiche 2074-ABT paper-form convention
    # (standard half-up to the unit for totals; 2 decimals for unit prices).
    # Per-sale form 2074 cadre 5 § 510 mapping:
    #   Field 514 = ROUND(price_usd × FX, 2)         per-share (decimal)
    #   Field 515 = quantity                          integer
    #   Field 516 = ROUND(Field 514 × Field 515, 0)  total sell (form auto-calc)
    #   Field 517 = 0                                  frais de cession (typically none)
    #   Field 518 = Field 516 − Field 517              prix de cession net
    #   Field 520 = ROUND(cost_usd_per_share × FX, 2) per-share (decimal, display only)
    #   Field 521 = ROUND(cost_usd × FX, 0)            total cost (integer)
    #   Field 522 = 0                                  frais d'acquisition (typically none)
    #   Field 523 = Field 521 + Field 522              prix de revient
    #   Field 524 = Field 518 − Field 523              résultat (integer when 517=522=0)
    @property
    def sell_price_eur_per_share(self) -> Decimal:
        return _round(self.sell_price_usd_per_share * self.fx_rate, 2)

    @property
    def total_sell_eur(self) -> Decimal:
        """Field 516. The online form auto-computes this as the rounded
        per-share value (Field 514) × quantity (Field 515), then rounds
        the product to whole euros. We must match that double-rounding,
        otherwise our 516/518/524 drift by ±1 EUR from what the form
        shows (e.g. 180.00 × 0.853242 × 80 = 12286.68 → 12287 full-precision
        but 153.58 × 80 = 12286.4 → 12286 form-style)."""
        return _round(self.sell_price_eur_per_share * self.quantity, 0)

    @property
    def cost_at_acquisition_fx(self) -> bool:
        """True when the cost is converted at each lot's acquisition-date rate."""
        return bool(self.lot_breakdown) and all(
            c.fx_rate is not None for c in self.lot_breakdown
        )

    @property
    def cost_per_share_eur(self) -> Decimal:
        if self.cost_at_acquisition_fx:
            return _round(self.total_cost_eur / self.quantity, 2)
        return _round(self.cost_per_share_usd * self.fx_rate, 2)

    @property
    def total_cost_eur(self) -> Decimal:
        """Field 521. Rounded to whole euros.

        Each lot is converted at its acquisition-date rate when known;
        otherwise the whole cost basis is converted at the sale-date rate
        (inexact — see the audit caveat)."""
        if self.cost_at_acquisition_fx:
            return _round(sum(c.cost_eur for c in self.lot_breakdown), 0)
        return _round(self.cost_basis_usd * self.fx_rate, 0)

    @property
    def frais_cession_eur(self) -> Decimal:
        """Field 517: the broker's commission, in whole euros."""
        return _round(self.fee_usd * self.fx_rate, 0)

    @property
    def prix_cession_net_eur(self) -> Decimal:
        """Field 518 = Field 516 − Field 517."""
        return self.total_sell_eur - self.frais_cession_eur

    @property
    def frais_acquisition_eur(self) -> Decimal:
        """Field 522. RSU vests have no acquisition fee."""
        return Decimal(0)

    @property
    def prix_revient_eur(self) -> Decimal:
        """Field 523 = Field 521 + Field 522."""
        return self.total_cost_eur + self.frais_acquisition_eur

    @property
    def gain_eur(self) -> Decimal:
        """Field 524 = Field 518 − Field 523. Integer when no fees."""
        return self.prix_cession_net_eur - self.prix_revient_eur

    @property
    def bracket_split(self) -> list[BracketSlice]:
        """Per-bracket breakdown for the fiche 2074-ABT N04/N05 lines.

        With lot_breakdown set: each chunk's rate is derived from its
        date-to-date holding period; chunks are grouped by rate.
        Without lot_breakdown: a single bracket using `abattement_rate`.
        """
        if not self.lot_breakdown:
            return [
                BracketSlice(rate=self.abattement_rate, quantity=self.quantity, gain_eur=self.gain_eur)
            ]
        groups: dict[Decimal, list[LotChunk]] = {}
        for chunk in self.lot_breakdown:
            rate = abattement_rate_for_lot(chunk.acquisition_date, self.cession_date)
            groups.setdefault(rate, []).append(chunk)
        if len(groups) == 1:
            # N05 = N02: use the form-style rounded gain, not a full-precision one.
            [rate] = groups
            return [BracketSlice(rate=rate, quantity=self.quantity, gain_eur=self.gain_eur)]
        slices: list[BracketSlice] = []
        # 65% first, 50% next, 0% last — matches form column order.
        for rate in (ABATTEMENT_RATE_8YR, ABATTEMENT_RATE_2YR, ABATTEMENT_RATE_NONE):
            chunks = groups.get(rate)
            if not chunks:
                continue
            qty = sum(c.shares for c in chunks)
            proceeds_eur = self.sell_price_usd_per_share * qty * self.fx_rate
            if self.cost_at_acquisition_fx:
                cost_eur = sum(c.cost_eur for c in chunks)
            else:
                cost_eur = sum(c.cost_per_share_usd * c.shares for c in chunks) * self.fx_rate
            fees_eur = self.frais_cession_eur * qty / self.quantity
            gain_eur = _round(proceeds_eur - fees_eur - cost_eur, 0)
            slices.append(BracketSlice(rate=rate, quantity=qty, gain_eur=gain_eur))
        return slices

    @property
    def gain_slices(self) -> list[BracketSlice]:
        """`bracket_split` as N05 needs it: no negative amount, sum = gain_eur.

        Within a profitable sale, a lot sold at a loss (and any rounding
        difference) is set off against the lowest-rate brackets first. A losing
        sale has no slices.
        """
        if self.gain_eur <= 0:
            return []
        slices = [replace(s, gain_eur=max(s.gain_eur, Decimal(0))) for s in self.bracket_split]
        excess = sum((s.gain_eur for s in slices), Decimal(0)) - self.gain_eur
        for i in reversed(range(len(slices))):  # lowest rate is last
            cut = min(excess, slices[i].gain_eur)
            slices[i] = replace(slices[i], gain_eur=slices[i].gain_eur - cut)
            excess -= cut
        return slices

    @property
    def abattement_eur(self) -> Decimal:
        """Abattement on this sale alone, before any loss is set off against it
        (see abattement.group_sales for the amounts to declare). Zero for a loss.

        Matches the online form's auto-calc: N08 = sum of N07 across brackets,
        where N07 = round(N05 × N06, 0).

        For single-bracket sales (the common case), N05 = sale.gain_eur (= N02),
        so abattement = round(gain_eur × rate, 0). Using bracket_split's
        full-precision gain here would produce off-by-one vs the form
        (e.g. gain_usd × fx = 10800.97 → 10801; × 65% = 7020.65 → 7021,
        whereas form auto-calcs 10800 × 65% = 7020).
        """
        return sum((_round(s.gain_eur * s.rate, 0) for s in self.gain_slices), Decimal(0))

    @property
    def has_post_2018_lots(self) -> bool:
        """True when a known lot is too recent for any abattement."""
        return any(
            c.acquisition_date >= ABATTEMENT_ACQUISITION_CUTOFF
            for c in self.lot_breakdown or ()
        )

    @property
    def description(self) -> str:
        """Form 2074 Field 511 / 2074-ABT N01 — securities + broker.

        Capped to 30 characters: the 2074-ABT N01 textarea has
        `checkLength(this, 30)` (stricter than form 2074's 40-char
        `limiteTA`). We use the same string for both forms so the
        designation matches across 2074 cadre 510 and 2074-ABT N01.
        "Actions" prefix is dropped (redundant — the section already
        declares we list valeurs mobilières); the broker is abbreviated
        ("MSSB" = Morgan Stanley Smith Barney) since the full name would
        already overflow on its own. A plan name that is too long is cut.
        """
        ticker = self.fund.split(" - ")[0] if " - " in self.fund else self.fund
        suffix = f" - {self.broker}"
        room = MAX_DESCRIPTION - len(f"{ticker} (){suffix}")
        if room < 1 or not self.plan:
            return ticker[:MAX_DESCRIPTION - len(suffix)] + suffix
        return f"{ticker} ({self.plan[:room].rstrip()}){suffix}"

    @property
    def label(self) -> str:
        """Short name for tables: the plan, or the share for brokers without plans."""
        return self.plan or self.fund


def apply_lot_breakdown(
    sales: list[StockSale],
    breakdown_by_order: dict[str, tuple[LotChunk, ...]],
    fx: FxRates,
) -> list[StockSale]:
    """Return new sales with `lot_breakdown` set from a per-order mapping.

    Used after lot-attribution reconciliation: pass the consumed-lots/
    sales attribution result through this to enrich each StockSale. Each
    chunk gets the USD→EUR rate of its acquisition date.
    """
    return [
        replace(
            s,
            lot_breakdown=tuple(
                replace(c, fx_rate=fx.rate(c.acquisition_date))
                for c in breakdown_by_order[s.order_number]
            ),
        )
        if s.order_number in breakdown_by_order
        else s
        for s in sales
    ]


def settles_next_year(row: WithdrawalRow, statement: Statement) -> bool:
    """True for a share sale traded at year-end but settled in the next year.

    It belongs to the next declaration. Such a sale may have no withdrawal block
    in this year's statement yet, hence the check on the last week.
    """
    if not row.is_share_sale:
        return False
    year_end = date(statement.period_start.year, 12, 31)
    for block in statement.withdrawals:
        if block.reference_number == row.order_number:
            return block.settlement_date > year_end
    return 0 <= (year_end - row.execution_date).days < 7


def build_sales(
    *,
    withdrawals: list[WithdrawalRow],
    statement: Statement,
    fx: FxRates,
    acquired_before: date | None = None,
) -> list[StockSale]:
    """Join CSV rows with statement data; return one StockSale per share sale.

    If `acquired_before` is given, the abattement rate for each sale is
    computed from `sale_date − acquired_before` (conservative — assumes
    every sold share comes from the latest pre-cutoff lot).
    """
    by_order: dict[str, WithdrawalBlock] = {w.reference_number: w for w in statement.withdrawals}

    sales: list[StockSale] = []
    unmatched = list(statement.sales)
    for row in withdrawals:
        if not row.is_share_sale:
            continue
        block = by_order.get(row.order_number)
        if block is None:
            raise ValueError(
                f"No withdrawal block in statement for order {row.order_number}; "
                f"is statement.pdf for the right year?"
            )
        statement_sale = _find_matching_statement_sale(unmatched, block, row)
        unmatched = [s for s in unmatched if s is not statement_sale]
        if acquired_before is not None:
            rate = abattement_rate_for_cutoff(acquired_before, block.settlement_date)
        else:
            rate = ABATTEMENT_RATE_8YR
        sales.append(
            StockSale(
                execution_date=row.execution_date,
                order_number=row.order_number,
                plan=row.plan,
                fund=statement_sale.fund,  # canonical fund from statement
                quantity=as_quantity(row.quantity),
                sell_price_usd_per_share=row.price_usd,
                cost_basis_usd=statement_sale.cost_basis_usd,
                fx_rate=fx.rate(block.settlement_date),
                settlement_date=block.settlement_date,
                abattement_rate=rate,
            )
        )
    if unmatched:
        listing = "; ".join(f"{s.date} {s.fund} qty={s.quantity}" for s in unmatched)
        raise ValueError(
            f"The statement has {len(unmatched)} sale(s) missing from the sales CSV: {listing}. "
            f"Export the CSV again for the full year. A sale traded in late December and "
            f"settled in January belongs to this year: copy its line from last year's CSV."
        )
    sales.sort(key=lambda s: s.cession_date)
    return sales


def build_ibkr_sales(
    ibkr_sales: list[IbkrSale],
    *,
    fx: FxRates,
    acquired_before: date | None = None,
) -> list[StockSale]:
    return [
        StockSale(
            execution_date=s.trade_date,
            settlement_date=s.settlement_date,
            order_number=s.order_number,
            plan="",
            fund=s.fund,
            quantity=s.quantity,
            sell_price_usd_per_share=s.price_usd,
            cost_basis_usd=s.cost_basis_usd,
            fx_rate=fx.rate(s.settlement_date),
            broker=IBKR,
            fee_usd=s.fee_usd,
            abattement_rate=(
                ABATTEMENT_RATE_8YR
                if acquired_before is None
                else abattement_rate_for_cutoff(acquired_before, s.settlement_date)
            ),
        )
        for s in ibkr_sales
    ]


def _find_matching_statement_sale(
    statement_sales: list[StatementSale],
    block: WithdrawalBlock,
    csv_row: WithdrawalRow,
) -> StatementSale:
    """Activity Sale rows use settlement date; we match by settlement date + fund + qty.

    If multiple Sales match (e.g., two same-day sales of different sizes), qty
    disambiguates. If qty is also identical, share price disambiguates.
    """
    candidates = [
        s
        for s in statement_sales
        if s.date == block.settlement_date
        and s.fund == block.fund
        and s.quantity == csv_row.quantity
    ]
    if len(candidates) == 1:
        return candidates[0]
    # Tiebreak by share price
    price_matches = [s for s in candidates if s.share_price_usd == csv_row.price_usd]
    if len(price_matches) == 1:
        return price_matches[0]
    if not candidates:
        raise ValueError(
            f"No statement Sale row found for {block.reference_number} "
            f"(fund={block.fund}, settlement={block.settlement_date}, qty={csv_row.quantity})"
        )
    raise ValueError(
        f"Ambiguous match for {block.reference_number}: {len(candidates)} candidates"
    )


def cost_per_share_within_known_range(sale: StockSale, max_known_fmv: Decimal) -> bool:
    """Defensive check: cost per share should be ≤ known maximum lot FMV.

    If a sale's avg cost exceeds the FMV of the most recent known lot, it may
    contain an unexpected newer (post-2018) lot — abattement assumption needs
    manual review.
    """
    return sale.cost_per_share_usd <= max_known_fmv

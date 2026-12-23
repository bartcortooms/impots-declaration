"""Loss compensation and abattement for form 2074 cadre 11, bloc 1133.

The steps follow the columns of the form:
  A  plus-values of the year's profitable sales
  B  moins-values of the year set off against them    C = A − B
  D  carried-forward moins-values set off             E = C − D  (→ 3VG)
  F  abattement on what is left                                  (→ 3SG)
Losses of the year that exceed the gains go to case 3VH.

Losses may be set off against the plus-values "de votre choix" (notices 2074 and
2074-ABT). We use the gains with the lowest abattement rate first, which keeps
the largest abattement, and spread the loss proportionally within one rate.

The form has 3 slots ("Titres A / B / C"). With N profitable sales:
  N ≤ 3: each sale gets its own slot
  N > 3: the first 2 sales (by date) get their own slots; the rest are summed
         into slot C, with a composition table listing them.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal

from .sales import BracketSlice, StockSale

_ZERO = Decimal(0)


@dataclass(frozen=True)
class SaleResult:
    """One profitable sale after compensation: the content of a 2074-ABT fiche."""

    sale: StockSale
    gross_gain_eur: Decimal        # field 524
    year_loss_eur: Decimal         # part of the year's losses set off here
    prior_loss_eur: Decimal        # part of the carried-forward losses set off here
    brackets: tuple[BracketSlice, ...]  # N04–N06, gains after compensation

    @property
    def net_gain_eur(self) -> Decimal:
        """N02."""
        return self.gross_gain_eur - self.year_loss_eur - self.prior_loss_eur

    @property
    def abattement_eur(self) -> Decimal:
        """N08: sum of the rounded N07 of each bracket."""
        return sum((_round(b.gain_eur * b.rate) for b in self.brackets), _ZERO)


@dataclass(frozen=True)
class AbattementSlot:
    """One slot row of bloc 1133 (Titres A/B/C)."""

    name: str  # 'Titres A' / 'Titres B' / 'Titres C'
    description: str  # composite description if grouped
    results: list[SaleResult]

    @property
    def constituent_sales(self) -> list[StockSale]:
        return [r.sale for r in self.results]

    @property
    def gross_gain_eur(self) -> Decimal:
        """Col. A."""
        return sum((r.gross_gain_eur for r in self.results), _ZERO)

    @property
    def year_loss_eur(self) -> Decimal:
        """Col. B."""
        return sum((r.year_loss_eur for r in self.results), _ZERO)

    @property
    def gain_after_year_losses_eur(self) -> Decimal:
        """Col. C."""
        return self.gross_gain_eur - self.year_loss_eur

    @property
    def prior_loss_eur(self) -> Decimal:
        """Col. D."""
        return sum((r.prior_loss_eur for r in self.results), _ZERO)

    @property
    def total_gain_eur(self) -> Decimal:
        """Col. E."""
        return sum((r.net_gain_eur for r in self.results), _ZERO)

    @property
    def total_abattement_eur(self) -> Decimal:
        """Col. F."""
        return sum((r.abattement_eur for r in self.results), _ZERO)


@dataclass(frozen=True)
class LossImputation:
    """How much of the user-declared carry-forward loss got used this year."""

    prior_losses_declared_eur: Decimal
    imputed_eur: Decimal
    remaining_eur: Decimal     # still carried forward (2074 cadre 12)


@dataclass(frozen=True)
class AbattementGrouping:
    slots: list[AbattementSlot]
    results: list[SaleResult]      # every profitable sale, by date
    year_losses_eur: Decimal       # all losses of the year (cadre 9, col. MV)
    unused_year_loss_eur: Decimal  # case 3VH
    loss_imputation: LossImputation

    @property
    def gross_gain_eur(self) -> Decimal:
        """Plus-values before any compensation (cadre 9, col. PV)."""
        return sum((r.gross_gain_eur for r in self.results), _ZERO)

    @property
    def total_gain_eur(self) -> Decimal:
        """Total of col. E → case 3VG."""
        return sum((r.net_gain_eur for r in self.results), _ZERO)

    @property
    def total_abattement_eur(self) -> Decimal:
        """Total of col. F → case 3SG."""
        return sum((r.abattement_eur for r in self.results), _ZERO)

    @property
    def fiches(self) -> list[SaleResult]:
        """Sales that need a 2074-ABT fiche: those with an abattement."""
        return [r for r in self.results if r.abattement_eur > 0]


def _round(value: Decimal) -> Decimal:
    return value.quantize(Decimal(1), rounding=ROUND_HALF_UP)


def group_sales(
    sales: list[StockSale],
    prior_losses_eur: Decimal = _ZERO,
) -> AbattementGrouping:
    """Set off losses, compute the abattement and fill the 3 bloc-1133 slots."""
    by_date = sorted(sales, key=lambda s: s.execution_date)
    results = [
        SaleResult(s, s.gain_eur, _ZERO, _ZERO, tuple(s.gain_slices))
        for s in by_date
        if s.gain_eur > 0
    ]
    year_losses = -sum((s.gain_eur for s in by_date if s.gain_eur < 0), _ZERO)
    prior_losses = max(_round(prior_losses_eur), _ZERO)

    results, unused_year = _set_off(results, year_losses, "year_loss_eur")
    results, unused_prior = _set_off(results, prior_losses, "prior_loss_eur")

    return AbattementGrouping(
        slots=_slots(results),
        results=results,
        year_losses_eur=year_losses,
        unused_year_loss_eur=unused_year,
        loss_imputation=LossImputation(
            prior_losses_declared_eur=prior_losses,
            imputed_eur=prior_losses - unused_prior,
            remaining_eur=unused_prior,
        ),
    )


def _set_off(
    results: list[SaleResult], loss: Decimal, field: str
) -> tuple[list[SaleResult], Decimal]:
    """Deduct `loss` from the brackets, lowest rate first; return the unused part."""
    brackets = [list(r.brackets) for r in results]
    used = [_ZERO] * len(results)
    for rate in sorted({b.rate for bs in brackets for b in bs}):
        cells = [(i, j) for i, bs in enumerate(brackets) for j, b in enumerate(bs) if b.rate == rate]
        gains = [brackets[i][j].gain_eur for i, j in cells]
        part = min(loss, sum(gains, _ZERO))
        for (i, j), cut in zip(cells, _spread(part, gains)):
            brackets[i][j] = replace(brackets[i][j], gain_eur=brackets[i][j].gain_eur - cut)
            used[i] += cut
        loss -= part
    return [
        replace(r, brackets=tuple(bs), **{field: u})
        for r, bs, u in zip(results, brackets, used)
    ], loss


def _spread(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split a whole amount proportionally into whole euros that sum exactly."""
    weight_sum = sum(weights, _ZERO)
    if not weight_sum:
        return [_ZERO] * len(weights)
    exact = [total * w / weight_sum for w in weights]
    shares = [Decimal(int(x)) for x in exact]
    by_remainder = sorted(range(len(weights)), key=lambda i: shares[i] - exact[i])
    for i in by_remainder[: int(total - sum(shares, _ZERO))]:
        shares[i] += 1
    return shares


def _slots(results: list[SaleResult]) -> list[AbattementSlot]:
    groups = [[r] for r in results] if len(results) <= 3 else [
        [results[0]], [results[1]], results[2:]
    ]
    return [
        AbattementSlot(name=f"Titres {letter}", description=_describe(group), results=group)
        for letter, group in zip("ABC", groups)
    ]


def _describe(group: list[SaleResult]) -> str:
    if len(group) == 1:
        return group[0].sale.description
    tickers = sorted({r.sale.fund.split(" - ")[0] for r in group})
    return f"Actions {' + '.join(tickers)} (groupé)"

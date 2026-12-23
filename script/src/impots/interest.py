"""Interest on cash held at a foreign broker: form 2047 section 230, case 2TR.

Interest paid by an Irish broker is taxable only in France (notice 2047: "IRLANDE
int. c/"), so there is no tax credit for the 20 % withheld in Ireland. It goes on
line 250, net of that tax (notice 2047, "220, 250"). The Irish tax can be claimed
back from Ireland, not in France.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from .fx import FxRates


@dataclass(frozen=True)
class InterestPayment:
    date: date
    currency: str  # 'USD' or 'EUR'
    gross: Decimal
    withholding: Decimal
    broker: str


@dataclass(frozen=True)
class InterestLine:
    payment: InterestPayment
    fx_rate: Decimal

    @property
    def net_eur(self) -> Decimal:
        return (self.payment.gross - self.payment.withholding) * self.fx_rate

    @property
    def withholding_eur(self) -> Decimal:
        return self.payment.withholding * self.fx_rate


@dataclass(frozen=True)
class Form2047Interest:
    lines: tuple[InterestLine, ...] = ()

    @property
    def field_250(self) -> int:
        """Interest without tax credit, = lines 251 and 252 → case 2TR."""
        total = sum((line.net_eur for line in self.lines), Decimal(0))
        return int(total.quantize(Decimal(1), rounding=ROUND_HALF_UP))

    @property
    def withholding_eur(self) -> Decimal:
        return sum((line.withholding_eur for line in self.lines), Decimal(0))


def build_interest(payments: list[InterestPayment], fx: FxRates) -> Form2047Interest:
    return Form2047Interest(
        tuple(
            InterestLine(p, Decimal(1) if p.currency == "EUR" else fx.rate(p.date))
            for p in sorted(payments, key=lambda p: p.date)
        )
    )

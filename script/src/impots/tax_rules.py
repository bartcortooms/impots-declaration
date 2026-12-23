"""Year-dependent tax rules, keyed by income year (année des revenus).

Income year N is declared in spring N+1. Review once a year, when the forms
are published (usually April); see notes.md → "Yearly review".
"""

from __future__ import annotations

from datetime import date

# Income year of the forms/ and notices/ PDFs that the layout, box numbers,
# page references and the 17,6 % US rate were checked against.
FORMS_INCOME_YEAR = 2025

# Titres acquired on or after this date never get the abattement pour durée de
# détention, however long they are held (CGI art. 150-0 D; notice 2074-ABT p. 1).
ABATTEMENT_ACQUISITION_CUTOFF = date(2018, 1, 1)

# Loi de finances pour 2026, art. 126, I-3°: the 2OP option is no longer
# irrevocable, from the income tax due for 2026 onwards.
OPTION_BAREME_REVOCABLE_FROM = 2026


def option_bareme_revocable(income_year: int) -> bool:
    return income_year >= OPTION_BAREME_REVOCABLE_FROM


def forms_unverified(income_year: int) -> bool:
    """True when the bundled forms predate the year being declared."""
    return income_year > FORMS_INCOME_YEAR

"""Write the 5 output CSVs + audit.txt for a year's declaration."""

from __future__ import annotations

import csv
from decimal import Decimal
from pathlib import Path

from .abattement import AbattementGrouping
from .dividends import DividendLine, Form2047Section200, totals_per_broker
from .interest import Form2047Interest
from .sales import StockSale, abattement_rate_for_lot
from .tax_rules import FORMS_INCOME_YEAR, forms_unverified


def _fmt(d: Decimal | int | None, places: int | None = None) -> str:
    if d is None:
        return ""
    if places is None:
        return str(d)
    return f"{float(d):.{places}f}"


def _fmt_date(d) -> str:
    return d.isoformat()


def write_stock_sales(path: Path, sales: list[StockSale]) -> None:
    """Per-sale audit view: one row per sale, all USD + EUR values."""
    with open(path, "w", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow([
            "Settlement date", "Order number", "Broker", "Plan", "Quantity",
            "Sell price USD", "Cost basis USD", "Cost/share USD",
            "Gain USD",
            "FX rate (USD→EUR)",
            "Sell price EUR/share", "Total sell EUR",
            "Cost/share EUR", "Total cost EUR",
            "Gain EUR", "Abattement rate", "Abattement EUR (before losses)",
        ])
        for s in sales:
            writer.writerow([
                _fmt_date(s.cession_date),
                s.order_number,
                s.broker,
                s.label,
                s.quantity,
                _fmt(s.sell_price_usd_per_share, 2),
                _fmt(s.cost_basis_usd, 2),
                _fmt(s.cost_per_share_usd, 4),
                _fmt(s.gain_usd, 2),
                _fmt(s.fx_rate, 6),
                _fmt(s.sell_price_eur_per_share, 2),
                _fmt(s.total_sell_eur, 0),
                _fmt(s.cost_per_share_eur, 2),
                _fmt(s.total_cost_eur, 0),
                _fmt(s.gain_eur, 0),
                " + ".join(_fmt(b.rate, 2) for b in s.bracket_split),
                _fmt(s.abattement_eur, 0),
            ])


def write_form_2074_fields(path: Path, sales: list[StockSale]) -> None:
    """Per-sale form 2074 cadre 5 § 510 fields, in the order entered.

    Includes the typically-zero fee fields (F517, F522) and the form's computed
    subtotals (F518, F523) so the output maps 1-to-1 to the form.
    """
    with open(path, "w", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow([
            "F511 Nommez les titres",
            "F512 Date de la cession",
            "F514 Valeur unitaire de cession EUR",
            "F515 Nombre de titres",
            "F516 Montant global EUR (514×515)",
            "F517 Frais de cession EUR",
            "F518 Prix de cession net EUR (516−517)",
            "F520 Prix d'acquisition unitaire EUR",
            "F521 Prix d'acquisition global EUR",
            "F522 Frais d'acquisition EUR",
            "F523 Prix de revient EUR (521+522)",
            "F524 Résultat EUR (518−523)",
        ])
        for s in sales:
            writer.writerow([
                s.description,
                s.cession_date.strftime("%d/%m/%Y"),
                _fmt(s.sell_price_eur_per_share, 2),
                s.quantity,
                _fmt(s.total_sell_eur, 0),
                _fmt(s.frais_cession_eur, 0),
                _fmt(s.prix_cession_net_eur, 0),
                _fmt(s.cost_per_share_eur, 2),
                _fmt(s.total_cost_eur, 0),
                _fmt(s.frais_acquisition_eur, 0),
                _fmt(s.prix_revient_eur, 0),
                _fmt(s.gain_eur, 0),
            ])


def fiche_letter(index: int) -> str:
    """Spreadsheet-style label: A … Z, AA, AB, …"""
    label = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        label = chr(ord("A") + rest) + label
    return label


def write_form_2074_abt_fiche(path: Path, grouping: AbattementGrouping) -> None:
    """Entries for the fiche 2074-ABT helper: one per sale with an abattement.

    The fiche has 2 slots per page and supports unlimited pages, so no grouping
    is needed at this stage. The N08 (abattement) output of each slot feeds
    bloc 1133 of form 2074.

    Field mapping (notice 2074-ABT page 2):
      N01 = description of the security
      N02 = plus-value after losses are set off
      N03 = number of titres sold
      N04 / N05 = titres and plus-value per holding-period bracket
      N07 = N06 × N05 (computed, shown with decimal)
      N08 = round-half-up(N07) — final abattement entered on form 2074 bloc 1133

    A sale whose lots fall in several brackets gets one row per bracket; N08
    is the total for the sale and is only written on its first row.
    """
    with open(path, "w", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow([
            "Slot", "N01 Désignation",
            "N02 Plus-value EUR", "N03 Nombre titres", "N04 Titres bracket",
            "N05 Plus-value bracket EUR", "N06 Rate", "N07 Abattement (brut)",
            "N08 Abattement (arrondi)",
        ])
        for i, r in enumerate(grouping.fiches):
            for j, b in enumerate(r.brackets):
                writer.writerow([
                    f"Titre {fiche_letter(i)}",
                    r.sale.description,
                    _fmt(r.net_gain_eur, 0),
                    r.sale.quantity,
                    b.quantity,
                    _fmt(b.gain_eur, 0),
                    _fmt(b.rate, 2),
                    _fmt(b.rate * b.gain_eur, 2),
                    _fmt(r.abattement_eur, 0) if j == 0 else "",
                ])


def write_form_2074_bloc1133(path: Path, grouping: AbattementGrouping) -> None:
    """Form 2074 cadre 11 bloc 1133 — the 3-slot compensation table, columns A–F.

    Each line aggregates one or more profitable sales. Losing sales appear only
    through the losses set off in column B, or in case 3VH if unused.
    """
    with open(path, "w", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow([
            "Slot", "Description", "Sales in slot",
            "A Plus-value EUR", "B Moins-values de l'année", "C (A−B)",
            "D Moins-values antérieures", "E (C−D)", "F Abattement EUR",
        ])
        for slot in grouping.slots:
            constituents = "; ".join(
                f"{s.cession_date.isoformat()} {s.label} qty={s.quantity}"
                for s in slot.constituent_sales
            )
            writer.writerow([
                slot.name,
                slot.description,
                constituents,
                _fmt(slot.gross_gain_eur, 0),
                _fmt(slot.year_loss_eur, 0),
                _fmt(slot.gain_after_year_losses_eur, 0),
                _fmt(slot.prior_loss_eur, 0),
                _fmt(slot.total_gain_eur, 0),
                _fmt(slot.total_abattement_eur, 0),
            ])
        writer.writerow([])
        writer.writerow([
            "Totaux", "Sum of all slots", f"{len(grouping.results)} sales total",
            "", "", "", "",
            _fmt(grouping.total_gain_eur, 0),
            _fmt(grouping.total_abattement_eur, 0),
        ])
        writer.writerow([])
        writer.writerow(["Report to:", "case 3VG", _fmt(grouping.total_gain_eur, 0)])
        writer.writerow(["Report to:", "case 3SG", _fmt(grouping.total_abattement_eur, 0)])
        writer.writerow(["Report to:", "case 3VH", _fmt(grouping.unused_year_loss_eur, 0)])


def write_dividends_raw(path: Path, lines: list[DividendLine]) -> None:
    """Per-payment audit view of dividends."""
    with open(path, "w", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow([
            "Payment date", "Broker", "Fund",
            "Gross USD", "Withholding USD", "Net USD",
            "FX rate (USD→EUR)",
            "Gross EUR", "Withholding EUR", "Net EUR",
        ])
        for line in lines:
            writer.writerow([
                _fmt_date(line.payment.date),
                line.payment.broker,
                line.payment.fund,
                _fmt(line.gross_usd, 2),
                _fmt(line.withholding_usd, 2),
                _fmt(line.net_usd, 2),
                _fmt(line.fx_rate, 6),
                _fmt(line.gross_eur, 2),
                _fmt(line.withholding_eur, 2),
                _fmt(line.net_eur, 2),
            ])


def write_form_2047(
    path: Path, form: Form2047Section200, interest: Form2047Interest = Form2047Interest()
) -> None:
    """Aggregated single-country (États-Unis) entry for form 2047 section 200."""
    with open(path, "w", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow([
            "F202 Pays",
            "F203 Montant net encaissé (EUR)",
            "F204 Taux applicable %",
            "F205 Résultat (=203×204%)",
            "F206 Impôt supporté à l'étranger (EUR)",
            "F207 Crédit d'impôt retenu (=min(205,206))",
            "F208 Revenus crédit d'impôt inclus (=203+207)",
            "F220 Revenus sans crédit d'impôt",
            "F221 Total dividendes imposables (=208+210+220)",
            "F222 dont éligibles abattement 40% (→2DC)",
            "F223 dont autres revenus distribués (→2TS)",
            "F224 dont non côtés PEA/PEA-PME (→2FU)",
        ])
        writer.writerow([
            form.country,
            form.field_203,
            _fmt(form.field_204, 1),
            form.field_205,
            form.field_206,
            form.field_207,
            form.field_208,
            form.field_220,
            form.field_221,
            form.field_222,
            form.field_223,
            form.field_224,
        ])
        writer.writerow([])
        writer.writerow(["F250 Intérêts sans crédit d'impôt (=251, 252 →2TR)", interest.field_250])
        writer.writerow([])
        writer.writerow(["Audit (USD source totals)"])
        writer.writerow(["Total gross dividends USD", _fmt(form.total_gross_usd, 2)])
        writer.writerow(["Total withholding USD", _fmt(form.total_withholding_usd, 2)])
        writer.writerow(["Total net USD", _fmt(form.total_net_usd, 2)])


def write_audit(
    path: Path,
    *,
    year: int,
    sales: list[StockSale],
    dividend_lines: list[DividendLine],
    form_2047: Form2047Section200,
    grouping: AbattementGrouping,
    interest: Form2047Interest = Form2047Interest(),
    draft: bool = False,
    fx_source: str = "ECB historical reference rates (mirrored by Banque de France)",
) -> None:
    """Human-readable audit summary."""
    lines: list[str] = []
    lines.append(f"# Tax declaration audit — fiscal year {year}")
    if draft:
        lines.append("DRAFT — made from partial-year statements. Do not file from it.")
    lines.append("")
    lines.append(f"FX rate source: {fx_source}")
    lines.append("")
    lines.append("## Stock sales")
    lines.append(f"  Sales: {len(sales)}")
    total_gain_usd = sum((s.gain_usd for s in sales), Decimal(0))
    total_gain_eur = sum((s.gain_eur for s in sales), Decimal(0))
    lines.append(f"  Total gain USD: ${total_gain_usd:,.2f}")
    lines.append(f"  Total gain EUR (cadre 5 § 510, gains − losses): €{total_gain_eur:,.0f}")
    imp = grouping.loss_imputation
    lines.append(f"    Plus-values (cadre 9 PV):             €{grouping.gross_gain_eur:,.0f}")
    lines.append(f"    Moins-values (cadre 9 MV):            €{grouping.year_losses_eur:,.0f}")
    lines.append(f"    Moins-values antérieures imputées:    €{imp.imputed_eur:,.0f}")
    lines.append(f"  3VG (bloc 1133 col. E):                 €{grouping.total_gain_eur:,.0f}")
    lines.append(f"  3SG (bloc 1133 col. F):                 €{grouping.total_abattement_eur:,.0f}")
    lines.append(f"  3VH (unused losses of the year):        €{grouping.unused_year_loss_eur:,.0f}")
    net_taxable = grouping.total_gain_eur - grouping.total_abattement_eur
    rates = sorted({b.rate for s in sales for b in s.bracket_split})
    rate_str = ", ".join(f"{int(r*100)}%" for r in rates)
    lines.append(f"  Rate(s) applied: {rate_str if rate_str else 'n/a'}")
    lines.append(f"  Net taxable plus-value EUR (3VG − 3SG, with 2OP): €{net_taxable:,.2f}")
    lines.append("")
    if imp.prior_losses_declared_eur > 0:
        lines.append("## Moins-values imputées avant abattement")
        lines.append(f"  Moins-values antérieures déclarées:   €{imp.prior_losses_declared_eur:,.0f}")
        lines.append(f"  Imputées cette année:                 €{imp.imputed_eur:,.0f}")
        if imp.remaining_eur > 0:
            lines.append(
                f"  Solde restant reportable:             €{imp.remaining_eur:,.0f}"
            )
            lines.append(f"    → à reporter au cadre 12 du 2074 ({year - 9}-{year}, par année — limite 10 ans).")
        lines.append(f"  Plus-value nette (base abattement):   €{grouping.total_gain_eur:,.0f}")
        lines.append("")
        lines.append("  NB: 3VH (form 2042) = moins-value de l'année SEULEMENT, pas le report")
        lines.append("      antérieur. Les pertes antérieures se suivent par année d'origine")
        lines.append(f"      au cadre 10 du 2074 ({year - 10}-{year - 1}), aging à 10 ans (notice 2042 p. 15).")
        lines.append("")
    lines.append("## Abattement grouping (Form 2074-ABT line 1133)")
    for slot in grouping.slots:
        n = len(slot.constituent_sales)
        lines.append(f"  {slot.name}: {slot.description} ({n} sale{'s' if n > 1 else ''})")
        if slot.gross_gain_eur != slot.total_gain_eur:
            lines.append(
                f"    gross EUR: €{slot.gross_gain_eur:,.2f} → net EUR: "
                f"€{slot.total_gain_eur:,.2f}  abattement: €{slot.total_abattement_eur:,.0f}"
            )
        else:
            lines.append(
                f"    gain EUR: €{slot.total_gain_eur:,.2f}  "
                f"abattement: €{slot.total_abattement_eur:,.0f}"
            )
    lines.append("")
    # Per-sale FIFO lot attribution (only when prior-year statement reconciliation ran)
    if any(s.lot_breakdown for s in sales):
        lines.append("## Per-sale lot attribution (from the prior-year lots)")
        for s in sales:
            if not s.lot_breakdown:
                continue
            lines.append(f"  {s.order_number}  {s.cession_date}  {s.fund}  qty={s.quantity}")
            for chunk in s.lot_breakdown:
                days_held = (s.cession_date - chunk.acquisition_date).days
                years = days_held / 365.25
                rate = abattement_rate_for_lot(chunk.acquisition_date, s.cession_date)
                fx_note = f" fx={chunk.fx_rate}" if chunk.fx_rate is not None else ""
                lines.append(
                    f"    lot {chunk.acquisition_date} qty={chunk.shares:>4} "
                    f"cost/share=${chunk.cost_per_share_usd:.4f}{fx_note}  "
                    f"held {years:.2f}y → {int(rate*100)}%"
                )
        lines.append("")
    lines.append("## Dividends")
    lines.append(f"  Payments: {len(dividend_lines)}")
    lines.append(f"  Total gross USD: ${form_2047.total_gross_usd:,.2f}")
    lines.append(f"  Total withholding USD: ${form_2047.total_withholding_usd:,.2f}")
    lines.append(f"  Total net USD: ${form_2047.total_net_usd:,.2f}")
    lines.append(f"  Form 2047 entry (États-Unis): "
                 f"F203={form_2047.field_203}  F206={form_2047.field_206}  "
                 f"F207={form_2047.field_207}  F208={form_2047.field_208}")
    lines.append("")
    if interest.lines:
        lines.append("## Interest")
        lines.append(f"  2TR (form 2047 line 250): €{interest.field_250}")
        lines.append(f"  Foreign tax withheld, already deducted, no credit: €{interest.withholding_eur:,.2f}")
        lines.append("")
    lines.append("## Cross-checks (one 1042-S per broker)")
    for broker, gross, withheld in totals_per_broker(dividend_lines):
        lines.append(f"  {broker}: Box 2 (gross income) ≈ ${gross:,.2f}, Box 7a (withholding) ≈ ${withheld:,.2f}")
    lines.append("")
    lines.append("## Caveats")
    if forms_unverified(year):
        lines.append("  * Form layout, box numbers and the US 17.6% rate were checked against the")
        lines.append(f"    revenus {FORMS_INCOME_YEAR} forms. Re-check them against the revenus {year} forms.")
    if any(s.has_post_2018_lots for s in sales):
        lines.append("  * Some sold lots were acquired on or after 2018-01-01: no abattement (0%).")
        lines.append("    The 2074-ABT only covers pre-2018 titres; see the notice before filing.")
    if any(not s.cost_at_acquisition_fx for s in sales):
        lines.append("  * WARNING: without lot dates (no --prior-statement), the acquisition")
        lines.append("    cost is converted at the SALE-date FX rate. The legal rule is the")
        lines.append("    acquisition (vesting) date rate (CE 13/09/2021 n° 443914;")
        lines.append("    BOI-RPPM-PVBMI-20-10-20-20 § 170). F521 / F524 / 3VG / 3SG are")
        lines.append("    therefore approximate. Re-run with --prior-statement.")
    else:
        lines.append("  * FX: acquisition cost converted per lot at the vesting-date rate;")
        lines.append("    sale proceeds at the settlement-date rate (CE 13/09/2021 n° 443914).")
    lines.append("  * Field 520 (prix d'acquisition unitaire) uses weighted average cost")
    lines.append("    across all source lots. The notice 2074 § 510 suggests identifiable")
    lines.append("    titres (lot-tagged shares) could be entered per-lot, which would")
    lines.append("    split multi-lot sales into multiple form lines. The practical")
    lines.append("    taxable result is identical when all lots within a sale qualify for")
    lines.append("    the same abattement rate.")
    lines.append("  * Rounding: F516 / F521 / F524 / Field 1133 use ROUND_HALF_UP to whole")
    lines.append("    euros, matching the fiche 2074-ABT N08 paper-form convention.")
    lines.append("    F514 / F520 use 2 decimals (unit prices).")
    path.write_text("\n".join(lines) + "\n")

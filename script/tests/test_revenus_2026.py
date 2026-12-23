"""Rules that matter from revenus 2026 onwards, plus FX cache freshness."""

from datetime import date
from decimal import Decimal

import pytest

from impots import fx as fx_module
from impots.abattement import group_sales
from impots.dividends import build_form_2047
from impots.fx import FxRates
from impots.output import write_form_2074_abt_fiche
from impots.sales import (
    LotChunk,
    StockSale,
    abattement_rate_for_cutoff,
    abattement_rate_for_lot,
)
from impots.web.render import render_declaration


@pytest.mark.parametrize(
    "acquired,sold,expected",
    [
        (date(2017, 12, 31), date(2026, 1, 2), "0.65"),
        (date(2017, 12, 31), date(2025, 6, 1), "0.50"),
        # Held 8 years, but acquired too late
        (date(2018, 1, 1), date(2026, 6, 1), "0"),
        (date(2020, 1, 1), date(2026, 6, 1), "0"),
    ],
)
def test_lot_rate_respects_2018_cutoff(acquired, sold, expected):
    assert abattement_rate_for_lot(acquired, sold) == Decimal(expected)


@pytest.mark.parametrize(
    "cutoff,expected",
    [(date(2018, 1, 1), "0.65"), (date(2018, 1, 2), "0"), (date(2017, 1, 1), "0.65")],
)
def test_cutoff_rate(cutoff, expected):
    assert abattement_rate_for_cutoff(cutoff, date(2026, 6, 1)) == Decimal(expected)


def _mixed_sale() -> StockSale:
    return StockSale(
        execution_date=date(2026, 6, 1),
        order_number="O1",
        plan="RSU",
        fund="X - NASDAQ",
        quantity=100,
        sell_price_usd_per_share=Decimal("100"),
        cost_basis_usd=Decimal("2000"),
        fx_rate=Decimal("1"),
        lot_breakdown=(
            LotChunk(date(2016, 1, 1), 60, Decimal("20"), Decimal("1")),
            LotChunk(date(2018, 3, 1), 40, Decimal("20"), Decimal("1")),
        ),
    )


def _render(tmp_path, year, sales):
    path = tmp_path / "d.html"
    render_declaration(
        year=year, sales=sales, dividend_lines=[], form_2047=build_form_2047([]),
        bloc1133=group_sales(sales), output_path=path,
    )
    return path.read_text()


def test_mixed_lots_are_split_in_outputs(tmp_path):
    sale = _mixed_sale()
    assert sale.abattement_eur == Decimal("3120")  # 4800 × 65 %, nothing on 3200
    csv_path = tmp_path / "fiche.csv"
    write_form_2074_abt_fiche(csv_path, group_sales([sale]))
    rows = csv_path.read_text().splitlines()[1:]
    assert [r.split(",")[5:] for r in rows] == [
        ["4800", "0.65", "3120.00", "3120"],
        ["3200", "0.00", "0.00", ""],
    ]
    html = _render(tmp_path, 2026, [sale])
    assert "4 800" in html and "3 200" in html
    assert "aucun abattement, quelle que soit" in html
    # The lot table must agree: 65 % for the 2016 lot, 0 % for the 2018 one.
    lots = html.split('class="lot-breakdown-table"')[1].split("</table>")[0]
    assert "65 %" in lots.split("01 Mar 2018")[0]
    assert "65 %" not in lots.split("01 Mar 2018")[1]


def test_2op_wording_and_form_warning_depend_on_year(tmp_path):
    old, new = (_render(tmp_path, y, []) for y in (2025, 2026))
    assert "<strong>irrévocable</strong>" in old and "plus irrévocable" not in old
    assert "plus irrévocable" in new and "<strong>irrévocable</strong>" not in new
    assert "formulaires des revenus 2025" in new
    assert "formulaires des revenus 2025" not in old


def test_stale_cache_is_refreshed_once(monkeypatch):
    calls = []
    fresh = {date(2026, 5, 14): Decimal("0.85"), date(2026, 12, 15): Decimal("0.93")}
    monkeypatch.setattr(fx_module, "_load_cache", lambda: {date(2026, 5, 14): Decimal("0.85")})
    monkeypatch.setattr(fx_module, "_fetch_ecb_history", lambda: calls.append(1) or dict(fresh))
    monkeypatch.setattr(fx_module, "_save_cache", lambda rates: None)
    fx = FxRates.load()
    assert fx.rate(date(2026, 5, 14)) == Decimal("0.85")
    assert calls == []
    assert fx.rate(date(2026, 12, 15)) == Decimal("0.93")
    with pytest.raises(ValueError):
        fx.rate(date(2027, 3, 1))
    assert calls == [1]

"""Set-off of the year's losses and carried-forward losses (bloc 1133)."""

import re
from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from impots.abattement import group_sales
from impots.dividends import build_form_2047
from impots.output import write_audit, write_form_2074_abt_fiche, write_form_2074_bloc1133
from impots.sales import LotChunk, StockSale
from impots.web.render import render_declaration


def _sale(gain, rate="0.65", day=1) -> StockSale:
    return StockSale(
        execution_date=date(2026, 6, day),
        order_number=f"S{gain}",
        plan="RSU",
        fund="X - NASDAQ",
        quantity=1,
        sell_price_usd_per_share=D(max(gain, 0)),
        cost_basis_usd=D(max(-gain, 0)),
        fx_rate=D(1),
        abattement_rate=D(rate),
    )


def _section(html: str, section_id: str) -> str:
    text = html.split(f'id="{section_id}"')[1].split("</section>")[0]
    text = re.sub(r"<[^>]+>", " ", text).replace("&nbsp;", " ")
    return re.sub(r"\s+", " ", text)


def _render(tmp_path, sales, prior=D(0)) -> str:
    path = tmp_path / "d.html"
    render_declaration(
        year=2026, sales=sales, dividend_lines=[], form_2047=build_form_2047([]),
        bloc1133=group_sales(sales, prior), output_path=path,
    )
    return path.read_text()


def test_net_loss_goes_to_3vh(tmp_path):
    g = group_sales([_sale(-4000), _sale(1000)], D(500))
    assert (g.total_gain_eur, g.total_abattement_eur, g.unused_year_loss_eur) == (0, 0, 3000)
    assert (g.gross_gain_eur, g.year_losses_eur) == (1000, 4000)
    assert g.loss_imputation.remaining_eur == 500  # no gain left to use it on
    html = _render(tmp_path, [_sale(-4000), _sale(1000)])
    assert "3 000 3VH" in _section(html, "form-2042-pv")
    assert "903 MV = 4 000" in _section(html, "form-2074-recap")


def test_loss_uses_lowest_rate_gains_first():
    g = group_sales([_sale(10000), _sale(3000, "0", 2), _sale(-4000, "0", 3)])
    assert g.total_gain_eur == 9000
    assert g.total_abattement_eur == 5850  # 65 % of 10000 − 1000
    assert [r.year_loss_eur for r in g.results] == [1000, 3000]


def test_abattement_never_exceeds_net_gain():
    g = group_sales([_sale(10000), _sale(-9000, "0", 2)])
    assert (g.total_gain_eur, g.total_abattement_eur) == (1000, 650)


@pytest.mark.parametrize("loss", [1, 10, 17, 33, 59, 60, 61])
@pytest.mark.parametrize("gains", [(1, 1, 12), (7, 20, 33), (1, 2, 3, 4, 50)])
def test_set_off_is_exact(gains, loss):
    g = group_sales([_sale(x, day=i + 1) for i, x in enumerate(gains)], D(loss))
    assert g.total_gain_eur == max(sum(gains) - loss, 0)
    assert all(r.net_gain_eur >= 0 for r in g.results)
    assert g.loss_imputation.imputed_eur + g.loss_imputation.remaining_eur == loss


def test_prior_losses_are_consistent_across_the_report(tmp_path):
    sales = [_sale(10000)]
    html = _render(tmp_path, sales, D(3000))
    assert "Titres A 10 000 10 000 3 000 7 000 4 550" in _section(html, "bloc-1133")
    assert "4 550 €" in _section(html, "audit")
    assert "6 500 €" not in _section(html, "audit").split("Détail par cession")[0]
    assert "N08 = 4 550" in _section(html, "fiche-2074-abt")
    recap = _section(html, "form-2074-recap")
    assert "Vous avez indiqué 3 000" in recap and "laissez toutes" not in recap
    assert "pertes antérieures reportables À cocher" in _section(html, "form-2074-gateway")


def test_lot_sold_at_a_loss_inside_a_profitable_sale():
    sale = replace(
        _sale(0), quantity=20, sell_price_usd_per_share=D(100), cost_basis_usd=D(1300),
        lot_breakdown=(
            LotChunk(date(2016, 1, 1), 10, D(10), D(1)),   # +900 at 65 %
            LotChunk(date(2019, 1, 1), 10, D(120), D(1)),  # −200 at 0 %
        ),
    )
    assert sale.gain_eur == 700
    assert [(s.rate, s.gain_eur) for s in sale.gain_slices] == [(D("0.65"), 700), (0, 0)]
    assert sale.abattement_eur == 455


def test_more_than_26_sales(tmp_path):
    g = group_sales([_sale(10 + i) for i in range(28)])
    write_form_2074_abt_fiche(tmp_path / "f.csv", g)
    write_form_2074_bloc1133(tmp_path / "b.csv", g)
    rows = (tmp_path / "f.csv").read_text().splitlines()
    assert rows[27].startswith("Titre AA,")
    write_audit(tmp_path / "a.txt", year=2026, sales=[], dividend_lines=[],
                form_2047=build_form_2047([]), grouping=g)


@pytest.mark.parametrize("plan", ["RSU", "Restricted Stock Units Class A"])
def test_description_fits_the_form(plan):
    text = replace(_sale(1), plan=plan).description
    assert len(text) <= 30 and text.endswith(" - MSSB")

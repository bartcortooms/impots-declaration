"""Input files that are incomplete, odd or for the wrong year."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from impots import cli, statement as st, withdrawals as wd
from impots.lot_attribution import attribute_sales, compute_consumed_lots
from impots.sales import LotChunk, apply_lot_breakdown, build_sales, settles_next_year

FUND = "X - NASDAQ"


class _Page:
    def __init__(self, *tables, text=""):
        self._tables, self._text = tables, text

    def extract_tables(self):
        return list(self._tables)

    def extract_text(self):
        return self._text


def _fund(name=FUND):
    return [f"Fund: {name}"] + [None] * 7


def _row(day, kind, cash="", qty="", price="", book=""):
    return [day, kind, "Employee", cash, qty, price, book, ""]


class _Fx:
    def rate(self, day):
        return D(1)


def test_activity_continues_across_pages():
    pages = [
        _Page([_fund(), _row("17-Mar-2026", "Dividend (Cash)", "$100.00")]),
        _Page([
            ["Entry Date", "Activity", "", "", "", "", "", ""],
            _row("17-Mar-2026", "IRS Nonresident Alien\nWithholding", "$-15.00"),
            _row("20-Mar-2026", "Sale", "", "-10.5", "$5.00", "$-20.00"),
        ]),
    ]
    sales, dividends = st._parse_activity(pages)
    assert [(d.fund, d.gross_usd, d.withholding_usd) for d in dividends] == [(FUND, 100, 15)]
    assert [(s.fund, s.quantity) for s in sales] == [(FUND, D("10.5"))]


def test_dividend_without_withholding_is_kept():
    _, dividends = st._parse_activity([_Page([
        _fund(),
        _row("17-Mar-2026", "Dividend (Cash)", "$100.00"),
        _row("17-Jun-2026", "Dividend (Cash)", "$110.00"),
        _row("17-Jun-2026", "IRS Nonresident Alien Withholding", "$-16.50"),
        _row("17-Sep-2026", "Dividend (Cash)", "$120.00"),
        _fund("Y - NYSE"),
        _row("18-Sep-2026", "Dividend (Cash)", "$130.00"),
    ])])
    assert [(d.gross_usd, d.withholding_usd) for d in dividends] == [
        (100, 0), (110, D("16.5")), (120, 0), (130, 0),
    ]


def test_missed_rows_are_an_error():
    page = _Page(text="17-Mar-2026 Dividend (Cash) Employee $100.00")
    with pytest.raises(ValueError, match="1 dividends, but 0"):
        st._check_nothing_missed([page], [], [])


def test_holdings_on_any_page_and_exchange():
    def lot(fund, lot_id):
        return [fund, "25-Sep-2015", lot_id, "Long Term", "$1", "$100.00", "$10.00", "10", "$1", "$1"]

    lots = st._parse_holdings([_Page([lot(FUND, "1")]), _Page([lot("Y - NYSE", "2")])])
    assert [(l.fund, l.shares) for l in lots] == [(FUND, 10), ("Y - NYSE", 10)]


HEADER = "Execution Date,Order Number,Plan,Type,Order Status,Price,Quantity,Net Amount\n"


def test_csv_with_bom(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text(HEADER + "12-Feb-2026,A,RSU,Sale,Complete,$1.00,-5.0,$5\n", encoding="utf-8-sig")
    assert len(wd.parse(path)) == 1


def test_csv_with_wrong_columns(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text("Date,Qty\n12-Feb-2026,5\n")
    with pytest.raises(ValueError, match="missing column"):
        wd.parse(path)


def _statement(qty=D("10.9"), year=2026):
    return st.Statement(
        period_start=date(year, 1, 1), period_end=date(year, 12, 31), lots=[],
        sales=[st.Sale(date(2026, 2, 3), FUND, qty, D(100), D(109))], dividends=[],
        withdrawals=[st.WithdrawalBlock(date(2026, 2, 2), "A", FUND, date(2026, 2, 3), qty, None)],
    )


def _csv_row(qty=D("10.9")):
    return wd.WithdrawalRow(date(2026, 2, 2), "A", "RSU", "", D(100), qty, D(1090))


def test_sale_missing_from_csv_is_an_error():
    with pytest.raises(ValueError, match="missing from the sales CSV"):
        build_sales(withdrawals=[], statement=_statement(), fx=_Fx())


def test_fractional_shares_are_kept():
    sales = build_sales(withdrawals=[_csv_row()], statement=_statement(), fx=_Fx())
    assert (sales[0].quantity, sales[0].total_sell_eur) == (D("10.9"), 1090)
    prior = [st.Lot(FUND, date(2015, 1, 1), "1", D(200), D(10), 20)]
    now = [st.Lot(FUND, date(2015, 1, 1), "1", D(91), D(10), D("9.1"))]
    [a] = attribute_sales(sales=sales, consumed_lots=compute_consumed_lots(prior, now))
    [sale] = apply_lot_breakdown(sales, {"A": tuple(a.chunks)}, _Fx())
    assert sale.total_cost_eur == 109


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    """Run the CLI for 2026 on a data dir, with the PDF parser stubbed."""
    def _run(statements, *args):
        for year in statements:
            folder = tmp_path / str(year) / "input"
            folder.mkdir(parents=True)
            (folder / "statement.pdf").touch()
        (tmp_path / "2026/input/s.csv").write_text(
            HEADER + "02-Feb-2026,A,RSU,Sale,Complete,$100.00,-10.9,$1090\n")
        monkeypatch.setattr(cli, "parse_statement", lambda p: statements[int(p.parts[-3])])
        monkeypatch.setattr(cli.FxRates, "load", lambda refresh=False: _Fx())
        monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
        code = cli.main(["2026", "-d", str(tmp_path), *args])
        return code, capsys.readouterr().err

    return _run


def test_cli_refuses_wrong_year(run):
    code, err = run({2026: _statement(year=2025)})
    assert code == 1 and "not the full year 2026" in err


def test_cli_same_year_vest(run):
    """The sold lot is in neither statement: clean error, and a way around it."""
    code, err = run({2025: _statement(year=2025), 2026: _statement()})
    assert code == 1 and "--no-prior-statement" in err


def test_cli_no_prior_statement(run):
    code, _ = run({2025: _statement(year=2025), 2026: _statement()},
                  "--no-prior-statement", "--all-acquired-before", "2026-02-01")
    assert code == 0


def test_settlement_date_drives_date_rate_and_bracket():
    class Fx:
        def rate(self, day):
            return {date(2026, 2, 3): D("0.9")}[day]

    [sale] = build_sales(
        withdrawals=[_csv_row()], statement=_statement(), fx=Fx(),
        acquired_before=date(2018, 1, 1),
    )
    assert (sale.execution_date, sale.cession_date) == (date(2026, 2, 2), date(2026, 2, 3))
    assert sale.fx_rate == D("0.9")
    # Eight years are reached on the settlement date, not yet on the trade date.
    lot = LotChunk(date(2016, 2, 3), 1, D(1), D(1))
    sale = replace(sale, execution_date=date(2024, 2, 2), settlement_date=date(2024, 2, 3),
                   lot_breakdown=(lot,))
    assert sale.bracket_split[0].rate == D("0.65")


@pytest.mark.parametrize(
    "traded,settled,expected",
    [
        (date(2026, 12, 31), date(2027, 1, 4), True),
        (date(2026, 12, 31), None, True),  # no block in the statement yet
        (date(2026, 12, 29), date(2026, 12, 30), False),
        (date(2026, 6, 1), None, False),   # unknown order: build_sales reports it
    ],
)
def test_year_end_sale(traded, settled, expected):
    blocks = [st.WithdrawalBlock(traded, "A", FUND, settled, D(1), None)] if settled else []
    statement = replace(_statement(), withdrawals=blocks)
    assert settles_next_year(replace(_csv_row(), execution_date=traded), statement) is expected

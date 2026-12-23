"""Interactive Brokers statement, transfers between brokers and draft mode.

All figures are made up.
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from impots import cli, ibkr, statement as st, withdrawals as wd
from impots.fx import FxRates
from impots.interest import build_interest
from impots.lot_attribution import (
    attribute_with_transfers, check_transfers, compute_consumed_lots, read_lots,
)
from impots.sales import StockSale, build_ibkr_sales
from impots.us_settlement import us_settlement_date

HEAD = """\ufeffStatement,Header,Field Name,Field Value
Statement,Data,BrokerName,Interactive Brokers Ireland Limited
Statement,Data,Period,"January 1, 2026 - December 31, 2026"
Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code
"""
SALE = 'Trades,Data,Order,Stocks,USD,ACME,"2026-07-16, 12:14:38",-30,100,99,3000,-1.75,-350,2648.25,0,C;P\n'
TAIL = """Trades,SubTotal,,Stocks,USD,ACME,,-30,,,3000,-1.75,-350,2648.25,0,
Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,,Proceeds,Comm in EUR,,,MTM in EUR,Code
Trades,Data,Order,Forex,USD,EUR.USD,"2026-07-16, 12:18:08","2,600.5",1.15,,-2990,-1.7,,,0,
Transfers,Header,Asset Category,Currency,Symbol,Date,Type,Direction,Xfer Company,Xfer Account,Qty,Xfer Price,Market Value,Realized P/L,Cash Amount,Code
Transfers,Data,Stocks,USD,ACME,2026-06-10,FOP,In,--,X,"1,040",--,1,0,0,
Transfers,Data,Total,,,,,,,,,,1,0,0,
Dividends,Header,Currency,Date,Description,Amount
Dividends,Data,USD,2026-09-14,ACME(US0000000001) Cash Dividend USD 0.10 per Share (Ordinary Dividend),101
Dividends,Data,Total,,,101
Dividends,Data,Total in EUR,,,90
Withholding Tax,Header,Currency,Date,Description,Amount,Code
Withholding Tax,Data,USD,2026-08-05,Withholding @ 20% on Credit Interest for Jul-2026,-2,
Withholding Tax,Data,USD,2026-09-14,ACME(US0000000001) Cash Dividend USD 0.10 per Share - US Tax,-15.15,
Withholding Tax,Data,Total,,,-17.15,
Interest,Header,Currency,Date,Description,Amount
Interest,Data,USD,2026-08-05,USD Credit Interest for Jul-2026,10
Interest,Data,USD,2026-09-03,USD Debit Interest for Aug-2026,-3
Interest,Data,Total,,,7
Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,Cost Price,Cost Basis,Close Price,Value,Unrealized P/L,Code
Open Positions,Data,Summary,Stocks,USD,ACME,"1,010",1,1,1,1,1,1,
Open Positions,Total,,Stocks,USD,,,,,1,,1,1,
Financial Instrument Information,Header,Asset Category,Symbol,Description,Conid,Security ID,Underlying,Listing Exch,Multiplier,Type,Code
Financial Instrument Information,Data,Stocks,ACME,ACME INC,1,US0000000001,ACME,NASDAQ,1,COMMON,
"""
FUND = "ACME - NASDAQ"
FULL = HEAD + SALE + TAIL


class Fx:
    def rate(self, day):
        return D(1)


def _parse(tmp_path, text=FULL):
    path = tmp_path / "ib.csv"
    path.write_text(text, encoding="utf-8")
    return ibkr.parse(path)


def test_parse(tmp_path):
    s = _parse(tmp_path)
    assert (s.period_start, s.period_end) == (date(2026, 1, 1), date(2026, 12, 31))
    [sale] = s.sales
    assert (sale.fund, sale.quantity, sale.price_usd, sale.fee_usd, sale.cost_basis_usd) == (
        FUND, 30, 100, D("1.75"), 350)
    assert (sale.trade_date, sale.settlement_date) == (date(2026, 7, 16), date(2026, 7, 17))
    assert [(d.fund, d.gross_usd, d.withholding_usd, d.broker) for d in s.dividends] == [
        (FUND, 101, D("15.15"), "IBKR")]
    assert [(i.gross, i.withholding) for i in s.interest] == [(10, 2)]  # no debit interest
    assert [(t.fund, t.quantity) for t in s.transfers_in] == [(FUND, 1040)]
    assert s.positions == {FUND: 1010}


@pytest.mark.parametrize("old,new,message", [
    (",-30,100,", ",30,100,", "purchases"),
    ("350,2648.25,0,C;P", "350,2648.25,0,O", "short sales"),
    ("Order,Stocks,USD,ACME,", "Order,Stocks,CAD,ACME,", "not supported"),
    ("Order,Stocks,USD,ACME,", "Order,Equity and Index Options,USD,ACME,", "not supported"),
    ("ACME(US0000000001) Cash Dividend USD 0.10 per Share (Ord", "ACME(FR0000000001) Cash Dividend (Ord", "US shares"),
    ("Cash Dividend USD 0.10 per Share (Ord", "Payment in Lieu of Dividend (Ord", "not supported as a dividend"),
    ("- US Tax", "- NL Tax", "withholding tax not supported"),
    ("FOP,In", "FOP,Out", "Transfers out"),
    ("January 1, 2026 - December 31, 2026", "1 janvier 2026", "in English"),
])
def test_unsupported_input_is_refused(tmp_path, old, new, message):
    assert old in FULL
    with pytest.raises(ValueError, match=message):
        _parse(tmp_path, FULL.replace(old, new))


def test_dividend_correction_is_summed(tmp_path):
    line = "Dividends,Data,USD,2026-09-14,ACME(US0000000001) Cash Dividend USD 0.10 per Share"
    s = _parse(tmp_path, FULL.replace(line, f"{line} (Reversal),-1\n{line}", 1))
    assert s.dividends[0].gross_usd == 100


def test_interest_is_net_of_irish_tax(tmp_path):
    form = build_interest(_parse(tmp_path).interest, Fx())
    assert (form.field_250, form.withholding_eur) == (8, 2)


def test_ibkr_sale_on_the_forms(tmp_path):
    [sale] = build_ibkr_sales(_parse(tmp_path).sales, fx=Fx())
    assert sale.description == "ACME - IBKR"
    assert (sale.frais_cession_eur, sale.gain_eur) == (2, 3000 - 2 - 350)


@pytest.mark.parametrize("trade,settled", [
    (date(2026, 7, 16), date(2026, 7, 17)),
    (date(2026, 7, 17), date(2026, 7, 20)),   # weekend
    (date(2026, 4, 2), date(2026, 4, 6)),     # Good Friday
    (date(2026, 7, 2), date(2026, 7, 6)),     # 4 July on a Saturday
    (date(2026, 10, 9), date(2026, 10, 13)),  # Columbus Day
    (date(2026, 11, 25), date(2026, 11, 27)), # Thanksgiving
    (date(2026, 12, 31), date(2027, 1, 4)),
])
def test_us_settlement(trade, settled):
    assert us_settlement_date(trade) == settled


# Lots and transfers ----------------------------------------------------------

def _lot(lot_id, day, shares, cost):
    return st.Lot(FUND, day, lot_id, D(cost) * shares, D(cost), shares)


LOTS = [
    _lot("1", date(2012, 1, 1), 40, 10),
    _lot("2", date(2013, 1, 1), 60, 20),
    _lot("3", date(2014, 1, 1), 1000, 30),
    _lot("4", date(2019, 1, 1), 50, 40),
]


def _sale(key, day, qty, cost):
    return StockSale(execution_date=day, order_number=key, plan="RSU", fund=FUND, quantity=qty,
                     sell_price_usd_per_share=D(100), cost_basis_usd=D(cost), fx_rate=D(1))


def test_lots_follow_the_cost_and_the_transfer():
    sales = [_sale("new", date(2026, 2, 1), 50, 2000), _sale("mid", date(2026, 3, 1), 60, 1200)]
    transfers = [st.ShareTransfer(date(2026, 6, 10), FUND, 1040, D(30400))]
    # Transferred lots aren't one run once lot 2 is gone from between them.
    found, moved = attribute_with_transfers(
        sales=sales, transfers=transfers, consumed_lots=compute_consumed_lots(LOTS, []))
    assert [(a.order_number, a.chunks[0].acquisition_date.year, a.matched_by_cost) for a in found] == [
        ("new", 2019, True), ("mid", 2013, True)]
    assert [(l.lot_id, l.shares_consumed) for l in moved] == [("1", 40), ("3", 1000)]


def test_guess_never_takes_a_lot_that_another_sale_matches():
    sales = [_sale("odd", date(2026, 2, 1), 40, 999), _sale("old", date(2026, 3, 1), 40, 400)]
    lots = compute_consumed_lots(
        [_lot("1", date(2012, 1, 1), 40, 10), _lot("2", date(2013, 1, 1), 40, 20)], [])
    found, _ = attribute_with_transfers(sales=sales, transfers=[], consumed_lots=lots)
    assert [(a.chunks[0].acquisition_date.year, a.matched_by_cost) for a in found] == [
        (2013, False), (2012, True)]


def test_transfer_must_arrive():
    sent = [st.ShareTransfer(date(2026, 6, 10), FUND, 10, D(1))]
    check_transfers(sent, [replace(sent[0], fund="ACME - ARCA")])
    with pytest.raises(ValueError, match="10 ACME.*none"):
        check_transfers(sent, [])


def test_statement_transfers():
    class Page:
        def extract_tables(self):
            pad = [None] * 7
            return [[
                ["Fund: Cash - USD", *pad],
                ["07-May-2026", "Transfer out", "Employee", "$-831.81", "", "", "", ""],
                ["Fund: " + FUND, *pad],
                ["10-Jun-2026", "Transfer out", "Employee", "", "-1,040", "", "$-30,400.00", ""],
            ]]

    assert st._parse_transfers([Page()]) == [
        st.ShareTransfer(date(2026, 6, 10), FUND, 1040, D(30400))]


CSV = "Execution Date,Order Number,Plan,Type,Order Status,Price,Quantity,Net Amount\n"


def test_transfer_rows_in_the_sales_csv_are_not_sales(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text(CSV + '10-Jun-2026,T,RSU,,Complete,$99.00,"-1,040.00",\n'
                    "11-Feb-2026,S,RSU,Sale,Complete,$100.00,-50.00,$5000\n"
                    "11-Feb-2026,U,RSU,,Complete,$100.00,-50.00,$5000\n")
    assert [r.order_number for r in wd.share_sales(wd.parse(path))] == ["S", "U"]


# Command line ----------------------------------------------------------------

def _statement(year, lots, end=None, **kwargs):
    return st.Statement(
        period_start=date(year, 1, 1), period_end=end or date(year, 12, 31), lots=lots,
        **{"sales": [], "dividends": [], "withdrawals": [], **kwargs})


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    statements = {
        2025: _statement(2025, LOTS),
        2026: _statement(
            2026, [],
            sales=[st.Sale(date(2026, 2, 3), FUND, 110, D(100), D(3200))],
            withdrawals=[st.WithdrawalBlock(date(2026, 2, 2), "S", FUND, date(2026, 2, 3), D(110), None)],
            transfers=[st.ShareTransfer(date(2026, 6, 10), FUND, 1040, D(30400))],
        ),
    }
    monkeypatch.setattr(cli, "parse_statement", lambda p: statements[int(p.parts[-3])])
    monkeypatch.setattr(FxRates, "load", classmethod(lambda cls, refresh=False: Fx()))
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    for year in (2025, 2026, 2027):
        (tmp_path / f"{year}/input").mkdir(parents=True)
    for year in (2025, 2026):
        (tmp_path / f"{year}/input/statement.pdf").touch()
    (tmp_path / "2026/input/s.csv").write_text(
        CSV + "02-Feb-2026,S,RSU,Sale,Complete,$100.00,-110,$11000\n"
        "10-Jun-2026,T,RSU,,Complete,$99.00,-1040,\n")
    (tmp_path / "2026/input/ib.csv").write_text(FULL, encoding="utf-8")

    def _run(year=2026, *args):
        code = cli.main([str(year), "-d", str(tmp_path), *args])
        return code, capsys.readouterr().err, tmp_path / str(year) / "output"

    _run.statements, _run.dir = statements, tmp_path
    return _run


def test_two_brokers_in_one_declaration(run):
    # 3200 = lots 2 (60 × 20) + 4 (50 × 40), which are not adjacent: a guess, reported.
    code, err, out = run()
    assert code == 0 and "no lots match the cost of S" in err
    html = (out / "declaration.html").read_text()
    assert "BROUILLON" not in html and "ACME - IBKR" in html and "230 INTÉRÊTS" in html
    assert "1042-S IBKR" in html
    assert "2TR (form 2047 line 250): €8" in (out / "audit.txt").read_text()


def test_next_year_uses_the_saved_lots(run):
    run.statements[2026] = replace(
        run.statements[2026],
        sales=[replace(run.statements[2026].sales[0], cost_basis_usd=D(1600))])
    assert run()[0] == 0
    lots = read_lots(run.dir / "2026/output/ibkr_lots_year_end.csv", year=2026)
    assert sum(l.shares_consumed for l in lots) == 1010
    run.statements[2026] = _statement(2026, [])
    text = (FULL.replace("December 31, 2026", "December 31, 2027").replace("January 1, 2026", "January 1, 2027")
            .replace("2026-", "2027-").replace('"1,010"', "980").replace("Transfers,Data", "Transfers,Skip"))
    (run.dir / "2027/input/ib.csv").write_text(text, encoding="utf-8")
    code, err, out = run(2027)
    assert code == 0, err
    assert len(read_lots(out / "ibkr_lots_year_end.csv", year=2027)) >= 1


def test_sale_settling_next_year(run):
    late = SALE.replace("2026-07-16", "2026-12-31")
    (run.dir / "2026/input/ib.csv").write_text(HEAD + late + TAIL, encoding="utf-8")
    code, err, out = run()
    assert code == 0 and "settles in 2027" in err
    assert "ACME - IBKR" not in (out / "form_2074_fields.csv").read_text()
    assert sum(l.shares_consumed for l in read_lots(out / "ibkr_lots_year_end.csv", year=2026)) == 1040
    # Next year's file doesn't have the trade: it is read from this year's.
    text = (HEAD + TAIL).replace(" 2026", " 2027").replace("2026-", "2027-").replace("Transfers,Data", "Transfers,Skip")
    (run.dir / "2027/input/ib.csv").write_text(text, encoding="utf-8")
    run.statements[2026] = _statement(2026, [])
    code, err, out = run(2027)
    assert code == 0, err
    assert "ACME - IBKR,04/01/2027" in (out / "form_2074_fields.csv").read_text()


def test_unknown_ibkr_shares_are_refused(run):
    (run.dir / "2026/input/ib.csv").write_text(FULL.replace('"1,010"', "1111"), encoding="utf-8")
    code, err, _ = run()
    assert code == 1 and "1040 shares have a known lot" in err


def test_draft(run):
    end = date(2026, 12, 22)
    run.statements[2026] = replace(run.statements[2026], period_end=end)
    (run.dir / "2026/input/ib.csv").write_text(
        FULL.replace("December 31", "December 22"), encoding="utf-8")
    code, err, _ = run()
    assert code == 1 and "--draft" in err
    code, _, out = run(2026, "--draft")
    assert code == 0 and "BROUILLON" in (out / "declaration.html").read_text()
    with pytest.raises(ValueError, match="partial-year"):
        read_lots(out / "ibkr_lots_year_end.csv", year=2026)


def test_missing_ibkr_file_is_reported(run):
    (run.dir / "2026/input/ib.csv").unlink()
    code, err, _ = run()
    assert code == 0 and "no statement of that" in err


@pytest.mark.parametrize("value,shown", [(50, "50"), (D("10.9"), "10,9"), (D(3220), "3220")])
def test_share_counts_in_the_report(value, shown):
    from impots.web.render import _fmt_qty

    assert _fmt_qty(value) == shown

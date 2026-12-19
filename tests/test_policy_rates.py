"""The Central Bank policy-rate feed: reading the data library's result
table, the five-request walk through its form, and storing what it says.

The fixture is the real result table for November 2026, fetched on 29
November, with the rest of the page cut away."""

import datetime as dt
from pathlib import Path

import pytest

from pipeline import db, policy_rates
from pipeline.parse_daily import ParseError

RESULT = (Path(__file__).parent / "fixtures" / "cbsl_policy_rates_2026-11.html").read_text()


def test_the_result_table_reads_day_by_day():
    rates = policy_rates.parse_table(RESULT)
    assert rates["2026-11-19"] == {"opr_pct": 8.75, "sdfr_pct": 8.25, "slfr_pct": 9.25}
    assert rates["2026-11-20"] == {"opr_pct": 9.0, "sdfr_pct": 8.5, "slfr_pct": 9.5}
    # The library printed "9" for 9.00 on 23 November; it is the same rate.
    assert rates["2026-11-23"]["opr_pct"] == 9.0
    # Weekends and the 24 November holiday have no rates and are left out.
    assert "2026-11-21" not in rates and "2026-11-24" not in rates


def test_a_page_without_the_result_table_fails_loudly():
    with pytest.raises(ParseError, match="no result table"):
        policy_rates.parse_table("<html><body>Not Allowed</body></html>")
    changed = RESULT.replace(">Unit<", ">Units<")
    with pytest.raises(ParseError, match="columns have changed"):
        policy_rates.parse_table(changed)


def test_the_series_are_picked_by_name_not_by_number():
    listing = ("<NewDataSet>"
               + "".join(f"<Table1><Id>{number}</Id><Name>{name}</Name></Table1>"
                         for number, name in ((1, "Monetary Sector - Statutory Reserve Ratio (SRR)"),
                                              (2, "Reverse Repo/Standing Lending Facility - Rate"),
                                              (3, "Policy Rates - Overnight Policy Rate (OPR)"),
                                              (4, "Repo/Standing Deposit Facility - Rate")))
               + "</NewDataSet>")
    assert policy_rates._series_ids(listing) == {"opr_pct": "3", "sdfr_pct": "4", "slfr_pct": "2"}
    with pytest.raises(ParseError, match="no longer lists"):
        policy_rates._series_ids(listing.replace("Overnight Policy Rate", "Policy Rate"))


class _Page:
    def __init__(self, text, url="https://www.cbsl.lk/eResearch/", payload=None):
        self.text, self.url, self._payload = text, url, payload

    def json(self):
        return self._payload


FORM_PAGE = """<form><input type="hidden" name="__VIEWSTATE" value="state1"/>
<input type="hidden" name="__EVENTVALIDATION" value="valid1"/>
<table><tr><td><input type="checkbox" name="ctl00$ContentPlaceHolder1$grdSubjects_MonitorySector$ctl03$chkIsSelect"/></td>
<td><span>Open Market Operations</span></td></tr></table></form>"""
ITEMS_PAGE = """<form><input type="hidden" name="__VIEWSTATE" value="state2"/>
<input type="hidden" name="ctl00$ContentPlaceHolder1$hdfFrequency" value="F"/>
<input type="hidden" name="ctl00$ContentPlaceHolder1$hdf_GeoArea" value="G"/>
<input type="hidden" name="ctl00$ContentPlaceHolder1$hdfSubjectList" value="S"/></form>"""
LISTING = ("<NewDataSet><Table1><Id>14343</Id><Name>Policy Rates - Overnight Policy Rate (OPR)</Name></Table1>"
           "<Table1><Id>8780</Id><Name>Repo/Standing Deposit Facility - Rate</Name></Table1>"
           "<Table1><Id>8784</Id><Name>Reverse Repo/Standing Lending Facility - Rate</Name></Table1>"
           "</NewDataSet>")


def test_the_form_is_walked_in_five_requests(monkeypatch):
    sent = []
    items_url = "https://www.cbsl.lk/eResearch/Modules/RD/SearchPages/SelectItems.aspx?R=x"

    def get(url):
        sent.append(("GET", url, None))
        return _Page(FORM_PAGE)

    def post(url, data=None, json=None):
        sent.append(("POST", url, data or json))
        if url.endswith("/getDataItemsAll"):
            return _Page("", payload={"d": LISTING})
        if url == items_url:
            return _Page(RESULT, url.replace("SelectItems", "Search_Result"))
        if data.get("ctl00$ContentPlaceHolder1$btnNext2"):
            return _Page(ITEMS_PAGE, items_url)
        return _Page(FORM_PAGE)

    monkeypatch.setattr(policy_rates.fetch, "polite_get", get)
    monkeypatch.setattr(policy_rates.fetch, "polite_post", post)
    html = policy_rates.fetch_table(dt.date(2026, 11, 1), dt.date(2026, 11, 29))
    assert html == RESULT
    assert len(sent) == 5
    frequency, criteria, listing, selection = (body for _, _, body in sent[1:])
    assert frequency["ctl00$ContentPlaceHolder1$drpFrequency"] == "D"
    assert frequency["__VIEWSTATE"] == "state1"
    assert criteria["ctl00$ContentPlaceHolder1$grdSubjects_MonitorySector$ctl03$chkIsSelect"] == "on"
    assert criteria["ctl00$ContentPlaceHolder1$txtDateFrom"] == "2026-11-01"
    assert listing == {"ischecked": "1", "fre": "F", "geoarea": "G", "sublist": "S"}
    assert selection["ctl00$ContentPlaceHolder1$hdf_SelectedItemValues"] == "14343,8780,8784"


def _library_that_hiccups(monkeypatch, hiccups):
    """A fake library whose Next button goes nowhere the first `hiccups`
    times it is pressed. Returns the log of requests, cookie resets and pauses."""
    log = []
    items_url = "https://www.cbsl.lk/eResearch/Modules/RD/SearchPages/SelectItems.aspx?R=x"
    presses = {"n": 0}

    def get(url):
        log.append("GET")
        return _Page(FORM_PAGE)

    def post(url, data=None, json=None):
        log.append("POST")
        if url.endswith("/getDataItemsAll"):
            return _Page("", payload={"d": LISTING})
        if url == items_url:
            return _Page(RESULT, url.replace("SelectItems", "Search_Result"))
        if data.get("ctl00$ContentPlaceHolder1$btnNext2"):
            presses["n"] += 1
            if presses["n"] <= hiccups:     # the search page again, not the series page
                return _Page(FORM_PAGE, "https://www.cbsl.lk/eResearch/Modules/RD/"
                                        "SearchPages/Search_Criteria.aspx")
            return _Page(ITEMS_PAGE, items_url)
        return _Page(FORM_PAGE)

    monkeypatch.setattr(policy_rates.fetch, "polite_get", get)
    monkeypatch.setattr(policy_rates.fetch, "polite_post", post)
    monkeypatch.setattr(policy_rates.fetch, "forget_cookies",
                        lambda domain: log.append(f"forget {domain}"))
    monkeypatch.setattr(policy_rates.time, "sleep", lambda seconds: log.append(f"sleep {seconds}"))
    return log


def test_a_hiccup_on_the_way_is_walked_again_from_the_start(monkeypatch):
    log = _library_that_hiccups(monkeypatch, hiccups=1)
    html = policy_rates.fetch_table(dt.date(2026, 12, 1), dt.date(2026, 12, 18))
    assert html == RESULT
    # Three requests up to the hiccup, a fresh session and a pause, then all five.
    assert log == ["GET", "POST", "POST", "forget www.cbsl.lk",
                   f"sleep {policy_rates.WALK_PAUSES_SECONDS[0]}",
                   "GET", "POST", "POST", "POST", "POST"]


def test_a_library_that_never_moves_on_gives_up_after_every_attempt(monkeypatch):
    log = _library_that_hiccups(monkeypatch, hiccups=99)
    with pytest.raises(ParseError, match=f"on all {policy_rates.WALK_ATTEMPTS} attempts"):
        policy_rates.fetch_table(dt.date(2026, 12, 1), dt.date(2026, 12, 18))
    assert log.count("GET") == policy_rates.WALK_ATTEMPTS
    assert [entry for entry in log if entry.startswith("sleep")] == \
        [f"sleep {seconds}" for seconds in policy_rates.WALK_PAUSES_SECONDS]
    assert len(policy_rates.WALK_PAUSES_SECONDS) == policy_rates.WALK_ATTEMPTS - 1


def test_storing_twice_keeps_one_row_and_a_blank_never_erases(tmp_path):
    conn = db.connect(tmp_path / "p.sqlite")
    policy_rates.store(conn, {"2026-11-20": {"opr_pct": 9.0, "sdfr_pct": 8.5, "slfr_pct": 9.5}})
    policy_rates.store(conn, {"2026-11-20": {"sdfr_pct": 8.5}})
    row = conn.execute("SELECT * FROM policy_rates").fetchall()
    assert len(row) == 1 and row[0]["opr_pct"] == 9.0 and row[0]["slfr_pct"] == 9.5


def test_the_first_run_reads_the_whole_history_and_later_runs_the_recent_past(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "p.sqlite")
    asked = []
    monkeypatch.setattr(policy_rates, "fetch_table",
                        lambda start, end: asked.append((start, end)) or RESULT)
    policy_rates.update(conn, today=dt.date(2026, 11, 29))
    policy_rates.update(conn, today=dt.date(2026, 11, 30))
    assert asked[0] == (policy_rates.FIRST_DATE, dt.date(2026, 11, 29))
    latest = dt.date(2026, 11, 27)                     # the last day in the fixture
    assert asked[1] == (latest - dt.timedelta(days=policy_rates.REFETCH_DAYS),
                        dt.date(2026, 11, 30))


def test_an_unreachable_library_never_fails_the_run(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(policy_rates.db, "connect", lambda: db.connect(tmp_path / "p.sqlite"))

    def refuse(start, end):
        raise RuntimeError("GET https://www.cbsl.lk/eResearch/ failed after 4 attempts")

    monkeypatch.setattr(policy_rates, "fetch_table", refuse)
    assert policy_rates.update_safely() is None
    assert "policy rates not updated" in caplog.text

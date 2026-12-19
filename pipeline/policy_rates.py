"""The Central Bank's policy rates, from its Economic Data Library.

    python -m pipeline.policy_rates      # fetch and store; pipeline.update runs it nightly

**What they are.** The Central Bank of Sri Lanka (CBSL) sets the Overnight
Policy Rate (OPR) at its monetary policy reviews, about eight a year. Since
27 November 2024 the OPR has been the rate it steers overnight money
between banks towards, and the Standing Deposit and Lending Facility rates
(SDFR, SLFR) sit 50bp either side of it as the floor and ceiling of the
corridor. Before then the corridor was the policy. Every rate in the bond
market is priced off it, so a change moves the whole curve.

**Where they come from.** cbsl.gov.lk refuses this pipeline outright: its
CloudFront answers 403 "Not Allowed" to every request from a data centre,
robots.txt included, browser or not. The CBSL's Economic Data Library at
www.cbsl.lk/eResearch is open and publishes all three rates for each
business day. It is an ASP.NET form in three steps, which `fetch_table`
replays in five requests:

1. load the form;
2. post it back with the frequency set to Daily, which adds the date boxes;
3. tick "Open Market Operations", give the dates and press Next: the
   server redirects to its series page;
4. ask that page for its series list (the same JSON call the page makes
   for itself) and pick the three rates by NAME, so a renumbering cannot
   quietly swap one series for another;
5. post the selection: the server redirects to the result, an HTML table
   with one row per series and one column per day.

Now and then step 3 shows the search page again instead of moving on: on
five of eight nightly runs at worst, in mid-December 2026. Nothing in the
page says why, and the same walk a few seconds later goes through, so
`fetch_table` starts again from step 1 with a fresh session, up to
`WALK_ATTEMPTS` times, before it gives up for the night. Any other failure
(a series renamed, the site down) is not retried here: the first is a
change to look at, the second is what `fetch`'s own retries are for.

**What the data cannot say.** It records the rate each day, so a change
shows on the day it took effect, and a review that left the rate where it
was does not show at all. `signals/policy.py` reads decisions as the days
the rate changed.

Each night re-reads the last `REFETCH_DAYS` days, so a late correction is
picked up, and the whole history from `FIRST_DATE` when the table is empty.
"""

import datetime as dt
import logging
import re
import time
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from pipeline import db, fetch
from pipeline.parse_daily import ParseError

log = logging.getLogger(__name__)

LIBRARY = "https://www.cbsl.lk/eResearch/"
SUBJECT = "Open Market Operations"
# Our column -> the series' name in the library, exactly as it lists it.
SERIES = {"opr_pct": "Policy Rates - Overnight Policy Rate (OPR)",
          "sdfr_pct": "Repo/Standing Deposit Facility - Rate",
          "slfr_pct": "Reverse Repo/Standing Lending Facility - Rate"}
FIRST_DATE = dt.date(2024, 1, 1)   # two corridor moves before the OPR began
REFETCH_DAYS = 90
MAX_PLAUSIBLE_RATE_PCT = 40.0
FORM = "ctl00$ContentPlaceHolder1$"
WALK_ATTEMPTS = 4                    # walks of the whole form, at most, per night
WALK_PAUSES_SECONDS = (5, 15, 30)    # before the second, third and fourth


class LibraryHiccup(ParseError):
    """The library showed its search page again instead of moving on to the
    series page. It does that now and then and goes through on a second try,
    so `fetch_table` walks the form again rather than giving up."""


def _hidden_fields(html: str) -> dict:
    """The form's hidden inputs (ViewState and friends), to post back."""
    soup = BeautifulSoup(html, "html.parser")
    return {field["name"]: field.get("value", "")
            for field in soup.find_all("input", type="hidden") if field.get("name")}


def _state(fields: dict) -> dict:
    return {key: fields[key] for key in ("__VIEWSTATE", "__VIEWSTATEGENERATOR",
                                         "__EVENTVALIDATION", "__PREVIOUSPAGE")
            if key in fields}


def _subject_checkbox(html: str) -> str:
    """The form name of SUBJECT's tick box, found by its label."""
    soup = BeautifulSoup(html, "html.parser")
    label = soup.find("span", string=re.compile(rf"^\s*{re.escape(SUBJECT)}\s*$"))
    box = label.find_parent("tr").find("input", type="checkbox") if label else None
    if box is None:
        raise ParseError(f"the data library no longer lists {SUBJECT!r}")
    return box["name"]


def _series_ids(listing: str) -> dict:
    """{our column: the library's id} from its series list (an XML dataset)."""
    soup = BeautifulSoup(listing, "html.parser")
    by_name = {" ".join(item.find("name").get_text().split()): item.find("id").get_text().strip()
               for item in soup.find_all("table1") if item.find("name") and item.find("id")}
    missing = [name for name in SERIES.values() if name not in by_name]
    if missing:
        raise ParseError(f"the data library no longer lists {missing}")
    return {column: by_name[name] for column, name in SERIES.items()}


def fetch_table(start: dt.date, end: dt.date) -> str:
    """The result page for SERIES from `start` to `end` (see the module notes),
    walking the form again from the start, with a fresh session, if the
    library hiccups on the way."""
    for attempt in range(1, WALK_ATTEMPTS + 1):
        try:
            return _walk(start, end)
        except LibraryHiccup as error:
            if attempt == WALK_ATTEMPTS:
                raise LibraryHiccup(f"{error}, on all {WALK_ATTEMPTS} attempts") from error
            pause = WALK_PAUSES_SECONDS[attempt - 1]
            log.warning("policy rates: %s (attempt %d of %d); starting again in %ds",
                        error, attempt, WALK_ATTEMPTS, pause)
            fetch.forget_cookies(urlsplit(LIBRARY).hostname)
            time.sleep(pause)
    raise AssertionError("unreachable")       # the loop returns or raises


def _walk(start: dt.date, end: dt.date) -> str:
    """One walk through the form's five requests (see the module notes)."""
    page = fetch.polite_get(LIBRARY).text
    page = fetch.polite_post(LIBRARY, data={
        **_state(_hidden_fields(page)), "__EVENTTARGET": FORM + "drpFrequency",
        "__EVENTARGUMENT": "", "__LASTFOCUS": "", FORM + "drpFrequency": "D",
        FORM + "isbreakdownRequired": "on"}).text
    response = fetch.polite_post(LIBRARY, data={
        **_state(_hidden_fields(page)), "__EVENTTARGET": "", "__EVENTARGUMENT": "",
        "__LASTFOCUS": "", _subject_checkbox(page): "on", FORM + "drpFrequency": "D",
        FORM + "txtDateFrom": start.isoformat(), FORM + "txtDateTo": end.isoformat(),
        FORM + "isbreakdownRequired": "on", FORM + "btnNext2": "Next"})
    if "SelectItems" not in response.url:
        raise LibraryHiccup("the data library showed its search page again "
                            "instead of moving on to its series page")
    fields = _hidden_fields(response.text)
    listing = fetch.polite_post(response.url.split("?")[0] + "/getDataItemsAll", json={
        "ischecked": "1", "fre": fields.get(FORM + "hdfFrequency", ""),
        "geoarea": fields.get(FORM + "hdf_GeoArea", ""),
        "sublist": fields.get(FORM + "hdfSubjectList", "")}).json().get("d", "")
    result = fetch.polite_post(response.url, data={
        **fields, "__EVENTTARGET": "", "__EVENTARGUMENT": "",
        FORM + "hdf_SelectedItemValues": ",".join(_series_ids(listing).values()),
        FORM + "txtFilter": "", FORM + "btnNext": "Next"})
    return result.text


def _rate(text: str):
    """"9.00" or "9" -> 9.0; a blank cell -> None; nonsense -> None, loudly."""
    text = " ".join(text.split())
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        log.warning("policy rates: %r is not a rate — skipped", text)
        return None
    if not 0.0 < value < MAX_PLAUSIBLE_RATE_PCT:
        log.warning("policy rates: %r is not a plausible rate — skipped", text)
        return None
    return value


def parse_table(html: str) -> dict:
    """{ISO date: {column: rate}} from a result page; days with no rate left out."""
    grid = BeautifulSoup(html, "html.parser").find("table", id="ContentPlaceHolder1_grdResult")
    if grid is None:
        raise ParseError("no result table on the data library's page")
    rows = [[cell.get_text(" ") for cell in row.find_all(["td", "th"], recursive=False)]
            for row in grid.find_all("tr")]
    header = [" ".join(cell.split()) for cell in rows[0]]
    if header[1:4] != ["Item Name", "Unit", "Scale"]:
        raise ParseError(f"the result table's columns have changed: {header[:4]}")
    days = [dt.date.fromisoformat(cell).isoformat() for cell in header[4:]]
    by_name = {name: column for column, name in SERIES.items()}
    out: dict = {}
    for row in rows[1:]:
        column = by_name.get(" ".join(row[1].split()))
        if column is None:
            continue                           # a heading row, or another series
        for day, cell in zip(days, row[4:]):
            value = _rate(cell)
            if value is not None:
                out.setdefault(day, {})[column] = value
    if not out:
        raise ParseError("the result table had no policy rates in it")
    return out


def store(conn, rates: dict) -> int:
    """Upsert the days in `rates`; a blank cell never erases a known rate."""
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    for day, values in rates.items():
        conn.execute(
            """INSERT INTO policy_rates (obs_date, opr_pct, sdfr_pct, slfr_pct, fetched_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(obs_date) DO UPDATE SET
                   opr_pct    = COALESCE(excluded.opr_pct, policy_rates.opr_pct),
                   sdfr_pct   = COALESCE(excluded.sdfr_pct, policy_rates.sdfr_pct),
                   slfr_pct   = COALESCE(excluded.slfr_pct, policy_rates.slfr_pct),
                   fetched_at = excluded.fetched_at""",
            (day, values.get("opr_pct"), values.get("sdfr_pct"), values.get("slfr_pct"), stamp))
    conn.commit()
    return len(rates)


def update(conn, today: dt.date | None = None) -> int:
    """Fetch what is new (and re-read the recent past) and store it."""
    today = today or dt.date.today()
    latest = conn.execute("SELECT MAX(obs_date) AS d FROM policy_rates").fetchone()["d"]
    start = (dt.date.fromisoformat(latest) - dt.timedelta(days=REFETCH_DAYS)
             if latest else FIRST_DATE)
    return store(conn, parse_table(fetch_table(max(start, FIRST_DATE), today)))


def update_safely() -> int | None:
    """The nightly step. The bond data does not depend on this feed, so a
    failure here is logged and never fails the run."""
    try:
        stored = update(db.connect())
    except Exception as error:   # noqa: BLE001 - logged and survived
        log.warning("policy rates not updated (the bond data is unaffected): %s", error)
        return None
    log.info("policy rates: %d days stored", stored)
    return stored


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    stored = update(db.connect())
    print(f"policy rates: {stored} days stored")


if __name__ == "__main__":
    main()

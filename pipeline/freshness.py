"""`python -m pipeline.freshness` — fail loudly when the PDMO data stops arriving.

Every other failure in this pipeline is loud: a file that will not parse
fails the run, and an index page that will not load fails it too. Silence
is the exception. If the PDMO stopped publishing, moved its reports, or
changed a label so that the scraper no longer recognises a file, every run
would find "nothing new", commit nothing, and finish green. The page would
simply stop moving, and nobody would be told.

That has nearly happened twice. On 12 November 2026 a volumes file was
labelled "O utright ..." and skipped with only a warning; from 13 November
the daily workbooks switched to .xlsx. The second one failed loudly only
because the file was found and could not be read. A label change on the
quote sheet itself would have been silent.

So the last step of the daily job checks the newest report actually
ingested for each feed, and fails the run if it is older than
`MAX_AGE_DAYS`. The longest gap between consecutive reports in the data is
5 calendar days (the Sinhala and Tamil New Year, 10 to 15 April 2026) for
both feeds, so 8 days stays quiet through any holiday seen so far while
still raising the alarm within about a week.
"""

import datetime as dt
import sys

from pipeline import db

MAX_AGE_DAYS = 8
FEEDS = {"daily_summary": "daily quote sheet",
         "trade_summary": "secondary market trade summary"}


def newest(conn, file_type: str) -> dt.date | None:
    """The report date of the newest file of this type that parsed."""
    row = conn.execute(
        """SELECT MAX(report_date) AS d FROM files
            WHERE file_type = ? AND parse_status = 'ok'""", (file_type,)).fetchone()
    return dt.date.fromisoformat(row["d"]) if row and row["d"] else None


def problems(conn, today: dt.date) -> list[str]:
    """One line per feed that has gone quiet; empty when all is well."""
    out = []
    for file_type, name in FEEDS.items():
        latest = newest(conn, file_type)
        if latest is None:
            out.append(f"no {name} has ever been ingested")
            continue
        age = (today - latest).days
        if age > MAX_AGE_DAYS:
            out.append(f"the newest {name} is for {latest}, {age} days ago "
                       f"(the limit is {MAX_AGE_DAYS})")
    return out


def main() -> None:
    found = problems(db.connect(), dt.datetime.now(dt.UTC).date())
    for line in found:
        print(f"STALE: {line}")
    if found:
        print("The PDMO may have stopped publishing, moved its reports, or "
              "changed a link label the scraper relies on. Check the index "
              "pages, and the 'unrecognised labelled link' warnings in the "
              "fetch step's log.")
        sys.exit(1)
    print("data is current: every feed has a report within the last "
          f"{MAX_AGE_DAYS} days")


if __name__ == "__main__":
    main()

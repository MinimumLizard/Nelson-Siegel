"""The freshness guard: silence from the PDMO must turn the run red."""

import datetime as dt

import pytest

from pipeline import db, freshness

TODAY = dt.date(2026, 11, 29)


def _ingested(conn, file_type, report_date, status="ok"):
    conn.execute("""INSERT INTO files (url, file_type, report_date, parse_status)
                    VALUES (?, ?, ?, ?)""",
                 (f"u/{file_type}/{report_date}/{status}", file_type, report_date, status))
    conn.commit()


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "fresh.sqlite")


def test_current_feeds_pass(conn):
    _ingested(conn, "daily_summary", "2026-11-27")
    _ingested(conn, "trade_summary", "2026-11-26")
    assert freshness.problems(conn, TODAY) == []


def test_the_longest_holiday_seen_stays_quiet(conn):
    # 10 -> 15 April 2026 was 5 days with no reports; a run the day after
    # the holiday's last day sees 6. Well inside the limit.
    _ingested(conn, "daily_summary", "2026-04-10")
    _ingested(conn, "trade_summary", "2026-04-10")
    assert freshness.problems(conn, dt.date(2026, 4, 16)) == []


def test_a_silent_quote_sheet_is_named(conn):
    _ingested(conn, "daily_summary", "2026-11-20")      # 9 days old
    _ingested(conn, "trade_summary", "2026-11-26")
    found = freshness.problems(conn, TODAY)
    assert len(found) == 1 and "daily quote sheet" in found[0] and "9 days" in found[0]


def test_exactly_the_limit_is_still_fresh(conn):
    _ingested(conn, "daily_summary", "2026-11-21")      # 8 days old
    _ingested(conn, "trade_summary", "2026-11-21")
    assert freshness.problems(conn, TODAY) == []


def test_files_that_failed_to_parse_do_not_count(conn):
    """The .xlsx outage: the 13 November sheet was found and downloaded but
    could not be read. A guard counting it would have stayed green."""
    _ingested(conn, "daily_summary", "2026-11-12")
    _ingested(conn, "daily_summary", "2026-11-27", status="failed")
    _ingested(conn, "trade_summary", "2026-11-26")
    assert any("2026-11-12" in line for line in freshness.problems(conn, TODAY))


def test_a_feed_never_ingested_fails(conn):
    _ingested(conn, "daily_summary", "2026-11-27")
    assert any("trade summary has ever been ingested" in line
               for line in freshness.problems(conn, TODAY))


def test_the_command_exits_non_zero_when_stale(conn, monkeypatch):
    _ingested(conn, "daily_summary", "2026-11-01")
    _ingested(conn, "trade_summary", "2026-11-01")
    monkeypatch.setattr(freshness.db, "connect", lambda: conn)
    with pytest.raises(SystemExit) as stopped:
        freshness.main()
    assert stopped.value.code == 1


def test_a_quiet_policy_feed_is_a_note_and_never_a_failure(tmp_path):
    from pipeline import policy_rates
    conn = db.connect(tmp_path / "f.sqlite")
    today = dt.date(2026, 11, 30)
    assert "no Central Bank policy rates" in freshness.policy_note(conn, today)
    policy_rates.store(conn, {"2026-11-27": {"opr_pct": 9.0}})
    assert freshness.policy_note(conn, today) is None
    note = freshness.policy_note(conn, dt.date(2026, 12, 10))
    assert note.startswith("note: the newest Central Bank policy rate is for 2026-11-27, 13 days ago")

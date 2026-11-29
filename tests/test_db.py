"""Schema creation and the merge behaviour of the observation upserts."""

from pipeline import db


def test_schema_creates_all_tables(tmp_path):
    conn = db.connect(tmp_path / "test.sqlite")
    tables = {row["name"] for row in
              conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"bonds", "observations", "trade_summary", "fills", "files"} <= tables


def test_quote_and_volume_merge_into_one_row(tmp_path):
    """Quotes and volume arrive in different files; both upserts must land on
    the same (obs_date, isin, 'pdmo_daily') row without clobbering each other."""
    conn = db.connect(tmp_path / "test.sqlite")
    db.upsert_volume(conn, "2026-08-28", "LKB00934F154", 10_903_000_000)
    db.upsert_quote(conn, "2026-08-28", "LKB00934F154",
                    bid_yield=11.5, offer_yield=11.3,
                    bid_price=101.2, offer_price=101.5, raw_ref="abc")
    rows = conn.execute("SELECT * FROM observations").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["volume_lkr"] == 10_903_000_000
    assert row["bid_yield"] == 11.5
    assert row["mid_yield"] == 11.4
    assert row["executable"] == 0

    # Re-parsing the same file must be idempotent, not duplicate.
    db.upsert_quote(conn, "2026-08-28", "LKB00934F154",
                    bid_yield=11.5, offer_yield=11.3,
                    bid_price=101.2, offer_price=101.5, raw_ref="abc")
    assert conn.execute("SELECT COUNT(*) c FROM observations").fetchone()["c"] == 1


def test_bond_upsert_keeps_known_values(tmp_path):
    conn = db.connect(tmp_path / "test.sqlite")
    db.upsert_bond(conn, "LKB00934F154", 9.0, "2034-06-15", 9, "2026-04-15")
    # A later sighting without a coupon must not erase the known coupon,
    # and first_seen_date must only ever move earlier.
    db.upsert_bond(conn, "LKB00934F154", None, "2034-06-15", 9, "2026-01-05")
    row = conn.execute("SELECT * FROM bonds").fetchone()
    assert row["coupon_pct"] == 9.0
    assert row["first_seen_date"] == "2026-01-05"


def test_record_file_partial_updates(tmp_path):
    conn = db.connect(tmp_path / "test.sqlite")
    db.record_file(conn, "http://x/1", sha256="aa", file_type="volumes")
    db.record_file(conn, "http://x/1", parse_status="ok", parse_note="12 rows")
    row = conn.execute("SELECT * FROM files").fetchone()
    assert row["sha256"] == "aa"           # untouched by the second call
    assert row["parse_status"] == "ok"


def test_lkr_from_millions_is_exact():
    assert db.lkr_from_millions(232.825) == 232_825_000
    assert db.lkr_from_millions(6241.28) == 6_241_280_000


def test_clear_quotes_removes_stale_rows_but_keeps_volume(tmp_path):
    """A fixed parser must not leave rows an older buggy parse wrote."""
    conn = db.connect(tmp_path / "test.sqlite")
    # An old parse wrote quotes for two bonds; one also has traded volume.
    db.upsert_quote(conn, "2026-05-13", "LKB00934F154", 11.5, 11.3, 101.2, 101.5, "fileA")
    db.upsert_quote(conn, "2026-05-13", "LKB01035F159", 11.18, 11.0, 99.0, 99.5, "fileA")
    db.upsert_volume(conn, "2026-05-13", "LKB00934F154", 100_000_000)

    db.clear_quotes(conn, "fileA")
    rows = conn.execute("SELECT * FROM observations").fetchall()
    # The quote-only row is gone entirely; the row with volume survives with
    # its volume intact and its quote columns emptied.
    assert len(rows) == 1
    assert rows[0]["isin"] == "LKB00934F154"
    assert rows[0]["volume_lkr"] == 100_000_000
    assert rows[0]["bid_yield"] is None


def test_clear_volumes_keeps_quotes(tmp_path):
    conn = db.connect(tmp_path / "test.sqlite")
    db.upsert_quote(conn, "2026-05-13", "LKB00934F154", 11.5, 11.3, 101.2, 101.5, "fileA")
    db.upsert_volume(conn, "2026-05-13", "LKB00934F154", 100_000_000)
    db.clear_volumes(conn, "2026-05-13")
    row = conn.execute("SELECT * FROM observations").fetchone()
    assert row["volume_lkr"] is None
    assert row["bid_yield"] == 11.5


def test_clear_trade_summary_scoped_to_one_file(tmp_path):
    conn = db.connect(tmp_path / "test.sqlite")
    for isin, ref in (("LKB00934F154", "fileA"), ("LKB01035F159", "fileB")):
        db.upsert_trade_summary(conn, "2026-05-13", isin, "TBond", 11.0, 11.1,
                                10.9, 11.0, 11.0, 100_000_000, 1, ref)
    db.clear_trade_summary(conn, "fileA")
    remaining = conn.execute("SELECT isin FROM trade_summary").fetchall()
    assert [r["isin"] for r in remaining] == ["LKB01035F159"]


def test_repair_clears_a_step_coupon_note_on_an_ordinary_bond(tmp_path):
    """A step-coupon note on a single-coupon bond means the note came from
    ANOTHER bond's quote — the symptom of two bonds' histories merging."""
    path = tmp_path / "repair.sqlite"
    conn = db.connect(path)
    db.upsert_bond(conn, "LKB01533A154", 11.2, "2033-01-15", 15, "2026-01-01",
                   notes="12.4%7.5%5%2033A", series_label="11.20%2033")
    conn.commit()
    conn.close()

    conn = db.connect(path)          # repair runs on connect
    row = conn.execute("SELECT notes FROM bonds WHERE isin='LKB01533A154'").fetchone()
    assert row["notes"] is None


def test_repair_keeps_a_genuine_step_coupon_note(tmp_path):
    """A step-coupon note on a step-coupon bond is real provenance."""
    path = tmp_path / "repair.sqlite"
    conn = db.connect(path)
    db.upsert_bond(conn, "LKB00931E153", 12.4, "2031-05-15", 9, "2026-01-01",
                   notes="12.4%7.5%5%2031A", series_label="12.40%7.50%5.00%2031A")
    conn.commit()
    conn.close()

    conn = db.connect(path)
    row = conn.execute("SELECT notes FROM bonds WHERE isin='LKB00931E153'").fetchone()
    assert row["notes"] == "12.4%7.5%5%2031A"


def _auction_file(conn, uuid, way_pct, auction_date="2026-01-29", isin="LKB00530C017"):
    conn.execute("""INSERT INTO files (url, file_type, report_date, parse_status)
                    VALUES (?, 'bond_auction', ?, 'ok')""",
                 (f"https://www.treasury.gov.lk/api/file/{uuid}", auction_date))
    db.upsert_auction(conn, auction_date, isin, "auction", None,
                      way_pct, 60_000_000_000, 121_715_000_000, 60_000_000_000, uuid)
    conn.commit()


def test_repair_sends_a_misread_auction_back_to_be_parsed_again(tmp_path):
    """A release read with the wrapped-label bug holds amounts as yields.
    Marking its file failed makes the next ingest re-read it, which clears
    and rewrites its rows with the fixed parser."""
    path = tmp_path / "repair.sqlite"
    conn = db.connect(path)
    _auction_file(conn, "3bc16242-d026-4b0c-9424-acaf5951f372", 60_000.0)
    _auction_file(conn, "8125a924-e9b6-44c3-89ab-24ac73d55750", 11.44,
                  "2026-10-29", "LKB01530E152")
    conn.close()
    conn = db.connect(path)
    status = dict(conn.execute("SELECT substr(url, -36), parse_status FROM files"))
    assert status["3bc16242-d026-4b0c-9424-acaf5951f372"] == "failed"
    assert status["8125a924-e9b6-44c3-89ab-24ac73d55750"] == "ok"


def test_repair_leaves_a_correctly_read_auction_alone(tmp_path):
    path = tmp_path / "fine.sqlite"
    conn = db.connect(path)
    _auction_file(conn, "8125a924-e9b6-44c3-89ab-24ac73d55750", 11.44)
    conn.close()
    conn = db.connect(path)
    assert conn.execute("SELECT parse_status FROM files").fetchone()[0] == "ok"

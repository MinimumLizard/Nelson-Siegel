"""Orchestration: index pages -> downloads -> parsers -> database.

This is the only module that combines the scraper, the fetcher, the parsers
and the database. Both CLIs are thin wrappers around `run()`:

    backfill  ->  run(only_new=False)   # everything, idempotently
    update    ->  run(only_new=True)    # skip files already parsed ok

Order matters within a run. Daily summaries name bonds only by series
label, never by ISIN, so everything that DOES carry an ISIN is ingested
first: auction releases (which print the series label beside its ISIN),
then volumes and trade summaries. Quotes are then resolved by that label,
falling back to maturity date for bonds no auction release covers.
Amended daily summaries simply overwrite: files are processed
oldest-posted first, so the amended file, posted later, wins the upsert.

Treasury bill auctions (announcements, then results) come last: they
share nothing with the bond side and are stored in their own table.

Raw files are cached under data/raw/<index-year>/<uuid>.<ext> and never
modified; re-running any ingest re-reads the cache, so the whole database
can always be rebuilt offline with the network untouched.
"""

import datetime as dt
import logging
from dataclasses import dataclass
from string import ascii_uppercase

from pipeline import (config, db, fetch, isin, parse_auction, parse_bill_auction,
                      parse_daily, parse_trade_summary, scrape_index, series)
from pipeline.parse_daily import ParseError

log = logging.getLogger(__name__)


@dataclass
class WorkItem:
    entry: scrape_index.IndexEntry
    index_year: int  # which index page listed it (also the cache subfolder)


# Every index page, with the parser that reads it. One table rather than four
# near-identical loops, so adding a section is one line.
INDEX_SOURCES = [
    ("daily", config.PDMO_INDEX_URLS, scrape_index.parse_daily_index),
    ("trade-summary", config.TRADE_SUMMARY_INDEX_URLS, scrape_index.parse_trade_summary_index),
    ("bond-issuance", config.BOND_ISSUANCE_INDEX_URLS, scrape_index.parse_issuance_index),
    ("bond-auction", config.BOND_AUCTION_INDEX_URLS, scrape_index.parse_auction_index),
    ("bill-issuance", config.BILL_ISSUANCE_INDEX_URLS, scrape_index.parse_bill_issuance_index),
    ("bill-auction", config.BILL_AUCTION_INDEX_URLS, scrape_index.parse_bill_auction_index),
]


def build_worklist() -> list[WorkItem]:
    """Fetch every index page and return all files, in ingest order.

    One index page timing out no longer ends the run. The PDMO site was
    unreachable for a few minutes on 2026-09-13 and the whole job died on
    it — including the curve, signals and dashboard steps, which need no
    network at all and had a perfectly good database to work from. Ingest
    is idempotent, so anything missed is simply picked up tomorrow.

    An index that parses to ZERO entries counts as a failure too, not as
    "no news". Every populated index page has always listed files, so an
    empty one means the page changed shape or something answered in its
    place — and silently ingesting nothing is the failure mode this whole
    pipeline is least able to notice. The exception is a year that has not
    started yet, which is why one empty index is survivable and all of them
    being empty is not.

    If EVERY index fails or comes back empty it is an outage rather than a
    blip, and that does raise: continuing would quietly report success
    having fetched nothing.
    """
    items: list[WorkItem] = []
    attempted = failed = 0
    for label, urls, parse in INDEX_SOURCES:
        for year, url in sorted(urls.items()):
            attempted += 1
            try:
                entries = parse(fetch.polite_get(url).content)
            except Exception as error:            # noqa: BLE001 - logged and survived
                failed += 1
                log.warning("%s index %s unreachable, skipping: %s", label, year, error)
                continue
            if not entries:
                failed += 1
                log.warning("%s index %s parsed to ZERO files — the page has "
                            "changed shape, or something answered in its place",
                            label, year)
                continue
            log.info("%s index %s: %d files", label, year, len(entries))
            items += [WorkItem(entry, year) for entry in entries]
    if attempted and failed == attempted:
        raise RuntimeError(
            f"all {attempted} index pages were unreachable or empty — "
            f"treasury.gov.lk is down, or is serving us something other than "
            f"the reports")
    if failed:
        log.warning("%d of %d index pages were skipped; the next run will "
                    "pick up whatever they list", failed, attempted)

    # Announcements first, then auction results: between them they are the
    # only sources naming a series label next to its ISIN, and the daily
    # summaries (last) need those labels to resolve their quotes. Volumes
    # and trade summaries in between contribute further ISINs. Within a
    # kind, oldest first, so an amended report overwrites its original
    # rather than the other way round. Bills touch none of that and go
    # last, announcements before results: an auction where every bid was
    # rejected is recorded against the bills its announcement offered.
    kind_order = {"bond_issuance": 0, "bond_auction": 1, "volumes": 2,
                  "trade_summary": 3, "daily_summary": 4,
                  "bill_issuance": 5, "bill_auction": 6}
    items.sort(key=lambda item: (kind_order[item.entry.kind],
                                 item.entry.posted_date or item.entry.label_date
                                 or dt.date.min))
    return items


def _cache_path(item: WorkItem):
    extension = ".xls" if item.entry.kind in ("volumes", "daily_summary") else ".pdf"
    return (config.RAW_DIR / str(item.index_year)
            / (scrape_index.file_uuid(item.entry.url) + extension))


def _bond_lookup(conn) -> tuple[dict, dict]:
    """Indexes for resolving a quote row to a real ISIN.

    Returns (exact {label: isin}, letter-insensitive {label: {isins}},
    {maturity_iso: [bond rows]}) — the first is exact and comes from the
    auction documents, the second covers the series letter being printed
    inconsistently between sources, and the third is the older
    maturity-based fallback for bonds no release has covered.
    """
    by_label: dict[str, str] = {}
    stripped: dict[str, set] = {}
    by_maturity: dict[str, list] = {}
    for row in conn.execute("SELECT * FROM bonds WHERE isin LIKE 'LKB%'"):
        if row["series_label"]:
            by_label[row["series_label"]] = row["isin"]
            # The series letter is not printed consistently: an announcement
            # said "11.20%2033" for the bond the quote sheet calls
            # "11.20%2033A". Keep a letter-insensitive index as a fallback,
            # used only where it resolves to exactly one bond.
            stripped.setdefault(row["series_label"].rstrip(ascii_uppercase),
                                set()).add(row["isin"])
        by_maturity.setdefault(row["maturity_date"], []).append(row)
    return by_label, stripped, by_maturity


def _resolve_isin(lookup, quote) -> tuple[str | None, str]:
    """The bond a quote row belongs to, and how it was identified.

    The series label is authoritative when known: it is what the auction
    release printed next to the ISIN. Maturity is the fallback, and it can
    be ambiguous (two bonds maturing the same day), in which case the
    coupon decides and anything still unclear is left unresolved rather
    than guessed.
    """
    by_label, stripped, by_maturity = lookup
    label = quote["series_label"]
    if label and label in by_label:
        return by_label[label], "label"
    if label:
        same = stripped.get(label.rstrip(ascii_uppercase), set())
        if len(same) == 1:
            return next(iter(same)), "label-no-letter"

    # Maturity alone is NOT enough, even when only one bond matches: two
    # different series can mature on the same day (a step-coupon
    # restructuring bond and an ordinary one both mature 15 Jan 2033), and
    # attributing one's quotes to the other silently merges two bonds'
    # histories. The coupon must agree wherever both are known.
    coupon = quote["coupon_pct"]
    candidates = by_maturity.get(quote["maturity_date"].isoformat(), [])
    agreeing = [bond for bond in candidates
                if bond["coupon_pct"] is None or coupon is None
                or abs(bond["coupon_pct"] - coupon) < 0.005]
    if len(agreeing) == 1:
        return agreeing[0]["isin"], "maturity+coupon"
    return None, "unresolved"


def _ingest_volumes(conn, item: WorkItem, path, raw_ref):
    parsed = parse_daily.parse_volumes(path)
    # The derived date is arithmetic on the data itself; the index label is
    # the fallback. Titles are untrustworthy (typos, month-first dates).
    obs_date = parsed.derived_date or item.entry.label_date
    if obs_date is None:
        raise ParseError(f"no usable observation date (title {parsed.title!r})")
    if item.entry.label_date and obs_date != item.entry.label_date:
        log.warning("%s: derived date %s != index label %s — trusting the data",
                    path.name, obs_date, item.entry.label_date)
    iso = obs_date.isoformat()
    # Drop whatever a previous parse of this date's volumes recorded, so the
    # database always mirrors the CURRENT parser rather than accumulating
    # rows a since-fixed parser once emitted.
    db.clear_volumes(conn, iso)
    for row in parsed.rows:
        tenor, maturity = isin.decode(row["isin"])  # parse_volumes verified it
        db.upsert_bond(conn, row["isin"], None, maturity.isoformat(), tenor, iso)
        db.upsert_volume(conn, iso, row["isin"], row["volume_lkr"])
    return iso, f"{len(parsed.rows)} volume rows"


# A quote wide enough to be administered rather than made. The restructuring
# block is posted at a flat 13.00/12.00 every day, 100bp wide; genuine
# two-way prices in this sheet run 18-30bp.
MAX_SYNTHETIC_SPREAD_BP = 50.0


def _admissible_without_isin(quote) -> bool:
    """Whether a quote with no ISIN match is still a real, dealable price.

    The unresolved rows are two very different things. Most are the 2023
    restructuring block — step-coupon and sub-1% bonds posted at an
    administered 13.00/12.00 every single day — which belongs nowhere near a
    curve. The rest are ordinary single-coupon bonds quoted 18-30bp wide
    that simply predate every auction release in the archive. Dropping the
    second group cost the curve its entire long end.
    """
    if len(series.coupon_steps(quote["series_label"])) != 1:
        return False                       # step-coupon: not one yield axis
    if quote["coupon_pct"] is None:
        return False                       # nothing to key the cash flows on
    bid, offer = quote["bid_yield"], quote["offer_yield"]
    if bid is None or offer is None:
        return False                       # one-way: no price to believe
    return 0.0 < (bid - offer) * 100.0 <= MAX_SYNTHETIC_SPREAD_BP


def _ingest_daily_summary(conn, item: WorkItem, path, raw_ref):
    parsed = parse_daily.parse_daily_summary(path)
    iso = parsed.reporting_date.isoformat()
    db.clear_quotes(conn, raw_ref)  # see the note in _ingest_volumes
    lookup = _bond_lookup(conn)
    matched = unmatched = 0
    how = {"label": 0, "label-no-letter": 0, "maturity+coupon": 0, "synthetic": 0}
    for quote in parsed.quotes:
        matched_isin, method = _resolve_isin(lookup, quote)
        if matched_isin is None and _admissible_without_isin(quote):
            # A real two-way price in a bond no release names. Keyed on its
            # own cash flows so the curve can use it; see isin.synthetic_key.
            matched_isin, method = isin.synthetic_key(
                quote["coupon_pct"], quote["maturity_date"]), "synthetic"
        if matched_isin is None:
            unmatched += 1
            continue
        how[method] += 1
        db.upsert_bond(conn, matched_isin, quote["coupon_pct"],
                       quote["maturity_date"].isoformat(), None, iso,
                       notes=quote["printed_label"],
                       series_label=quote["series_label"])
        db.upsert_quote(conn, iso, matched_isin,
                        quote["bid_yield"], quote["offer_yield"],
                        quote["bid_price"], quote["offer_price"], raw_ref)
        matched += 1
    note = (f"{matched} quotes ({how['label'] + how['label-no-letter']} by label, "
            f"{how['maturity+coupon']} by maturity, {how['synthetic']} by cash flow; "
            f"{unmatched} administered or one-way, left out)")
    if matched == 0:
        raise ParseError("no quote row matched a known bond — " + note)
    return iso, note


def _ingest_trade_summary(conn, item: WorkItem, path, raw_ref):
    parsed = parse_trade_summary.parse(path, label_date=item.entry.label_date)
    iso = parsed.obs_date.isoformat()
    db.clear_trade_summary(conn, raw_ref)  # see the note in _ingest_volumes
    for row in parsed.rows:
        decoded = isin.decode(row["isin"])
        if decoded:  # bonds enrich the bonds table; bills (LKA...) don't
            tenor, maturity = decoded
            db.upsert_bond(conn, row["isin"], None, maturity.isoformat(), tenor, iso)
        db.upsert_trade_summary(conn, iso, row["isin"], row["security_type"],
                                row["open_yield"], row["high_yield"],
                                row["low_yield"], row["close_yield"],
                                row["wavg_yield"], row["volume_lkr"],
                                row["n_trades"], raw_ref)
    return iso, f"{len(parsed.rows)} trade rows"


def _ingest_announcement(conn, item: WorkItem, path, raw_ref):
    """Auction announcement -> bond reference data + the offered amounts.

    This is the richest reference source: series label beside ISIN (so
    quotes resolve), plus date of issue, coupon payment dates and accrued
    interest, which exist nowhere else in the published data. The rows also
    mark which bonds were being auctioned, which is how the signals stage
    knows what is on the run.
    """
    parsed = parse_auction.parse_announcement(path)
    iso = parsed.auction_date.isoformat()
    db.clear_auction(conn, raw_ref)
    for bond in parsed.bonds:
        tenor, _ = isin.decode(bond["isin"])
        db.upsert_bond(conn, bond["isin"], bond["coupon_pct"],
                       bond["maturity_date"].isoformat(), tenor, iso,
                       series_label=bond["series_label"],
                       issue_date=bond["issue_date"].isoformat() if bond["issue_date"] else None,
                       coupon_dates=bond["coupon_dates"])
        db.upsert_auction(
            conn, iso, bond["isin"], "announced",
            parsed.settlement_date.isoformat() if parsed.settlement_date else None,
            None, bond["offered_lkr"], None, None, raw_ref,
            accrued_per_100=bond["accrued_per_100"])
    return iso, f"announcement: {len(parsed.bonds)} bonds offered"


def _ingest_auction(conn, item: WorkItem, path, raw_ref):
    """Auction / issuance release -> bonds (with series labels) + results.

    This is the only ingester that teaches the database a series label, so
    it also fills in the coupon and maturity it prints. The weighted
    average yield is additionally written as an observation with
    source='auction' and executable=1 — an auction level is a price at
    which money actually moved, unlike the indicative daily quotes.
    """
    parsed = parse_auction.parse(path)
    iso = parsed.auction_date.isoformat()
    db.clear_auction(conn, raw_ref)
    labelled = 0
    for bond in parsed.bonds:
        tenor, _ = isin.decode(bond["isin"])
        db.upsert_bond(conn, bond["isin"], bond["coupon_pct"],
                       bond["maturity_date"].isoformat(), tenor, iso,
                       series_label=bond["series_label"])
        labelled += 1 if bond["series_label"] else 0
        db.upsert_auction(
            conn, iso, bond["isin"], parsed.kind,
            parsed.settlement_date.isoformat() if parsed.settlement_date else None,
            bond["way_pct"], bond["offered_lkr"], bond["bids_lkr"],
            bond["accepted_lkr"], raw_ref)
        if bond["way_pct"] is not None:
            db.upsert_auction_observation(conn, iso, bond["isin"],
                                          bond["way_pct"], bond["accepted_lkr"],
                                          raw_ref)
    raised = ""
    if parsed.kind == "issuance":
        db.upsert_phase2_total(conn, raw_ref, "bond", iso, parsed.raised_lkr,
                               parsed.subscribed_lkr)
        if parsed.raised_lkr is not None:
            raised = f", Rs {parsed.raised_lkr / 1e9:,.1f}bn raised"
    return iso, (f"{parsed.kind}: {len(parsed.bonds)} bonds "
                 f"({labelled} with a series label){raised}")


def _ingest_bill_announcement(conn, item: WorkItem, path, raw_ref):
    """Bill auction announcement -> what will be offered, bill by bill."""
    parsed = parse_bill_auction.parse_announcement(path)
    iso = parsed.auction_date.isoformat()
    settlement = parsed.settlement_date.isoformat() if parsed.settlement_date else None
    db.clear_bill_auction(conn, raw_ref)
    for bill in parsed.bills:
        db.upsert_bill_auction(conn, iso, "announced", settlement, bill, raw_ref)
    offered = sum(bill["offered_lkr"] or 0 for bill in parsed.bills)
    return iso, (f"bill announcement: {len(parsed.bills)} bills, "
                 f"Rs {offered / 1e9:,.0f}bn offered")


def _ingest_bill_auction(conn, item: WorkItem, path, raw_ref):
    """Bill auction result, phase II note or outright rejection -> rows.

    A rejection release names no bills, so its rows are the bills the
    announcement offered, each with nothing accepted. Without an
    announcement on file there is nothing to attach the rejection to; the
    file is then left failed, and retried on the next run.
    """
    parsed = parse_bill_auction.parse(path)
    iso = parsed.auction_date.isoformat()
    settlement = parsed.settlement_date.isoformat() if parsed.settlement_date else None
    kind, bills = parsed.kind, parsed.bills
    if kind == "rejected":
        announced = conn.execute(
            """SELECT isin, tenor_days, maturity_date, offered_lkr, settlement_date
                 FROM bill_auctions WHERE auction_date = ? AND kind = 'announced'""",
            (iso,)).fetchall()
        if not announced:
            raise ParseError("every bid was rejected, and no announcement on file "
                             "says which bills were offered")
        bills = [{"isin": row["isin"], "tenor_days": row["tenor_days"],
                  "maturity_date": (dt.date.fromisoformat(row["maturity_date"])
                                    if row["maturity_date"] else None),
                  "offered_lkr": row["offered_lkr"], "accepted_lkr": 0}
                 for row in announced]
        settlement = settlement or announced[0]["settlement_date"]
        kind = "auction"
    # Cleared only now, so a rejection that cannot be stored yet leaves
    # whatever an earlier read of this file wrote.
    db.clear_bill_auction(conn, raw_ref)
    for bill in bills:
        db.upsert_bill_auction(conn, iso, kind, settlement, bill, raw_ref)
    if parsed.kind == "rejected":
        return iso, f"bill auction: every bid rejected ({len(bills)} bills offered)"
    if kind == "phase2":
        db.upsert_phase2_total(conn, raw_ref, "bill", iso, parsed.raised_lkr,
                               parsed.subscribed_lkr)
        raised = ("nothing" if parsed.raised_lkr == 0 else
                  f"Rs {parsed.raised_lkr / 1e9:,.1f}bn" if parsed.raised_lkr else "an amount")
        plural = "s" if len(bills) != 1 else ""
        return iso, f"bill phase II: {raised} raised across {len(bills)} bill{plural}"
    accepted = sum(bill["accepted_lkr"] or 0 for bill in bills)
    offered = sum(bill["offered_lkr"] or 0 for bill in bills)
    return iso, (f"bill auction: Rs {accepted / 1e9:,.1f}bn accepted of "
                 f"Rs {offered / 1e9:,.0f}bn offered, {len(bills)} bills")


INGESTERS = {
    "bond_issuance": _ingest_announcement,
    "bond_auction": _ingest_auction,
    "bill_issuance": _ingest_bill_announcement,
    "bill_auction": _ingest_bill_auction,
    "volumes": _ingest_volumes,
    "daily_summary": _ingest_daily_summary,
    "trade_summary": _ingest_trade_summary,
}


def ingest_item(conn, item: WorkItem) -> str:
    """Download (if not cached) and parse one file. Returns the parse status.

    Failures are recorded in `files` and never propagate: one bad file must
    not stop a 500-file backfill.
    """
    entry = item.entry
    path = _cache_path(item)
    downloaded = fetch.download_file(entry.url, path)
    if downloaded:
        db.record_file(conn, entry.url, sha256=fetch.sha256_of(path),
                       downloaded_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"))
    db.record_file(
        conn, entry.url, file_type=entry.kind,
        posted_date=entry.posted_date.isoformat() if entry.posted_date else None)

    raw_ref = scrape_index.file_uuid(entry.url)
    try:
        report_date, note = INGESTERS[entry.kind](conn, item, path, raw_ref)
        status = "ok"
    except ParseError as error:
        report_date, note, status = None, str(error), "failed"
        log.error("PARSE FAILED %s %s: %s", entry.kind, path.name, error)
    except Exception as error:  # noqa: BLE001 — a crash must not kill the run
        report_date, note, status = None, f"{type(error).__name__}: {error}", "failed"
        log.exception("UNEXPECTED FAILURE on %s %s", entry.kind, path.name)
    db.record_file(conn, entry.url, report_date=report_date,
                   parse_status=status, parse_note=note)
    conn.commit()
    log.info("%-13s %s -> %s (%s)", entry.kind, path.name, status, note)
    return status


def run(only_new: bool) -> dict:
    """Ingest the whole archive (or just unseen files). Returns tallies."""
    conn = db.connect()
    items = build_worklist()

    already_ok = {row["url"] for row in
                  conn.execute("SELECT url FROM files WHERE parse_status = 'ok'")}
    tallies = {"ok": 0, "failed": 0, "skipped": 0}
    for item in items:
        if only_new and item.entry.url in already_ok:
            tallies["skipped"] += 1
            continue
        tallies[ingest_item(conn, item)] += 1

    log.info("run complete: %(ok)d ok, %(failed)d failed, %(skipped)d skipped", tallies)
    return tallies

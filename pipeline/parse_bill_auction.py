"""Parser for Treasury BILL auction releases (PDF).

Treasury bills are the government's short borrowing: 91, 182 and 364 days
(3, 6 and 12 months), auctioned every week, usually on a Wednesday. Bills
pay no coupon; the yield is the whole return, so an auction's weighted
average yield IS the government's cost of money at that tenor that week.

Two kinds of document are read here.

**The announcement**, posted two to five days ahead (`parse_announcement`):

    ISSUE OF TREASURY BILLS
    Maturity Period           91 Days       182 Days      364 Days      Total
    ISIN*                     LKA09127C055  LKA18227F048  LKA36427L032
    Amount Offered (Rs. Mn.)  30,000        15,000        15,000        60,000
    Date of Auction : 02nd December 2026
    Date of Settlement : 04th December 2026

**The results**, under one title ("TREASURY BILL AUCTION HELD ON 18
NOVEMBER 2026"), in three shapes that the parser tells apart by content
(`parse`):

* **auction**: the auction itself, one ROW per bill:

      Maturity  Amount   Bids      Amount        Weighted Average Yield Rate
      (Days)    Offered  Received  Accepted (a)  Current Auction  Last Auction
      91
      45,000    107,683  63,563    9.35          9.35
      LKA09127B198
      182 ...
      Total     90,000   173,077   80,196

  The PDF's table grid comes out of pdfplumber in fragments (some cells
  are tables of their own), so the rows are read from the page TEXT, where
  every bill is its numbers followed by its ISIN.

* **phase2**: a note a day later. After the auction, primary dealers may
  buy more of some bills at the yields the auction set ("Rs. 1,732 million
  was raised at phase II, from the Treasury bills bearing ... LKA18227E215
  and LKA36427K190 at the Weighted Average Yield Rates of 9.43% and 9.95%
  respectively"). The amount raised is a total; it is never split by bill.

* **rejected**: "the Issuer has decided not to accept any bids received
  under this auction" (25 November 2026). There is no table because nothing
  was sold. That is news in itself, the government refusing the yields the
  market asked for, so it is a result like any other, not a failure. The
  release does not say what had been offered; the announcement does, which
  is why announcements are kept.

All amounts in these releases are in Rs. millions and are stored as whole
rupees, as everywhere else in the database.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import date

from pipeline import dates, db, isin as isin_mod
from pipeline.parse_daily import ParseError

log = logging.getLogger(__name__)

BILL_ISIN_RE = re.compile(r"LKA\d{5}[A-L]\d{3}")
# A table value: "45,000", "9.35", or "-" for a bill where nothing was accepted.
VALUE_RE = re.compile(r"\d[\d,]*(?:\.\d+)?|(?<!\w)[-–](?!\w)")
HEADLINE_RE = re.compile(r"TREASURY BILL AUCTION HELD ON", re.I)
# The bills' yields have only ever been single digits or low teens; a value
# outside this range is a misread column (an amount, a tenor), not a yield.
MAX_PLAUSIBLE_YIELD_PCT = 40.0


@dataclass
class BillAnnouncement:
    """What will be auctioned, posted a few days ahead."""
    auction_date: date
    settlement_date: date | None = None
    bills: list[dict] = field(default_factory=list)


@dataclass
class BillAuction:
    """One results release. `bills` is empty for an outright rejection."""
    auction_date: date
    kind: str                         # 'auction' | 'phase2' | 'rejected'
    settlement_date: date | None = None
    bills: list[dict] = field(default_factory=list)
    raised_lkr: int | None = None     # phase2: the amount raised, all bills together
    subscribed_lkr: int | None = None  # phase2: what dealers asked for, when printed


# How far apart, in points, two characters may sit vertically and still be
# read as one line (pdfplumber's default is 3). In the 8 April 2026
# announcement one digit of "10,000" sits 5 points below the rest of its
# row; at 3 it lands on a line of its own and the row reads "1 ,000". Every
# release from December 2025 to November 2026 reads correctly at 6, and
# the total checks below catch a row misread either way.
LINE_TOLERANCE_PT = 6


def _text_of(path) -> str:
    import pdfplumber

    try:
        with pdfplumber.open(path) as pdf:
            return "\n".join(page.extract_text(y_tolerance=LINE_TOLERANCE_PT) or ""
                             for page in pdf.pages)
    except Exception as error:
        raise ParseError(f"cannot open as PDF: {error}") from error


def _value(token: str):
    """A table value as a number: "45,000" -> 45000.0, "9.35" -> 9.35, "-" -> None."""
    return None if token in "-–" else float(token.replace(",", ""))


def _mn(value):
    """Rs. millions, as printed -> whole rupees, as stored."""
    return db.lkr_from_millions(value) if value is not None else None


def _rs_million(flat: str, before: str) -> int | None:
    """The "Rs. 1,732 million" that follows the phrase `before`. A stray
    space inside the number is allowed: "Rs.30, 000 million" (2 December
    2025)."""
    match = re.search(before + r"\s*Rs\.?\s*(\d[\d,\s]*?(?:\.\d+)?)\s*million", flat, re.I)
    return _mn(float(re.sub(r"[,\s]", "", match.group(1)))) if match else None


def _plausible_yield(value, where):
    """`value` if it can be a yield in percent, else None, loudly."""
    if value is None or 0.0 < value < MAX_PLAUSIBLE_YIELD_PCT:
        return value
    log.warning("%s: %r is not a plausible bill yield — dropped", where, value)
    return None


def _bill(isin: str) -> tuple[int, date]:
    """(tenor in days, maturity) from a bill ISIN, which encodes both."""
    decoded = isin_mod.decode_bill(isin)
    if decoded is None:
        raise ParseError(f"{isin} is not a valid Treasury bill ISIN")
    return decoded


def parse_text(text: str, where: str = "release") -> BillAuction:
    """Read a results release from its extracted text (see `parse`)."""
    flat = dates.collapse_ws(text)
    headline = next((line for line in text.splitlines() if HEADLINE_RE.search(line)), None)
    if headline is None:
        raise ParseError("not a treasury bill auction release")
    auction_date = dates.parse_spelled(HEADLINE_RE.split(headline, maxsplit=1)[1])
    if auction_date is None:
        raise ParseError(f"no auction date in headline {headline!r}")
    settlement = re.search(r"date of settlement is ([^.]+?\d{4})", flat, re.I)
    settlement_date = dates.parse_spelled(settlement.group(1)) if settlement else None

    if re.search(r"not to accept any bids", flat, re.I):
        return BillAuction(auction_date, "rejected", settlement_date)
    # The auction release mentions phase II too ("The Phase II subscription
    # ... is now open"), so the note is recognised by its opening words.
    if re.search(r"Further to the T-?bill auction held on", flat, re.I):
        return _phase2(flat, auction_date, settlement_date)
    return _results_table(text, headline, auction_date, settlement_date, where)


def parse(path) -> BillAuction:
    """Read one results release (auction, phase II or rejection).

    Raises ParseError for anything that is not an English bill release.
    """
    return parse_text(_text_of(path), where=str(path))


def _results_table(text, headline, auction_date, settlement_date, where) -> BillAuction:
    """The auction table: each bill is the run of values before its ISIN.

    Between one ISIN and the next the text holds exactly that bill's row:
    tenor, amount offered, bids received, amount accepted, this auction's
    yield and the last auction's. The tenor is checked against the one the
    ISIN encodes, which catches a row read out of line.
    """
    body = text.split(headline, maxsplit=1)[1]
    body = re.split(r"\bTotal\b", body, maxsplit=1)[0]
    result = BillAuction(auction_date, "auction", settlement_date)
    start = 0
    for match in BILL_ISIN_RE.finditer(body):
        values = [_value(token) for token in VALUE_RE.findall(body[start:match.start()])]
        start = match.end()
        isin = match.group(0)
        tenor, maturity = _bill(isin)
        if len(values) != 6 or values[0] != tenor:
            raise ParseError(f"{isin}: expected tenor and five values before the "
                             f"ISIN, found {values}")
        _, offered, bids, accepted, current, previous = values
        result.bills.append({
            "isin": isin, "tenor_days": tenor, "maturity_date": maturity,
            "offered_lkr": _mn(offered), "bids_lkr": _mn(bids),
            # A bill where nothing was accepted is printed "-": zero, not unknown.
            "accepted_lkr": _mn(accepted) if accepted is not None else 0,
            "way_pct": _plausible_yield(current, where),
            "previous_way_pct": _plausible_yield(previous, where),
        })
    if not result.bills:
        raise ParseError("no bill ISINs in the results table")
    _check_total(text, result.bills)
    return result


def _check_total(text, bills) -> None:
    """The bills must add up to the table's own Total row.

    It held exactly for every release from December 2025 to November 2026,
    so a mismatch means a row was misread, and storing it would be worse
    than failing the file.
    """
    total = re.search(r"\bTotal\b\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)", text)
    if total is None:
        return
    printed = [_mn(_value(value)) for value in total.groups()]
    summed = [sum(bill[key] or 0 for bill in bills)
              for key in ("offered_lkr", "bids_lkr", "accepted_lkr")]
    if printed != summed:
        raise ParseError(f"bills add up to {summed}, the Total row says {printed}")


def _phase2(flat, auction_date, settlement_date) -> BillAuction:
    """The phase II note: ISINs and their yields in a sentence.

    Usually "Rs. 1,732 million was raised at phase II"; when nobody took
    up the offer, "no further subscription was made under phase II"
    (25 March 2026), which is a phase II of zero.
    """
    raised = (0 if re.search(r"no further subscription", flat, re.I)
              else _rs_million(flat, r"auction held on [^,]+,"))
    # "... out of the total market subscription of Rs. 37,884 million."
    subscribed = _rs_million(flat, r"total market subscription of")
    result = BillAuction(auction_date, "phase2", settlement_date, raised_lkr=raised,
                         subscribed_lkr=subscribed)
    isins = list(dict.fromkeys(BILL_ISIN_RE.findall(flat)))
    yields = []
    # "at the Weighted Average Yield Rates of 9.43% and 9.95%"; once (9
    # September 2026) without the "of".
    match = re.search(r"Weighted Average\s+Yield Rates?\s+(?:of\s+)?", flat, re.I)
    if match:
        # The yields contain full stops themselves, so the text after the
        # phrase is taken by length, not up to the next period.
        window = flat[match.end():match.end() + 200]
        yields = [float(value) for value in re.findall(r"(\d{1,2}\.\d{1,2})\s*%", window)]
    if not isins or len(yields) != len(isins):
        raise ParseError(f"phase II note: {len(isins)} ISINs but {len(yields)} yields")
    for isin, way in zip(isins, yields):
        tenor, maturity = _bill(isin)
        result.bills.append({
            "isin": isin, "tenor_days": tenor, "maturity_date": maturity,
            "offered_lkr": None, "bids_lkr": None,
            # The raised amount is printed as one total, so it belongs to a
            # bill only when there is just one, or when it is nothing at all.
            "accepted_lkr": (result.raised_lkr if len(isins) == 1 or result.raised_lkr == 0
                             else None),
            "way_pct": _plausible_yield(way, "phase II note"),
            "previous_way_pct": None,
        })
    return result


def parse_announcement_text(text: str) -> BillAnnouncement:
    """Read an announcement from its extracted text (see `parse_announcement`)."""
    flat = dates.collapse_ws(text)
    if not re.search(r"ISSUE OF TREASURY BILLS", flat, re.I):
        raise ParseError("not a treasury bill issue announcement")

    def date_after(label):
        match = re.search(label + r"\s*:\s*(\d{1,2}\s*(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})",
                          flat, re.I)
        return dates.parse_spelled(match.group(1)) if match else None

    auction_date = date_after("Date of Auction")
    if auction_date is None:
        raise ParseError("no date of auction in the announcement")
    result = BillAnnouncement(auction_date, settlement_date=date_after("Date of Settlement"))

    isin_line = next((line for line in text.splitlines() if BILL_ISIN_RE.search(line)), "")
    isins = BILL_ISIN_RE.findall(isin_line)
    offered_line = next((line for line in text.splitlines()
                         if re.match(r"\s*Amount Offered", line, re.I)), "")
    # The label itself contains no digits ("Amount Offered (Rs. Mn.)"), so
    # every number on the line is an amount: one per bill, then the total.
    amounts = [float(value.replace(",", ""))
               for value in re.findall(r"\d[\d,]*(?:\.\d+)?", offered_line)]
    if not isins:
        raise ParseError("no bill ISINs in the announcement")
    if len(amounts) != len(isins) + 1 or abs(sum(amounts[:-1]) - amounts[-1]) > 0.5:
        raise ParseError(f"amounts offered {amounts} do not add up to the total "
                         f"printed beside them, for {len(isins)} bills")
    for isin, offered in zip(isins, amounts):
        tenor, maturity = _bill(isin)
        result.bills.append({"isin": isin, "tenor_days": tenor,
                             "maturity_date": maturity, "offered_lkr": _mn(offered)})
    return result


def parse_announcement(path) -> BillAnnouncement:
    """Read one announcement. Raises ParseError for anything else."""
    return parse_announcement_text(_text_of(path))

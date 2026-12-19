"""Your positions, read from a CSV that never enters this repository.

This repository and its page are public, so holdings live in
`private/positions.csv` in your own copy (`private/.gitignore` ignores
everything in that folder), or wherever `--csv` points. Nothing in `book/`
writes to the database, the page or the docs: results print to your
terminal and nowhere else.

The file, one row per line of the book:

    bond,face_lkr,rate_pct,mark_pct,note
    11.50%2032A,80000000,,,
    LKB00530H016,60000000,,11.25,a counterparty's mark
    REPO,-100000000,9.50,,
    CASH,20000000,8.75,,money market fund

* **bond** — an ISIN (LKB00530H016), a series label as the quote sheet
  prints it (10.85%2036A, also 10.85%2036 'A'), or the word REPO or CASH.
* **face_lkr** — face value in rupees. Negative is short. For REPO it is the
  cash borrowed, written negative because it is money you owe (a reverse
  repo, cash lent, is positive).
  CASH is money held outside the bonds (a money market fund, a deposit),
  written positive. With it in, the report's equity is the fund's value.
* **rate_pct** — REPO and CASH rows only: the rate paid or earned, percent
  a year.
* **mark_pct** — optional, bond rows only: your own yield for the line (a
  counterparty's mark, say). It replaces the screen, deal or curve mark for
  that line, and the report labels it `own`.
* **note** — free text, printed beside the line.

Commas and the `Rs` prefix are allowed in amounts ("Rs 250,000,000"), so a
column pasted from a spreadsheet works. Every row is checked, and a bond
that cannot be found in the database stops the run with the row number,
rather than being dropped from the totals without a word.
"""

import csv
import re
from dataclasses import dataclass
from pathlib import Path

from pipeline import config, isin as isin_module, series

DEFAULT_CSV = config.DATA_DIR.parent / "private" / "positions.csv"
REPO = "REPO"
CASH = "CASH"


@dataclass(frozen=True)
class Bond:
    """One bond line, resolved against the database."""
    isin: str
    label: str
    coupon_pct: float
    maturity: str          # ISO date
    face_lkr: float
    note: str = ""
    mark_pct: float | None = None


@dataclass(frozen=True)
class Funding:
    """One repo, reverse repo or cash line."""
    cash_lkr: float        # negative = borrowed, positive = held or lent
    rate_pct: float
    note: str = ""


@dataclass(frozen=True)
class Book:
    bonds: tuple[Bond, ...]
    funding: tuple[Funding, ...]
    source: str


class PositionError(ValueError):
    """A row that cannot be read. The message names the row."""


def _amount(text: str, row: int, column: str) -> float:
    cleaned = re.sub(r"(?i)^\s*rs\.?\s*|[,\s]", "", text or "")
    if not cleaned:
        raise PositionError(f"row {row}: {column} is empty")
    try:
        return float(cleaned)
    except ValueError:
        raise PositionError(f"row {row}: {column} {text!r} is not a number") from None


def resolve(conn, text: str) -> dict | None:
    """The bonds-table row for an ISIN or a series label, or None.

    A label is matched exactly first, then without its series letter, and
    the letter-free match is used only if it names exactly one bond: the
    PDMO itself is inconsistent about the letter, but guessing between two
    bonds would put one bond's risk on another.
    """
    text = text.strip()
    key = text.upper()
    if isin_module.BOND_ISIN_RE.match(key) or isin_module.is_synthetic(text):
        row = conn.execute("SELECT * FROM bonds WHERE isin = ?",
                           (key if not isin_module.is_synthetic(text) else text,)).fetchone()
        return dict(row) if row else None
    label = series.normalise(text)
    if not label:
        return None
    row = conn.execute("SELECT * FROM bonds WHERE series_label = ?", (label,)).fetchone()
    if row:
        return dict(row)
    bare = label.rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM bonds WHERE series_label LIKE ?", (bare + "%",))
        if (r["series_label"] or "").rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ") == bare]
    return rows[0] if len(rows) == 1 else None


def load(conn, path: Path | str | None = None) -> Book:
    """Read and check the positions file."""
    path = Path(path) if path else DEFAULT_CSV
    if not path.exists():
        raise SystemExit(
            f"no positions file at {path}\n"
            f"Create it (see book/positions.py for the format), or pass --csv.")
    bonds, funding = [], []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = {"bond", "face_lkr"} - set(reader.fieldnames or [])
        if missing:
            raise PositionError(f"{path.name}: missing column(s) {', '.join(sorted(missing))}")
        for number, row in enumerate(reader, start=2):   # row 1 is the header
            name = (row.get("bond") or "").strip()
            if not name or name.startswith("#"):
                continue
            note = (row.get("note") or "").strip()
            amount = _amount(row.get("face_lkr"), number, "face_lkr")
            if name.upper() in (REPO, CASH):
                rate_text = (row.get("rate_pct") or "").strip()
                if not rate_text:
                    raise PositionError(f"row {number}: a {name.upper()} row needs rate_pct")
                if name.upper() == CASH and amount < 0:
                    raise PositionError(f"row {number}: CASH is money held, so positive; "
                                        f"borrowing is a REPO row")
                rate = _amount(rate_text, number, "rate_pct")
                if not 0.0 <= rate <= 40.0:
                    raise PositionError(f"row {number}: repo rate {rate}% is implausible")
                funding.append(Funding(amount, rate, note))
                continue
            found = resolve(conn, name)
            if not found:
                raise PositionError(
                    f"row {number}: {name!r} is not a bond in the database "
                    f"(use its ISIN, or the label as the quote sheet prints it)")
            if found["coupon_pct"] is None or not found["maturity_date"]:
                raise PositionError(f"row {number}: {name} has no coupon or maturity on record")
            if len(series.coupon_steps(found["series_label"])) > 1:
                raise PositionError(
                    f"row {number}: {name} is a step-coupon bond; its cash flows "
                    f"are not modelled here")
            mark_text = (row.get("mark_pct") or "").strip()
            mark = _amount(mark_text, number, "mark_pct") if mark_text else None
            if mark is not None and not 0.0 < mark <= 40.0:
                raise PositionError(f"row {number}: mark {mark}% is implausible")
            bonds.append(Bond(found["isin"], found["series_label"] or found["isin"],
                              float(found["coupon_pct"]), found["maturity_date"],
                              amount, note, mark))
    if not bonds:
        raise PositionError(f"{path.name}: no bond rows")
    return Book(tuple(bonds), tuple(funding), str(path))

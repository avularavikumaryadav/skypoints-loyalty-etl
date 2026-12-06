"""Readers: turn each source file into *raw* rows (all strings, no judgement).

Raw rows mirror the RAW.MEMBER_FEED landing table. Nothing is rejected here; parsing and
validation happen in validation.py so every decision is auditable.
"""
from __future__ import annotations

import csv
import re
from datetime import date, datetime
from pathlib import Path
from typing import Iterator

RAW_FIELDS = ["member_name", "member_id", "enrollment_date", "last_flight_date", "tier_code",
              "agent_name", "state", "country", "post_code", "dob", "is_active"]

# Per-source date formats: (enrollment, flight, dob)
DATE_FORMATS = {
    "flat": ("ymd8", "ymd8", "dmy8"),
    "ind": ("mdy_slash", "mdy_slash", "mdy_slash"),
    "usa": ("mdy_compact", "mdy_compact", "mdy_compact"),
    "aus": ("iso", "iso", "iso"),
}

_HEADER_ALIASES = {  # normalised header -> raw field
    "membername": "member_name", "name": "member_name",
    "memberid": "member_id", "id": "member_id", "uniqueid": "member_id",
    "enrollmentdate": "enrollment_date", "dateofenrollment": "enrollment_date", "enrolldt": "enrollment_date",
    "lastflightdate": "last_flight_date", "flightdate": "last_flight_date", "dateofflight": "last_flight_date",
    "tiercode": "tier_code", "tiertype": "tier_code", "tier": "tier_code",
    "agentname": "agent_name", "state": "state", "country": "country", "postcode": "post_code",
    "dob": "dob", "dateofbirth": "dob", "isactive": "is_active", "active": "is_active",
}


def _norm(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", h.lower())


def _blank_row(kind: str, source_file: str, source_row: int, feed_date: date) -> dict:
    row = {f: None for f in RAW_FIELDS}
    row.update(kind=kind, source_file=source_file, source_row=source_row,
               feed_date=feed_date.isoformat(), structural_error=None)
    return row


def feed_date_from_name(path: Path) -> date | None:
    m = re.search(r"(\d{8})", path.name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def read_flat(path: Path, feed_date: date | None = None) -> Iterator[dict]:
    """Pipe-delimited feed: |H|<names...> then |D|<values...>. Column order is taken from the header
    record, because the design doc (11 columns incl. Post Code) and the sample (10 columns) disagree."""
    feed_date = feed_date or feed_date_from_name(path)
    if feed_date is None:
        raise ValueError(f"cannot derive feed date from {path.name}; pass --feed-date")
    columns: list[str] | None = None
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for n, line in enumerate(fh, start=1):
            line = line.rstrip("\r\n")
            if not line.strip():
                continue
            parts = line.split("|")[1:]            # leading '|' => first element is empty
            rtype, fields = (parts[0].strip().upper(), parts[1:]) if parts else ("", [])
            if rtype == "H":
                columns = [_HEADER_ALIASES.get(_norm(c)) for c in fields]
                continue
            row = _blank_row("flat", path.name, n, feed_date)
            if rtype != "D":
                row["structural_error"] = f"UNKNOWN_RECORD_TYPE:{rtype}"
            elif columns is None:
                row["structural_error"] = "DETAIL_BEFORE_HEADER"
            elif len(fields) != len(columns):
                row["structural_error"] = f"COLUMN_COUNT_MISMATCH:{len(fields)}!={len(columns)}"
            else:
                for col, val in zip(columns, fields):
                    if col:
                        row[col] = val.strip()
            yield row


def _cell(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return str(v).strip()


def _country_rows(records, kind: str, path: Path, country: str, feed_date: date) -> Iterator[dict]:
    for n, rec in records:
        row = _blank_row(kind, path.name, n, feed_date)
        for header, val in rec.items():
            field = _HEADER_ALIASES.get(_norm(str(header or "")))
            if field:
                row[field] = _cell(val)
        # Country-extract IDs (1,2,3...) are only unique per extract. Namespace them so that
        # IND "1" and USA "1" are different members and never trigger a false "moved country".
        if row["member_id"]:
            row["member_id"] = f"{country}-{row['member_id']}"
        row["country"] = country
        yield row


def read_country_csv(path: Path, kind: str, country: str, feed_date: date) -> Iterator[dict]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        recs = ((i, r) for i, r in enumerate(reader, start=2) if any((v or "").strip() for v in r.values()))
        yield from _country_rows(recs, kind, path, country, feed_date)


def read_xlsx(path: Path, kind: str, country: str, feed_date: date) -> Iterator[dict]:
    import openpyxl
    ws = openpyxl.load_workbook(path, read_only=True, data_only=True).active
    rows = ws.iter_rows(values_only=True)
    header = [str(h or "") for h in next(rows)]
    recs = ((i, dict(zip(header, vals))) for i, vals in enumerate(rows, start=2)
            if any(v is not None and str(v).strip() for v in vals))
    yield from _country_rows(recs, kind, path, country, feed_date)


SOURCES = {  # CLI --kind  ->  (reader, raw-kind, country)
    "flat": ("flat", None),
    "ind": ("ind", "IND"),
    "usa": ("usa", "USA"),
    "aus": ("aus", "AU"),
}


def read_members(path: Path, source: str, feed_date: date | None = None) -> Iterator[dict]:
    kind, country = SOURCES[source]
    if kind == "flat":
        return read_flat(path, feed_date)
    if feed_date is None:
        raise ValueError("country extracts carry no date; pass feed_date")
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        return read_xlsx(path, kind, country, feed_date)
    return read_country_csv(path, kind, country, feed_date)

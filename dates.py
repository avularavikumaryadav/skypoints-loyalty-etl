"""Date parsing for the formats seen across the source systems.

Every parser returns ``None`` for blank / the literal string NULL and raises ``ValueError`` for
anything present but invalid (e.g. ``2021-13-13``), so callers can tell "missing" from "corrupt".
"""
from __future__ import annotations

from datetime import date, datetime

NULL_TOKENS = {"", "NULL", "NONE", "N/A", "NA", "NAN"}


def is_null_token(value: object) -> bool:
    return value is None or str(value).strip().upper() in NULL_TOKENS


def _mk(y: int, m: int, d: int) -> date:
    return date(y, m, d)  # raises ValueError on month 13, Feb 30, ...


def parse_ymd8(s: str) -> date:           # 20101012
    if not (len(s) == 8 and s.isdigit()):
        raise ValueError(f"not YYYYMMDD: {s!r}")
    return _mk(int(s[:4]), int(s[4:6]), int(s[6:]))


def parse_dmy8(s: str) -> date:           # 03051985 (also 3051985: leading zero lost upstream)
    if not (s.isdigit() and len(s) in (7, 8)):
        raise ValueError(f"not DDMMYYYY: {s!r}")
    s = s.zfill(8)
    return _mk(int(s[4:]), int(s[2:4]), int(s[:2]))


def parse_mdy_slash(s: str) -> date:      # 6/15/2022
    return datetime.strptime(s, "%m/%d/%Y").date()


def parse_iso(s: str) -> date:            # 2022-05-11
    return datetime.strptime(s[:10], "%Y-%m-%d").date()


def _compact_candidates(s: str) -> list[tuple[int, int, int]]:
    """USA files drop separators AND leading zeros: 6152022, 1052022, 12282021."""
    if not (s.isdigit() and 5 <= len(s) <= 8):
        raise ValueError(f"not MDYYYY: {s!r}")
    year, rest = int(s[-4:]), s[:-4]
    month_lengths = {2: [1], 3: [1, 2], 4: [2]}.get(len(rest), [])   # digits used by the month
    out = []
    for m_len in month_lengths:
        m, d = int(rest[:m_len]), int(rest[m_len:])
        try:
            date(year, m, d)
        except ValueError:
            continue
        out.append((year, m, d))
    return out


def parse_mdy_compact(s: str) -> date:
    cands = _compact_candidates(s)
    if not cands:
        raise ValueError(f"no valid month/day split for {s!r}")
    return date(*cands[0])


def compact_is_ambiguous(s: str) -> bool:
    """True when 1052022 could be 1/05 or 10/5 -- we pick month-first-1-digit and flag it."""
    try:
        return len(_compact_candidates(s)) > 1
    except ValueError:
        return False


PARSERS = {
    "ymd8": parse_ymd8,
    "dmy8": parse_dmy8,
    "mdy_slash": parse_mdy_slash,
    "mdy_compact": parse_mdy_compact,
    "iso": parse_iso,
}


def parse_date(value: object, fmt: str) -> date | None:
    if is_null_token(value):
        return None
    return PARSERS[fmt](str(value).strip())

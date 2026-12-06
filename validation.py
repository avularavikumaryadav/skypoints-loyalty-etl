"""Row-level validation + typing + derived columns for members and redemptions.

Blocking errors (B..) reject the row into the reject table; warnings (W..) keep the row and are logged.
Same rule set as sql/05_validations.sql.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from . import config
from .dates import compact_is_ambiguous, is_null_token, parse_date


@dataclass
class MemberResult:
    clean: dict | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[tuple[str, str]] = field(default_factory=list)   # (code, detail)


def _txt(v) -> str | None:
    return None if is_null_token(v) else str(v).strip()


def compute_age(dob: date, as_of: date) -> int:
    return as_of.year - dob.year - ((as_of.month, as_of.day) < (dob.month, dob.day))


def process_member(raw: dict) -> MemberResult:
    res = MemberResult()
    feed = date.fromisoformat(raw["feed_date"])

    if raw.get("structural_error"):
        res.errors.append("B00_" + raw["structural_error"].split(":")[0])
        return res

    from .readers import DATE_FORMATS
    f_enroll, f_flight, f_dob = DATE_FORMATS[raw["kind"]]

    name, mid = _txt(raw["member_name"]), _txt(raw["member_id"])
    country_raw = _txt(raw["country"])
    tier, agent, state = _txt(raw["tier_code"]), _txt(raw["agent_name"]), _txt(raw["state"])
    active, post = _txt(raw["is_active"]), _txt(raw["post_code"])

    # ---- mandatory fields -------------------------------------------------
    if not name:
        res.errors.append("B01_MISSING_MEMBER_NAME")
    if not mid:
        res.errors.append("B02_MISSING_MEMBER_ID")
    if not country_raw:
        res.errors.append("B03_MISSING_COUNTRY")
    country = None
    if country_raw:
        key = country_raw.upper()
        country = config.COUNTRY_REF.get(key, (key, key))[0]
        if key not in config.COUNTRY_REF:
            if re.fullmatch(r"[A-Z0-9]{1,5}", key):
                res.warnings.append(("W09_UNMAPPED_COUNTRY_CODE", country_raw))
            else:
                res.errors.append("B08_INVALID_COUNTRY_CODE")   # also stops unsafe table names
                country = None

    # ---- dates ------------------------------------------------------------
    enroll = flight = dob = None
    try:
        enroll = parse_date(raw["enrollment_date"], f_enroll)
        if enroll is None:
            res.errors.append("B04_MISSING_ENROLLMENT_DATE")
        elif enroll > feed:
            res.errors.append("B05_ENROLLMENT_IN_FUTURE")
    except ValueError:
        res.errors.append("B04_UNPARSEABLE_ENROLLMENT_DATE")      # e.g. 2021-13-13

    try:
        flight = parse_date(raw["last_flight_date"], f_flight)
        if flight and flight > feed:
            res.warnings.append(("W11_FLIGHT_IN_FUTURE", str(flight)))
            flight = None
    except ValueError:
        res.warnings.append(("W01_UNPARSEABLE_FLIGHT_DATE", str(raw["last_flight_date"])))

    if raw["dob"] is not None and str(raw["dob"]).strip().upper() == "NULL":
        res.warnings.append(("W12_LITERAL_NULL_STRING", "dob='NULL'"))
    try:
        dob = parse_date(raw["dob"], f_dob)
        if dob and raw["kind"] == "flat" and len(str(raw["dob"]).strip()) == 7:
            res.warnings.append(("W10_DOB_LOST_LEADING_ZERO", str(raw["dob"])))
        if dob and (dob > feed or compute_age(dob, feed) > config.MAX_AGE):
            res.warnings.append(("W03_DOB_IMPLAUSIBLE", str(dob)))
            dob = None
    except ValueError:
        res.warnings.append(("W02_UNPARSEABLE_DOB", str(raw["dob"])))

    for col in ("enrollment_date", "last_flight_date", "dob"):
        v = raw[col]
        if raw["kind"] == "usa" and v and not is_null_token(v) and compact_is_ambiguous(str(v).strip()):
            res.warnings.append(("W13_AMBIGUOUS_DATE", f"{col}={v}"))

    if flight and enroll and flight < enroll:
        res.warnings.append(("W04_FLIGHT_BEFORE_ENROLLMENT", f"{flight}<{enroll}"))

    # ---- length / domain checks (mirror the design doc column definitions) -
    for col, val in (("member_name", name), ("member_id", mid), ("tier_code", tier), ("agent_name", agent),
                     ("state", state), ("is_active", active)):
        if val and len(val) > config.MAX_LEN[col]:
            res.errors.append(f"B06_{col.upper()}_TOO_LONG")
    if tier and tier.upper() not in config.VALID_TIERS:
        res.warnings.append(("W05_UNKNOWN_TIER_CODE", tier))
    if active and active.upper() not in config.VALID_ACTIVE:
        res.warnings.append(("W06_INVALID_IS_ACTIVE", active))
        active = None
    post_i = None
    if post:
        if post.isdigit() and len(post) <= 5:
            post_i = int(post)
        else:
            res.warnings.append(("W07_POST_CODE_NOT_NUMERIC", post))
    if not agent:
        res.warnings.append(("W08_MISSING_AGENT_NAME", ""))

    if res.errors:
        return res

    days = (feed - flight).days if flight else None
    res.clean = {
        "member_id": mid, "member_name": name, "enrollment_date": enroll.isoformat(),
        "last_flight_date": flight.isoformat() if flight else None,
        "tier_code": tier.upper() if tier else None, "agent_name": agent, "state": state.upper() if state else None,
        "country": country, "post_code": post_i, "dob": dob.isoformat() if dob else None,
        "is_active": active.upper() if active else None,
        # derived columns
        "age": compute_age(dob, feed) if dob else None,
        "days_since_flight": days,
        # never-flown => not flagged: the rule is "days since flight > 90", undefined without a flight
        "stale_member": int(days is not None and days > config.STALE_AFTER_DAYS),
        "feed_date": raw["feed_date"], "source_file": raw["source_file"], "source_row": raw["source_row"],
    }
    return res


# ---------------------------------------------------------------- redemptions
@dataclass
class RedemptionResult:
    rows: list[dict] = field(default_factory=list)
    errors: list[tuple[int | None, list[str]]] = field(default_factory=list)   # (index in array, codes)


def flatten_redemption_doc(doc: object, source_file: str) -> RedemptionResult:
    """One member-day JSON document -> one row per transaction, each validated independently so a
    single bad transaction never rejects its siblings."""
    out = RedemptionResult()
    if not isinstance(doc, dict):
        out.errors.append((None, ["R00_NOT_AN_OBJECT"]))
        return out
    mid = _txt(doc.get("member_id"))
    try:
        feed = parse_date(doc.get("feed_date"), "ymd8")
    except ValueError:
        feed = None
    doc_errs = []
    if not mid:
        doc_errs.append("R01_MISSING_MEMBER_ID")
    if feed is None:
        doc_errs.append("R02_BAD_FEED_DATE")
    reds = doc.get("redemptions")
    if reds is None:
        reds = []
    if not isinstance(reds, list):
        doc_errs.append("R03_REDEMPTIONS_NOT_AN_ARRAY")
    if doc_errs:
        out.errors.append((None, doc_errs))
        return out
    for i, t in enumerate(reds):
        errs = []
        if not isinstance(t, dict):
            out.errors.append((i, ["R00_NOT_AN_OBJECT"]))
            continue
        txn = _txt(t.get("txn_id"))
        if not txn:
            errs.append("R04_MISSING_TXN_ID")
        try:
            txn_date = parse_date(t.get("txn_date"), "ymd8")
            if txn_date is None:
                errs.append("R05_MISSING_TXN_DATE")
            elif txn_date > feed:
                errs.append("R06_TXN_AFTER_FEED_DATE")
        except ValueError:
            txn_date = None
            errs.append("R05_BAD_TXN_DATE")
        miles = t.get("miles_redeemed")
        try:
            miles_i = int(miles) if not isinstance(miles, bool) and float(miles) == int(float(miles)) else None
        except (TypeError, ValueError):
            miles_i = None
        if miles_i is None:
            errs.append("R07_BAD_MILES")
        elif miles_i <= 0:
            errs.append("R08_NON_POSITIVE_MILES")
        status = (_txt(t.get("status")) or "").upper()
        if status not in config.VALID_REDEMPTION_STATUS:
            errs.append("R09_UNKNOWN_STATUS")
        if errs:
            out.errors.append((i, errs))
            continue
        out.rows.append({"txn_id": txn, "member_id": mid, "txn_date": txn_date.isoformat(),
                         "partner": _txt(t.get("partner")), "miles_redeemed": miles_i, "status": status,
                         "feed_date": feed.isoformat(), "source_file": source_file})
    return out

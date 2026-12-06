import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from skypoints.dates import compact_is_ambiguous, parse_date, parse_dmy8, parse_mdy_compact  # noqa: E402
from skypoints.validation import compute_age, flatten_redemption_doc, process_member  # noqa: E402
from skypoints.warehouse import Warehouse  # noqa: E402

SAMPLE = Path(__file__).resolve().parents[1] / "data" / "sample"
HEADER = "|H|Member_Name|Member_Id|Enrollment_Date|Last_Flight_Date|Tier_Code|Agent_Name|State|Country|DOB|Is_Active\n"


def write_flat(tmp_path, name, *details):
    p = tmp_path / name
    p.write_text(HEADER + "".join(f"|D|{d}\n" for d in details))
    return p


def raw(**kw):
    base = dict(member_name="Ann", member_id="1", enrollment_date="20200101", last_flight_date="20231201",
                tier_code="GLD", agent_name="Sam", state="CA", country="USA", post_code=None, dob="03051985",
                is_active="A", kind="flat", source_file="f", source_row=2, feed_date="2024-01-15",
                structural_error=None)
    base.update(kw)
    return base


# ------------------------------------------------------------------ dates
def test_dob_lost_leading_zero_is_recovered():
    assert parse_dmy8("3051985") == parse_dmy8("03051985") == date(1985, 5, 3)


@pytest.mark.parametrize("s,expected", [("6152022", date(2022, 6, 15)), ("12282021", date(2021, 12, 28)),
                                        ("1052022", date(2022, 1, 5))])
def test_usa_compact_dates(s, expected):
    assert parse_mdy_compact(s) == expected


def test_ambiguity_is_detected():
    assert compact_is_ambiguous("1052022") and not compact_is_ambiguous("6152022")


def test_invalid_date_raises_but_null_tokens_do_not():
    with pytest.raises(ValueError):
        parse_date("2021-13-13", "iso")
    assert parse_date("NULL", "iso") is None and parse_date("", "ymd8") is None


# ------------------------------------------------------- derived columns
def test_age_handles_birthday_not_yet_reached():
    assert compute_age(date(1985, 5, 3), date(2024, 5, 2)) == 38
    assert compute_age(date(1985, 5, 3), date(2024, 5, 3)) == 39


@pytest.mark.parametrize("flight,stale", [("20231017", 0),   # exactly 90 days before 2024-01-15
                                          ("20231016", 1),   # 91 days
                                          (None, 0)])         # never flown => not flagged
def test_stale_boundary_is_strictly_greater_than_90(flight, stale):
    assert process_member(raw(last_flight_date=flight)).clean["stale_member"] == stale


# ------------------------------------------------------------ validation
def test_valid_row_is_cleaned_and_typed():
    c = process_member(raw(post_code="12345")).clean
    assert (c["enrollment_date"], c["dob"], c["age"], c["post_code"]) == ("2020-01-01", "1985-05-03", 38, 12345)


@pytest.mark.parametrize("override,code", [
    (dict(member_name=""), "B01_MISSING_MEMBER_NAME"),
    (dict(member_id=None), "B02_MISSING_MEMBER_ID"),
    (dict(country=""), "B03_MISSING_COUNTRY"),
    (dict(enrollment_date="20240230"), "B04_UNPARSEABLE_ENROLLMENT_DATE"),
    (dict(enrollment_date=""), "B04_MISSING_ENROLLMENT_DATE"),
    (dict(enrollment_date="20990101"), "B05_ENROLLMENT_IN_FUTURE"),
    (dict(member_id="1" * 19), "B06_MEMBER_ID_TOO_LONG"),
    (dict(country="US'; DROP TABLE x;--"), "B08_INVALID_COUNTRY_CODE"),
])
def test_blocking_errors_reject_the_row(override, code):
    res = process_member(raw(**override))
    assert code in res.errors and res.clean is None


@pytest.mark.parametrize("override,code", [
    (dict(tier_code="XXX"), "W05_UNKNOWN_TIER_CODE"),
    (dict(is_active="Z"), "W06_INVALID_IS_ACTIVE"),
    (dict(dob="31021990"), "W02_UNPARSEABLE_DOB"),
    (dict(dob="3051985"), "W10_DOB_LOST_LEADING_ZERO"),
    (dict(agent_name=""), "W08_MISSING_AGENT_NAME"),
    (dict(last_flight_date="20100101"), "W04_FLIGHT_BEFORE_ENROLLMENT"),
    (dict(post_code="ABC"), "W07_POST_CODE_NOT_NUMERIC"),
    (dict(country="PHIL"), None),
])
def test_warnings_keep_the_row(override, code):
    res = process_member(raw(**override))
    assert res.clean is not None
    if code:
        assert code in [w[0] for w in res.warnings]


def test_country_aliases_are_normalised():
    assert process_member(raw(country="aus")).clean["country"] == "AU"


def test_structural_error_rejected():
    assert process_member(raw(structural_error="COLUMN_COUNT_MISMATCH:3!=10")).errors == ["B00_COLUMN_COUNT_MISMATCH"]


# --------------------------------------------------------------- sources
def test_provided_sample_files_load_and_aus_bad_enrollment_is_rejected():
    wh = Warehouse()
    fd = date(2022, 9, 1)
    s = [wh.load_members(SAMPLE / "IND.csv", "ind", fd), wh.load_members(SAMPLE / "USA.csv", "usa", fd),
         wh.load_members(SAMPLE / "AUS.xlsx", "aus", fd)]
    assert [(x["staged"], x["rejected"]) for x in s] == [(3, 0), (3, 0), (2, 1)]
    assert wh.con.execute("SELECT error_codes FROM reject_member").fetchone()[0] == '["B04_UNPARSEABLE_ENROLLMENT_DATE"]'
    assert wh.con.execute("SELECT 1 FROM warning_member WHERE warning_code='W12_LITERAL_NULL_STRING'").fetchone()


def test_country_extract_ids_do_not_collide():
    wh = Warehouse()
    wh.load_members(SAMPLE / "IND.csv", "ind", date(2022, 9, 1))
    wh.load_members(SAMPLE / "USA.csv", "usa", date(2022, 9, 1))
    ids = [r[0] for r in wh.con.execute("SELECT member_id FROM v_member_current")]
    assert len(ids) == len(set(ids)) == 6


def test_header_driven_columns_tolerate_post_code(tmp_path):
    p = tmp_path / "members_20240115.txt"
    p.write_text("|H|Member_Name|Member_Id|Enrollment_Date|Post_Code|Country\n|D|Ann|1|20200101|90210|USA\n")
    wh = Warehouse()
    assert wh.load_members(p, "flat")["staged"] == 1
    assert wh.con.execute("SELECT post_code FROM core_member_usa").fetchone()[0] == 90210


def test_wrong_column_count_goes_to_reject(tmp_path):
    p = write_flat(tmp_path, "members_20240115.txt", "Ann|1|20200101")
    wh = Warehouse()
    assert wh.load_members(p, "flat")["rejected"] == 1


# ---------------------------------------------------- latest record wins
def test_member_who_moved_country_lives_in_exactly_one_table(tmp_path):
    wh = Warehouse()
    wh.load_members(write_flat(tmp_path, "members_20240114.txt", "Ravi|7|20100101|20121013|SLV|Sam|TN|IND|03051985|A"), "flat")
    wh.load_members(write_flat(tmp_path, "members_20240115.txt", "Ravi|7|20100101|20240110|SLV|Sam|ON|CAN|03051985|A"), "flat")
    assert wh.con.execute("SELECT COUNT(*) FROM core_member_india").fetchone()[0] == 0
    assert wh.con.execute("SELECT country, last_flight_date FROM core_member_canada").fetchone()[:] == ("CAN", "2024-01-10")
    assert wh.con.execute("SELECT COUNT(*) FROM v_member_current WHERE member_id='7'").fetchone()[0] == 1


def test_older_file_replayed_later_does_not_overwrite_newer_country(tmp_path):
    wh = Warehouse()
    wh.load_members(write_flat(tmp_path, "members_20240115.txt", "Ravi|7|20100101|20240110|SLV|Sam|ON|CAN|03051985|A"), "flat")
    wh.load_members(write_flat(tmp_path, "members_20240114.txt", "Ravi|7|20100101|20121013|SLV|Sam|TN|IND|03051985|A"), "flat")
    rows = wh.con.execute("SELECT country FROM v_member_current WHERE member_id='7'").fetchall()
    assert [r[0] for r in rows] == ["CAN"]          # stale replay must not drag the member back to India


def test_duplicate_member_in_one_file_latest_flight_wins(tmp_path):
    wh = Warehouse()
    p = write_flat(tmp_path, "members_20240115.txt",
                   "Ann|1|20200101|20230101|SLV|Sam|CA|USA|03051985|A",
                   "Ann|1|20200101|20231201|GLD|Sam|CA|USA|03051985|A")
    wh.load_members(p, "flat")
    assert wh.con.execute("SELECT tier_code FROM v_member_current WHERE member_id='1'").fetchone()[0] == "GLD"


def test_reloading_same_file_is_idempotent(tmp_path):
    wh = Warehouse()
    p = write_flat(tmp_path, "members_20240115.txt", "Ann|1|20200101|20231201|GLD|Sam|CA|USA|03051985|A")
    wh.load_members(p, "flat")
    assert wh.load_members(p, "flat")["skipped"] is True
    assert wh.con.execute("SELECT COUNT(*) FROM raw_member").fetchone()[0] == 1


def test_new_country_gets_its_own_table_on_the_fly(tmp_path):
    wh = Warehouse()
    wh.load_members(write_flat(tmp_path, "members_20240115.txt", "Zed|9|20200101|20231201|GLD|Sam|X|NZ|03051985|A"), "flat")
    assert wh.con.execute("SELECT COUNT(*) FROM core_member_nz").fetchone()[0] == 1


# ------------------------------------------------------------ redemptions
DOC = {"member_id": "223457", "feed_date": "20240115", "redemptions": [
    {"txn_id": "RX1", "txn_date": "20240110", "partner": "AeroLink", "miles_redeemed": 12000, "status": "COMPLETED"},
    {"txn_id": "RX2", "txn_date": "20240113", "partner": "SkyPoints", "miles_redeemed": 5000, "status": "pending"}]}


def test_json_is_flattened_to_one_row_per_transaction():
    res = flatten_redemption_doc(DOC, "f")
    assert [r["txn_id"] for r in res.rows] == ["RX1", "RX2"]
    assert res.rows[1]["status"] == "PENDING" and res.rows[0]["member_id"] == "223457"


def test_one_bad_transaction_does_not_reject_its_siblings():
    doc = json.loads(json.dumps(DOC))
    doc["redemptions"][0]["miles_redeemed"] = -5
    res = flatten_redemption_doc(doc, "f")
    assert len(res.rows) == 1 and res.errors == [(0, ["R08_NON_POSITIVE_MILES"])]


@pytest.mark.parametrize("doc", [{"feed_date": "20240115", "redemptions": []}, "not an object",
                                 {"member_id": "1", "feed_date": "bad", "redemptions": []},
                                 {"member_id": "1", "feed_date": "20240115", "redemptions": "x"}])
def test_bad_documents_are_reported_not_crashed(doc):
    assert flatten_redemption_doc(doc, "f").errors


def test_empty_redemptions_array_is_valid():
    res = flatten_redemption_doc({"member_id": "1", "feed_date": "20240115", "redemptions": []}, "f")
    assert res.rows == [] and res.errors == []


def test_txn_resent_by_newer_feed_replaces_older(tmp_path):
    wh = Warehouse()
    for day, status in (("20240115", "PENDING"), ("20240116", "COMPLETED")):
        d = {"member_id": "1", "feed_date": day, "redemptions": [
            {"txn_id": "RX1", "txn_date": "20240110", "partner": "A", "miles_redeemed": 10, "status": status}]}
        p = tmp_path / f"redemptions_{day}.jsonl"
        p.write_text(json.dumps(d) + "\n")
        wh.load_redemptions(p)
    assert wh.con.execute("SELECT status FROM core_redemption").fetchall()[0][0] == "COMPLETED"
    assert wh.con.execute("SELECT COUNT(*) FROM core_redemption").fetchone()[0] == 1


def test_invalid_json_line_is_rejected(tmp_path):
    p = tmp_path / "redemptions_20240115.jsonl"
    p.write_text('{"broken": \n')
    wh = Warehouse()
    assert wh.load_redemptions(p)["rejected"] == 1


# ------------------------------------------------- end to end + checks
def test_full_sample_passes_all_error_level_checks():
    from skypoints.cli import demo
    assert demo(":memory:") == 0


def test_checks_catch_a_corrupted_core_table(tmp_path):
    wh = Warehouse()
    wh.load_members(write_flat(tmp_path, "members_20240115.txt", "Ann|1|20200101|20231201|GLD|Sam|CA|USA|03051985|A"), "flat")
    wh.con.execute("CREATE TABLE core_member_bad AS SELECT * FROM core_member_usa")   # same member in 2 countries
    wh._refresh_view()
    failed = {c["name"] for c in wh.run_checks() if c["failing_rows"] and c["severity"] == "error"}
    assert "V1_member_id_unique_across_country_tables" in failed


def test_redemption_join_keeps_orphans_visible(tmp_path):
    wh = Warehouse()
    wh.load_members(write_flat(tmp_path, "members_20240115.txt", "Ann|1|20200101|20231201|GLD|Sam|CA|USA|03051985|A"), "flat")
    docs = [{"member_id": m, "feed_date": "20240115", "redemptions": [
        {"txn_id": f"T{m}", "txn_date": "20240110", "partner": "A", "miles_redeemed": 1, "status": "COMPLETED"}]}
        for m in ("1", "404")]
    p = tmp_path / "redemptions_20240115.jsonl"
    p.write_text("\n".join(json.dumps(d) for d in docs))
    wh.load_redemptions(p)
    joined = {r["member_id"]: r["member_name"] for r in wh.view_redemptions_with_member()}
    assert joined == {"1": "Ann", "404": None}
    orphan = next(c for c in wh.run_checks() if c["name"].startswith("R2"))
    assert orphan["failing_rows"] == 1 and orphan["severity"] == "warning"

"""Command line:  python -m skypoints <command>

  demo                      load every sample file in order and print a report
  members FILE --source S   load one member file (S = flat | ind | usa | aus)
  redemptions FILE          load one JSON-lines redemption feed
  check                     run post-load integrity checks (exit 1 on an error-severity failure)
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from .warehouse import Warehouse

SAMPLE = Path(__file__).resolve().parents[2] / "data" / "sample"
COUNTRY_EXTRACT_FEED_DATE = date(2022, 9, 1)   # the provided IND/USA/AUS extracts carry no date of their own


def _print_checks(wh: Warehouse) -> int:
    failed = 0
    for c in wh.run_checks():
        ok = c["failing_rows"] == 0
        mark = "PASS" if ok else ("FAIL" if c["severity"] == "error" else "WARN")
        print(f"  [{mark}] {c['name']}: {c['failing_rows']} row(s)")
        if not ok:
            print(f"         e.g. {json.dumps(c['sample'][:2])}")
            failed += c["severity"] == "error"
    return failed


def demo(db: str) -> int:
    if db != ":memory:" and Path(db).exists():
        Path(db).unlink()
    Path(db).parent.mkdir(parents=True, exist_ok=True) if db != ":memory:" else None
    wh = Warehouse(db)
    steps = [("members", "ind", SAMPLE / "IND.csv", COUNTRY_EXTRACT_FEED_DATE),
             ("members", "usa", SAMPLE / "USA.csv", COUNTRY_EXTRACT_FEED_DATE),
             ("members", "aus", SAMPLE / "AUS.xlsx", COUNTRY_EXTRACT_FEED_DATE),
             ("members", "flat", SAMPLE / "members_20240114.txt", None),
             ("members", "flat", SAMPLE / "members_20240115.txt", None),
             ("redemptions", None, SAMPLE / "redemptions_20240115.jsonl", None)]
    print("== LOAD ==")
    for kind, src, path, fd in steps:
        stats = wh.load_members(path, src, fd) if kind == "members" else wh.load_redemptions(path)
        print(" ", stats)
    print("\n== PER-COUNTRY TABLES ==")
    for t in sorted(wh._core_tables()):
        print(f"  {t}")
        for r in wh.con.execute(f"SELECT member_id, member_name, tier_code, last_flight_date, age, stale_member, feed_date FROM {t} ORDER BY 1"):
            print("    ", dict(r))
    print("\n== REJECTED MEMBERS ==")
    for r in wh.con.execute("SELECT source_file, source_row, error_codes FROM reject_member"):
        print("  ", dict(r))
    print("\n== WARNINGS (by code) ==")
    for r in wh.con.execute("SELECT warning_code, COUNT(*) n FROM warning_member GROUP BY 1 ORDER BY 1"):
        print("  ", dict(r))
    print("\n== REDEMPTIONS JOINED TO MEMBERS ==")
    for r in wh.view_redemptions_with_member():
        print("  ", r)
    print("\n== REJECTED REDEMPTIONS ==")
    for r in wh.con.execute("SELECT source_row, error_codes FROM reject_redemption"):
        print("  ", dict(r))
    print("\n== CHECKS ==")
    return _print_checks(wh)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="skypoints")
    p.add_argument("--db", default="out/skypoints.db")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo")
    m = sub.add_parser("members"); m.add_argument("file"); m.add_argument("--source", required=True, choices=["flat", "ind", "usa", "aus"])
    m.add_argument("--feed-date", type=date.fromisoformat)
    r = sub.add_parser("redemptions"); r.add_argument("file")
    sub.add_parser("check")
    a = p.parse_args(argv)
    if a.cmd == "demo":
        return demo(a.db)
    Path(a.db).parent.mkdir(parents=True, exist_ok=True)
    wh = Warehouse(a.db)
    if a.cmd == "members":
        print(wh.load_members(Path(a.file), a.source, a.feed_date))
    elif a.cmd == "redemptions":
        print(wh.load_redemptions(Path(a.file)))
    else:
        return 1 if _print_checks(wh) else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

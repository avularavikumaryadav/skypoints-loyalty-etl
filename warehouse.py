"""Local (SQLite) implementation of the same pipeline that sql/*.sql defines for Snowflake.

Same layers: raw_* -> stg_* (+ reject/warning) -> core_member_<country>; same set-based split.
Python only loops over *files* and over *countries*; row-level work is SQL.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date
from pathlib import Path

from . import config
from .readers import RAW_FIELDS, read_members
from .validation import flatten_redemption_doc, process_member

MEMBER_COLS = ["member_id", "member_name", "enrollment_date", "last_flight_date", "tier_code", "agent_name",
               "state", "country", "post_code", "dob", "is_active", "age", "days_since_flight",
               "stale_member", "feed_date", "source_file", "source_row"]
CORE_COLS = [c for c in MEMBER_COLS if c not in ("days_since_flight", "source_row")]

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS raw_member (
  {', '.join(f + ' TEXT' for f in RAW_FIELDS)}, kind TEXT, source_file TEXT NOT NULL,
  source_row INTEGER NOT NULL, feed_date TEXT NOT NULL, structural_error TEXT,
  loaded_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS loaded_file (source_file TEXT PRIMARY KEY, kind TEXT, loaded_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS stg_member (
  member_id TEXT NOT NULL, member_name TEXT NOT NULL, enrollment_date TEXT NOT NULL, last_flight_date TEXT,
  tier_code TEXT, agent_name TEXT, state TEXT, country TEXT NOT NULL, post_code INTEGER, dob TEXT,
  is_active TEXT, age INTEGER, days_since_flight INTEGER, stale_member INTEGER, feed_date TEXT NOT NULL,
  source_file TEXT NOT NULL, source_row INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ix_stg_member ON stg_member(member_id);
CREATE TABLE IF NOT EXISTS reject_member (source_file TEXT, source_row INTEGER, feed_date TEXT,
  raw_record TEXT, error_codes TEXT);
CREATE TABLE IF NOT EXISTS warning_member (source_file TEXT, source_row INTEGER, member_id TEXT,
  warning_code TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS raw_redemption (payload TEXT, source_file TEXT, source_row INTEGER);
CREATE TABLE IF NOT EXISTS reject_redemption (source_file TEXT, source_row INTEGER, raw_record TEXT, error_codes TEXT);
CREATE TABLE IF NOT EXISTS core_redemption (txn_id TEXT PRIMARY KEY, member_id TEXT NOT NULL, txn_date TEXT NOT NULL,
  partner TEXT, miles_redeemed INTEGER NOT NULL, status TEXT NOT NULL, feed_date TEXT NOT NULL, source_file TEXT NOT NULL);
"""

CORE_PREFIX = "core_member_"


def _core_table(code: str) -> str:
    suffix = next((s for c, s in config.COUNTRY_REF.values() if c == code), code)
    if not re.fullmatch(r"[A-Z0-9_]{1,30}", suffix):      # country values come from data: never trust them in DDL
        raise ValueError(f"unsafe country suffix {suffix!r}")
    return CORE_PREFIX + suffix.lower()


class Warehouse:
    def __init__(self, path: str | Path = ":memory:"):
        self.con = sqlite3.connect(str(path))
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)

    # ------------------------------------------------------------------ members
    def load_members(self, path: Path, source: str, feed_date: date | None = None) -> dict:
        """RAW -> STG (typed, validated, derived) -> CORE (country split). Idempotent per file name."""
        path = Path(path)
        if self.con.execute("SELECT 1 FROM loaded_file WHERE source_file=?", (path.name,)).fetchone():
            return {"file": path.name, "skipped": True}
        raw_rows = list(read_members(path, source, feed_date))
        stats = {"file": path.name, "raw": len(raw_rows), "staged": 0, "rejected": 0, "warnings": 0, "skipped": False}
        with self.con:
            self.con.executemany(
                f"INSERT INTO raw_member ({', '.join(RAW_FIELDS)}, kind, source_file, source_row, feed_date, structural_error) "
                f"VALUES ({', '.join(':' + f for f in RAW_FIELDS)}, :kind, :source_file, :source_row, :feed_date, :structural_error)",
                raw_rows)
            clean_rows = []
            for raw in raw_rows:
                res = process_member(raw)
                for code, detail in res.warnings:
                    self.con.execute("INSERT INTO warning_member VALUES (?,?,?,?,?)",
                                     (raw["source_file"], raw["source_row"], raw["member_id"], code, detail))
                    stats["warnings"] += 1
                if res.errors:
                    self.con.execute("INSERT INTO reject_member VALUES (?,?,?,?,?)",
                                     (raw["source_file"], raw["source_row"], raw["feed_date"],
                                      json.dumps({k: raw[k] for k in RAW_FIELDS}), json.dumps(res.errors)))
                    stats["rejected"] += 1
                else:
                    clean_rows.append(res.clean)
            self.con.executemany(
                f"INSERT INTO stg_member ({', '.join(MEMBER_COLS)}) VALUES ({', '.join(':' + c for c in MEMBER_COLS)})",
                clean_rows)
            stats["staged"] = len(clean_rows)
            self.con.execute("INSERT INTO loaded_file(source_file, kind) VALUES (?,?)", (path.name, source))
            stats["moved"] = self._split_by_country({r["member_id"] for r in clean_rows})
        return stats

    def _core_tables(self) -> list[str]:
        return [r[0] for r in self.con.execute("SELECT name FROM sqlite_master WHERE type='table'")
                if r[0].startswith(CORE_PREFIX)]

    def _split_by_country(self, member_ids: set[str]) -> int:
        """Latest record wins. Winner = max(feed_date, last_flight_date, source_row) over the member's
        FULL staged history; its country picks the table; the member is removed from every other table.
        Returns the number of members that changed country."""
        if not member_ids:
            return 0
        con = self.con
        con.execute("CREATE TEMP TABLE IF NOT EXISTS tmp_batch(member_id TEXT PRIMARY KEY)")
        con.execute("DELETE FROM tmp_batch")
        con.executemany("INSERT INTO tmp_batch VALUES (?)", [(m,) for m in member_ids])
        con.execute("DROP TABLE IF EXISTS tmp_winners")
        con.execute(f"""
            CREATE TEMP TABLE tmp_winners AS
            SELECT {', '.join(CORE_COLS)} FROM (
              SELECT s.*, ROW_NUMBER() OVER (
                  PARTITION BY s.member_id
                  ORDER BY s.feed_date DESC, s.last_flight_date DESC, s.source_row DESC) AS rn
              FROM stg_member s JOIN tmp_batch b USING (member_id)) WHERE rn = 1""")
        countries = [r[0] for r in con.execute("SELECT DISTINCT country FROM tmp_winners")]
        tables = {c: _core_table(c) for c in countries}
        for t in tables.values():
            con.execute(f"CREATE TABLE IF NOT EXISTS {t} (member_id TEXT PRIMARY KEY, member_name TEXT NOT NULL, "
                        "enrollment_date TEXT NOT NULL, last_flight_date TEXT, tier_code TEXT, agent_name TEXT, "
                        "state TEXT, country TEXT NOT NULL, post_code INTEGER, dob TEXT, is_active TEXT, age INTEGER, "
                        "stale_member INTEGER, feed_date TEXT NOT NULL, source_file TEXT NOT NULL, "
                        "updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        moved = 0
        table_country = {t: c for c, t in tables.items()}
        for t in self._core_tables():
            # Remove members whose winning row belongs to a different country. A table with no winners
            # in this batch owns none of them, so every batch member present there has moved away.
            owner = table_country.get(t)
            if owner:
                cur = con.execute(f"DELETE FROM {t} WHERE member_id IN "
                                  "(SELECT member_id FROM tmp_winners WHERE country <> ?)", (owner,))
            else:
                cur = con.execute(f"DELETE FROM {t} WHERE member_id IN (SELECT member_id FROM tmp_winners)")
            moved += cur.rowcount
        for c, t in tables.items():
            con.execute(f"INSERT OR REPLACE INTO {t} ({', '.join(CORE_COLS)}) "
                        f"SELECT {', '.join(CORE_COLS)} FROM tmp_winners WHERE country = ?", (c,))
        self._refresh_view()
        return moved

    def _refresh_view(self) -> None:
        tables = sorted(self._core_tables())
        self.con.execute("DROP VIEW IF EXISTS v_member_current")
        if tables:
            union = " UNION ALL ".join(f"SELECT {', '.join(CORE_COLS)} FROM {t}" for t in tables)
            self.con.execute(f"CREATE VIEW v_member_current AS {union}")

    # -------------------------------------------------------------- redemptions
    def load_redemptions(self, path: Path) -> dict:
        path = Path(path)
        if self.con.execute("SELECT 1 FROM loaded_file WHERE source_file=?", (path.name,)).fetchone():
            return {"file": path.name, "skipped": True}
        stats = {"file": path.name, "documents": 0, "loaded": 0, "rejected": 0, "skipped": False}
        with self.con, open(path, encoding="utf-8") as fh:
            for n, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                stats["documents"] += 1
                self.con.execute("INSERT INTO raw_redemption VALUES (?,?,?)", (line.strip(), path.name, n))
                try:
                    doc = json.loads(line)
                except json.JSONDecodeError:
                    self._reject_red(path.name, n, line.strip(), ["R10_INVALID_JSON"]); stats["rejected"] += 1
                    continue
                res = flatten_redemption_doc(doc, path.name)
                for idx, codes in res.errors:
                    snippet = doc if idx is None or not isinstance(doc, dict) else {**doc, "redemptions": [doc["redemptions"][idx]]}
                    self._reject_red(path.name, n, json.dumps(snippet), codes); stats["rejected"] += 1
                for r in res.rows:
                    prior = self.con.execute("SELECT member_id FROM core_redemption WHERE txn_id=?",
                                             (r["txn_id"],)).fetchone()
                    if prior and prior["member_id"] != r["member_id"]:
                        # same txn_id claimed by two members: keep the first, quarantine the newcomer
                        self._reject_red(path.name, n, json.dumps(r), ["R11_TXN_ID_MEMBER_CONFLICT"])
                        stats["rejected"] += 1
                        continue
                    # dedupe on txn_id: a re-sent transaction is replaced only by an equal-or-newer feed
                    self.con.execute(
                        "INSERT INTO core_redemption VALUES (:txn_id,:member_id,:txn_date,:partner,:miles_redeemed,"
                        ":status,:feed_date,:source_file) ON CONFLICT(txn_id) DO UPDATE SET member_id=excluded.member_id,"
                        "txn_date=excluded.txn_date, partner=excluded.partner, miles_redeemed=excluded.miles_redeemed,"
                        "status=excluded.status, feed_date=excluded.feed_date, source_file=excluded.source_file "
                        "WHERE excluded.feed_date >= core_redemption.feed_date", r)
                    stats["loaded"] += 1
            self.con.execute("INSERT INTO loaded_file(source_file, kind) VALUES (?, 'redemption')", (path.name,))
        return stats

    def _reject_red(self, f, n, raw, codes):
        self.con.execute("INSERT INTO reject_redemption VALUES (?,?,?,?)", (f, n, raw, json.dumps(codes)))

    # -------------------------------------------------------------------- checks
    def run_checks(self) -> list[dict]:
        """Post-load invariants. Returns one dict per check: {name, severity, failing_rows, sample}."""
        con = self.con
        has_view = con.execute("SELECT 1 FROM sqlite_master WHERE name='v_member_current'").fetchone()
        checks = {
            ("V1_member_id_unique_across_country_tables", "error"):
                "SELECT member_id, COUNT(*) c FROM v_member_current GROUP BY 1 HAVING c > 1" if has_view else None,
            ("V2_member_in_more_than_one_country", "error"):
                "SELECT member_id, COUNT(DISTINCT country) c FROM v_member_current GROUP BY 1 HAVING c > 1" if has_view else None,
            ("V3_mandatory_fields_present_in_core", "error"):
                "SELECT member_id FROM v_member_current WHERE member_name IS NULL OR member_name='' "
                "OR enrollment_date IS NULL OR country IS NULL" if has_view else None,
            ("V4_row_reconciliation_raw_eq_stg_plus_reject", "error"):
                "SELECT (SELECT COUNT(*) FROM raw_member) - (SELECT COUNT(*) FROM stg_member) "
                "- (SELECT COUNT(*) FROM reject_member) AS diff WHERE diff <> 0",
            ("V5_age_and_stale_consistent", "error"):
                f"SELECT member_id FROM stg_member WHERE (age IS NOT NULL AND age NOT BETWEEN 0 AND {config.MAX_AGE}) "
                f"OR stale_member <> (COALESCE(days_since_flight,0) > {config.STALE_AFTER_DAYS})",
            ("V6_stg_has_one_winner_per_member_in_core", "error"):
                "SELECT s.member_id FROM (SELECT DISTINCT member_id FROM stg_member) s "
                "LEFT JOIN v_member_current c USING (member_id) WHERE c.member_id IS NULL" if has_view else None,
            ("R1_redemption_txn_id_unique", "error"):
                "SELECT txn_id, COUNT(*) c FROM core_redemption GROUP BY 1 HAVING c > 1",
            ("R2_orphan_redemptions_unknown_member", "warning"):
                "SELECT r.txn_id, r.member_id FROM core_redemption r LEFT JOIN v_member_current m "
                "USING (member_id) WHERE m.member_id IS NULL" if has_view else
                "SELECT txn_id, member_id FROM core_redemption",
            ("W1_members_with_duplicate_rows_in_one_feed", "warning"):
                "SELECT source_file, member_id, COUNT(*) c FROM stg_member GROUP BY 1,2 HAVING c > 1",
            ("W2_same_name_and_dob_different_member_id", "warning"):
                "SELECT member_name, dob, COUNT(DISTINCT member_id) c FROM v_member_current "
                "WHERE dob IS NOT NULL GROUP BY 1,2 HAVING c > 1" if has_view else None,
        }
        out = []
        for (name, severity), sql in checks.items():
            if sql is None:
                continue
            rows = [dict(r) for r in con.execute(sql)]
            out.append({"name": name, "severity": severity, "failing_rows": len(rows), "sample": rows[:5]})
        return out

    def view_redemptions_with_member(self) -> list[dict]:
        """Join-back: redemption -> member profile through the unified country view (LEFT keeps orphans)."""
        return [dict(r) for r in self.con.execute(
            "SELECT r.txn_id, r.txn_date, r.partner, r.miles_redeemed, r.status, r.member_id, "
            "m.member_name, m.country, m.tier_code, m.stale_member "
            "FROM core_redemption r LEFT JOIN v_member_current m USING (member_id) ORDER BY r.txn_id")]

# SkyPoints Member & Redemption ETL

Splits a global loyalty member base into per-country tables ("latest record wins" when a member moves
country), derives `Age` and `Stale_Member`, flattens the partner JSON redemption feed, and validates
everything on the way in.

Two implementations of the **same** pipeline:

| | Where | Purpose |
|---|---|---|
| Production design | `sql/01..05_*.sql` (Snowflake) | What would run at billions of rows/day |
| Runnable reference | `src/skypoints/` (Python stdlib + SQLite) | Executable, tested proof of the logic and the rules |

> The Snowflake scripts were written to Snowflake syntax but **not executed** here (no Snowflake account in
> the build environment). The Python/SQLite version is what the 50 tests exercise.

## Run it (step by step)

```bash
python -m pytest -q                            # 50 tests
PYTHONPATH=src python -m skypoints demo        # loads all sample files, prints tables/rejects/warnings/checks
PYTHONPATH=src python -m skypoints members data/sample/members_20240114.txt --source flat
PYTHONPATH=src python -m skypoints members data/sample/IND.csv --source ind --feed-date 2022-09-01
PYTHONPATH=src python -m skypoints redemptions data/sample/redemptions_20240115.jsonl
PYTHONPATH=src python -m skypoints check       # exit code 1 if an error-level invariant fails
```
Requires Python 3.10+; `openpyxl` only for the AUS `.xlsx`; `pytest` for tests.

## Architecture

```
flat file / IND.csv / USA.csv / AUS.xlsx          JSON redemptions (jsonl)
        │  COPY INTO (idempotent per file)                │  COPY INTO (VARIANT)
        ▼                                                 ▼
  RAW.MEMBER_FEED (all VARCHAR + lineage)        RAW.REDEMPTION_FEED
        │  one set-based pass: TRY_ parse, validate, derive            │ LATERAL FLATTEN
        ├──► STG.MEMBER_REJECT / MEMBER_WARNING                        ├──► STG.REDEMPTION_REJECT
        ▼                                                              ▼
  STG.MEMBER (typed, Age, Days_Since_Flight, Stale_Member)       CORE.REDEMPTION (txn_id unique)
        │  window: latest per member_id → MERGE into winner country,
        │  DELETE from every other country table
        ▼
  CORE.MEMBER_INDIA | _USA | _AUSTRALIA | _CANADA | _PHILIPPINES | … (created on demand)
        └── V_MEMBER_CURRENT (union view) ◄── joined by member_id from CORE.REDEMPTION
```

### Deliverable map
1. **DDL** – `sql/01_ddl.sql` (raw, staging, reject, country template + tables, reference table, view)
2. **Staging + Age + Stale** – `sql/02_load_staging.sql`; Python: `validation.process_member`
3. **Country split, latest wins** – `sql/03_country_split.sql`; Python: `Warehouse._split_by_country`
4. **JSON flatten + join-back** – `sql/04_redemptions.sql`; Python: `flatten_redemption_doc`
5. **Validations** – `sql/05_validations.sql`; Python: `validation.py` + `Warehouse.run_checks`

## Key decisions

- **Latest record wins** = max `(feed_date, last_flight_date, source_row)` over the member's *full staged
  history*, not just today's file. A late-replayed old file therefore cannot move a member back (tested).
  The winner's country picks the table; the member is deleted from every other country table, so
  `member_id` is unique across all country tables (invariant checks V1/V2).
- **Scale**: no row loops. Snowflake: `COPY INTO` (file-level idempotency), `TRY_*` parsing, `QUALIFY ROW_NUMBER`,
  `MERGE`, `LATERAL FLATTEN`, clustering on `member_id`/`txn_date`, incremental on the batch's member_ids.
  Only the (tiny) list of countries is looped. At very large volume, replace "delete from other tables" with a
  `MEMBER_LOCATION(member_id, country)` lookup so a move touches exactly two tables.
- **Reject, never drop**: bad rows go to `*_REJECT` with error codes; `raw = staged + rejected` is checked.
  A bad *transaction* does not reject its sibling transactions in the same JSON document.
- **Join-back**: `redemption.member_id = member.member_id` through `V_MEMBER_CURRENT`, `LEFT JOIN` so orphans stay visible.

## Data issues found in the supplied files, and what the pipeline does

| Issue | Where | Handling |
|---|---|---|
| Enrollment `2021-13-13` (month 13) | `AUS.xlsx` row 3 | **Reject** `B04_UNPARSEABLE_ENROLLMENT_DATE` (enrollment is mandatory) |
| DOB is the literal text `NULL` | `AUS.xlsx` row 1 | Stored as NULL, warn `W12` |
| DOB `3051985` lost its leading zero | staging sample in brief | Left-padded to `03051985`; warn `W10` |
| Header says 11 columns (incl. Post Code) but sample rows/header have 10 | design doc | Parser is **header-driven**, Post Code optional |
| `Country` column called `County` in staging; codes mix `AU`/`IND`/`USA`/`PHIL` | brief | Alias table → one canonical code + table suffix |
| Agent name blank in 4/5 staging rows | brief | Warn `W08` (optional column) |
| Three different date formats (`m/d/yyyy`, `mdyyyy` no separators, Excel/ISO) | IND/USA/AUS | Per-source format; USA compact is ambiguous (`1052022` = 1/05 or 10/5): first valid split used, flagged `W13` |
| IDs `1,2,3` repeat across country extracts | all three | Namespaced (`IND-1`, `USA-1`) so they never look like one member who "moved" |
| Design doc marks **Member Name** (not Member ID) as the key | brief | Not unique, so `member_id` is the business key; duplicate (name, DOB) pairs reported as a warning |
| Same `txn_id` under two members; non-positive miles; unknown status | synthetic JSON | `R11` / `R08` / `R09` quarantined |

## Assumptions (please confirm with the business)

1. Flat-file `DOB` is `DDMMYYYY` (sample `03051985`); IND uses `m/d/yyyy` (`8/13/1982` can only be month-first).
2. `Age` and `Stale_Member` are computed **as of the feed date** (deterministic on replay). Because they age,
   expose them from a view for "today" if consumers need live values.
3. Members who have never flown (`Flight_Date` NULL) are **not** flagged stale; the rule is undefined without a flight.
4. Tier codes allowed: `SLV`, `GLD`, `PLT` (unknown → warning, not rejection, so a new tier isn't silently lost).
5. The IND file's `Individual or Corporate` column has no target column in the spec, so it is not loaded.
6. The provided IND/USA/AUS extracts carry no date; they are loaded with an explicit `--feed-date`.
7. `data/sample/members_2024011[45].txt` and `redemptions_20240115.jsonl` are synthetic, built from the brief's
   examples plus deliberate faults and one country move (Ravi IND → CAN).

## Demo script (for the live interview)
1. `python -m pytest -q` → 50 green. 2. `python -m skypoints demo` → walk through: per-country tables,
Ravi now only in Canada, AUS row rejected with its reason, warnings by code, joined redemptions, checks all PASS.
3. Edit a sample line to break a rule (e.g. blank a name) and re-run to show it land in `reject_member`.

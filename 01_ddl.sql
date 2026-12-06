-- =====================================================================
-- SkyPoints loyalty ETL -- Snowflake DDL
-- Layers:  RAW (landing, all text)  ->  STG (typed + derived)  ->  CORE (per-country targets)
-- Scale notes (billions of rows/day):
--   * RAW is append-only, loaded with COPY INTO from an external stage (idempotent via load metadata).
--   * STG / CORE are clustered on the columns used by MERGE / pruning (member_id, feed_date).
--   * Nothing here is row-by-row; every later step is a set-based statement.
-- =====================================================================

CREATE DATABASE IF NOT EXISTS SKYPOINTS;
CREATE SCHEMA IF NOT EXISTS SKYPOINTS.RAW;
CREATE SCHEMA IF NOT EXISTS SKYPOINTS.STG;
CREATE SCHEMA IF NOT EXISTS SKYPOINTS.CORE;

-- ---------- File formats & stages -----------------------------------
CREATE OR REPLACE FILE FORMAT SKYPOINTS.RAW.FF_MEMBER_PIPE
  TYPE = CSV FIELD_DELIMITER = '|' SKIP_HEADER = 0
  FIELD_OPTIONALLY_ENCLOSED_BY = '"' NULL_IF = ('', 'NULL') TRIM_SPACE = TRUE
  ERROR_ON_COLUMN_COUNT_MISMATCH = FALSE;

CREATE OR REPLACE FILE FORMAT SKYPOINTS.RAW.FF_JSON TYPE = JSON STRIP_OUTER_ARRAY = FALSE;

CREATE STAGE IF NOT EXISTS SKYPOINTS.RAW.STG_MEMBER_FILES      FILE_FORMAT = SKYPOINTS.RAW.FF_MEMBER_PIPE;
CREATE STAGE IF NOT EXISTS SKYPOINTS.RAW.STG_REDEMPTION_FILES  FILE_FORMAT = SKYPOINTS.RAW.FF_JSON;

-- ---------- RAW: landing tables (everything VARCHAR, nothing rejected here) ----
-- The file's leading '|' makes column 1 empty, so positions are shifted by one.
CREATE TABLE IF NOT EXISTS SKYPOINTS.RAW.MEMBER_FEED (
  record_type      VARCHAR,          -- 'H' header / 'D' detail
  member_name      VARCHAR,
  member_id        VARCHAR,
  enrollment_date  VARCHAR,
  last_flight_date VARCHAR,
  tier_code        VARCHAR,
  agent_name       VARCHAR,
  state            VARCHAR,
  country          VARCHAR,
  post_code        VARCHAR,          -- in the design doc but absent from the sample header; nullable
  dob              VARCHAR,
  is_active        VARCHAR,
  -- lineage
  source_file      VARCHAR  NOT NULL,
  source_row       NUMBER   NOT NULL,
  feed_date        DATE     NOT NULL,   -- from file name YYYYMMDD
  loaded_at        TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP()
) CLUSTER BY (feed_date);

CREATE TABLE IF NOT EXISTS SKYPOINTS.RAW.REDEMPTION_FEED (
  payload      VARIANT NOT NULL,       -- one JSON document per member per day
  source_file  VARCHAR NOT NULL,
  source_row   NUMBER  NOT NULL,
  loaded_at    TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP()
);

-- ---------- STG: typed, validated, with derived columns -------------
CREATE TABLE IF NOT EXISTS SKYPOINTS.STG.MEMBER (
  member_id        VARCHAR(18)  NOT NULL,
  member_name      VARCHAR(255) NOT NULL,
  enrollment_date  DATE         NOT NULL,
  last_flight_date DATE,
  tier_code        CHAR(5),
  agent_name       VARCHAR(255),
  state            CHAR(5),
  country          CHAR(5)      NOT NULL,   -- canonical code (see CORE.COUNTRY_REF)
  post_code        NUMBER(5,0),
  dob              DATE,
  is_active        CHAR(1),
  -- derived
  age              NUMBER(3,0),             -- whole years as of feed_date
  days_since_flight NUMBER(8,0),
  stale_member     BOOLEAN,                 -- days_since_flight > 90
  -- lineage / ordering for "latest record wins"
  feed_date        DATE         NOT NULL,
  source_file      VARCHAR      NOT NULL,
  source_row       NUMBER       NOT NULL
) CLUSTER BY (member_id);

-- Rows that fail a blocking rule. Kept (not dropped) so data owners can fix and replay.
CREATE TABLE IF NOT EXISTS SKYPOINTS.STG.MEMBER_REJECT (
  source_file VARCHAR, source_row NUMBER, feed_date DATE,
  raw_record  VARIANT,                -- original row as OBJECT
  error_codes ARRAY,                  -- e.g. ['MISSING_MEMBER_NAME','BAD_ENROLLMENT_DATE']
  rejected_at TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP()
);

-- Non-blocking observations (row still loaded).
CREATE TABLE IF NOT EXISTS SKYPOINTS.STG.MEMBER_WARNING (
  source_file VARCHAR, source_row NUMBER, member_id VARCHAR,
  warning_code VARCHAR, detail VARCHAR,
  logged_at TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS SKYPOINTS.STG.REDEMPTION (
  txn_id         VARCHAR(30)  NOT NULL,
  member_id      VARCHAR(18)  NOT NULL,
  txn_date       DATE         NOT NULL,
  partner        VARCHAR(100),
  miles_redeemed NUMBER(12,0) NOT NULL,
  status         VARCHAR(20)  NOT NULL,
  feed_date      DATE         NOT NULL,
  source_file    VARCHAR      NOT NULL
) CLUSTER BY (txn_date);

CREATE TABLE IF NOT EXISTS SKYPOINTS.STG.REDEMPTION_REJECT (
  source_file VARCHAR, source_row NUMBER, raw_record VARIANT, error_codes ARRAY,
  rejected_at TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP()
);

-- ---------- CORE: reference + per-country targets -------------------
-- Source systems use inconsistent codes (AU, AUS, IND, PHIL ...). This maps them to one canonical code.
CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.COUNTRY_REF (
  alias          VARCHAR(30) PRIMARY KEY,
  canonical_code CHAR(5)     NOT NULL,
  table_suffix   VARCHAR(30) NOT NULL        -- MEMBER_<suffix>
);
INSERT INTO SKYPOINTS.CORE.COUNTRY_REF
SELECT * FROM VALUES
  ('IND','IND','INDIA'),('INDIA','IND','INDIA'),
  ('USA','USA','USA'),('US','USA','USA'),('UNITED STATES','USA','USA'),
  ('AU','AU','AUSTRALIA'),('AUS','AU','AUSTRALIA'),('AUSTRALIA','AU','AUSTRALIA'),
  ('CAN','CAN','CANADA'),('CA','CAN','CANADA'),('CANADA','CAN','CANADA'),
  ('PHIL','PHIL','PHILIPPINES'),('PHL','PHIL','PHILIPPINES'),('PH','PHIL','PHILIPPINES')
  AS v(alias, canonical_code, table_suffix)
WHERE NOT EXISTS (SELECT 1 FROM SKYPOINTS.CORE.COUNTRY_REF);

-- Template for every country table. Create one per country with:
--   CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.MEMBER_<SUFFIX> LIKE SKYPOINTS.CORE.MEMBER_TEMPLATE;
CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.MEMBER_TEMPLATE (
  member_id        VARCHAR(18)  NOT NULL PRIMARY KEY,   -- informational in Snowflake; enforced by MERGE + validation
  member_name      VARCHAR(255) NOT NULL,
  enrollment_date  DATE         NOT NULL,
  last_flight_date DATE,
  tier_code        CHAR(5),
  agent_name       VARCHAR(255),
  state            CHAR(5),
  country          CHAR(5)      NOT NULL,
  post_code        NUMBER(5,0),
  dob              DATE,
  is_active        CHAR(1),
  age              NUMBER(3,0),
  stale_member     BOOLEAN,
  feed_date        DATE         NOT NULL,   -- feed that produced this version
  source_file      VARCHAR      NOT NULL,
  updated_at       TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP()
) CLUSTER BY (member_id);

CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.MEMBER_INDIA       LIKE SKYPOINTS.CORE.MEMBER_TEMPLATE;
CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.MEMBER_USA         LIKE SKYPOINTS.CORE.MEMBER_TEMPLATE;
CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.MEMBER_AUSTRALIA   LIKE SKYPOINTS.CORE.MEMBER_TEMPLATE;
CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.MEMBER_CANADA      LIKE SKYPOINTS.CORE.MEMBER_TEMPLATE;
CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.MEMBER_PHILIPPINES LIKE SKYPOINTS.CORE.MEMBER_TEMPLATE;

-- Flattened redemptions (one row per transaction), deduped on txn_id.
CREATE TABLE IF NOT EXISTS SKYPOINTS.CORE.REDEMPTION (
  txn_id VARCHAR(30) NOT NULL PRIMARY KEY, member_id VARCHAR(18) NOT NULL, txn_date DATE NOT NULL,
  partner VARCHAR(100), miles_redeemed NUMBER(12,0) NOT NULL, status VARCHAR(20) NOT NULL,
  feed_date DATE NOT NULL, source_file VARCHAR NOT NULL
) CLUSTER BY (txn_date);

-- One logical view over every country table (used for joins and global uniqueness checks).
-- Re-generated by the country-split procedure whenever a new country table appears.
CREATE OR REPLACE VIEW SKYPOINTS.CORE.V_MEMBER_CURRENT AS
  SELECT * FROM SKYPOINTS.CORE.MEMBER_INDIA       UNION ALL
  SELECT * FROM SKYPOINTS.CORE.MEMBER_USA         UNION ALL
  SELECT * FROM SKYPOINTS.CORE.MEMBER_AUSTRALIA   UNION ALL
  SELECT * FROM SKYPOINTS.CORE.MEMBER_CANADA      UNION ALL
  SELECT * FROM SKYPOINTS.CORE.MEMBER_PHILIPPINES;

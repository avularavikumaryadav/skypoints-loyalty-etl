-- =====================================================================
-- Deliverable 2: load STG.MEMBER with derived Age and Stale_Member
-- Parameters (Snowflake scripting / task variables):  $feed_date (DATE), $file_pattern
-- =====================================================================

-- 1) Land the file. COPY INTO skips files already loaded (64-day load metadata) => idempotent re-runs.
--    The leading '|' of each line makes $1 empty, so real columns start at $2.
COPY INTO SKYPOINTS.RAW.MEMBER_FEED
  (record_type, member_name, member_id, enrollment_date, last_flight_date, tier_code,
   agent_name, state, country, dob, is_active, source_file, source_row, feed_date)
FROM (
  SELECT $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
         METADATA$FILENAME,
         METADATA$FILE_ROW_NUMBER,
         TO_DATE(REGEXP_SUBSTR(METADATA$FILENAME, '[0-9]{8}'), 'YYYYMMDD')
  FROM @SKYPOINTS.RAW.STG_MEMBER_FILES
)
PATTERN = '.*members_[0-9]{8}\\.txt'
ON_ERROR = 'CONTINUE';

-- 2) Validate + type + derive in ONE set-based pass. TRY_* functions never raise,
--    so bad values become NULL and are caught by the error-code logic below.
CREATE OR REPLACE TEMPORARY TABLE SKYPOINTS.STG.TMP_MEMBER_PARSED AS
WITH src AS (
  SELECT r.*,
         NULLIF(TRIM(r.member_name), '')                        AS name_c,
         NULLIF(TRIM(r.member_id), '')                          AS id_c,
         COALESCE(c.canonical_code, UPPER(NULLIF(TRIM(r.country),''))) AS country_c,
         TRY_TO_DATE(NULLIF(TRIM(r.enrollment_date),''), 'YYYYMMDD')  AS enroll_d,
         TRY_TO_DATE(NULLIF(TRIM(r.last_flight_date),''), 'YYYYMMDD') AS flight_d,
         -- DOB arrives as DDMMYYYY and loses its leading zero in the intermediate tables (3051985).
         TRY_TO_DATE(LPAD(NULLIF(TRIM(r.dob),''), 8, '0'), 'DDMMYYYY') AS dob_d
  FROM SKYPOINTS.RAW.MEMBER_FEED r
  LEFT JOIN SKYPOINTS.CORE.COUNTRY_REF c ON c.alias = UPPER(TRIM(r.country))
  WHERE r.record_type = 'D'
    AND r.feed_date = $feed_date
)
SELECT s.*,
  -- derived columns (as of the feed date => deterministic on replay)
  DATEDIFF('year', dob_d, feed_date)
    - IFF(TO_CHAR(feed_date,'MMDD') < TO_CHAR(dob_d,'MMDD'), 1, 0)  AS age_calc,
  DATEDIFF('day', flight_d, feed_date)                               AS days_since_flight_calc,
  -- Never-flown (NULL flight date) is NOT flagged stale: the rule is "days since flight > 90" and is undefined without a flight.
  COALESCE(DATEDIFF('day', flight_d, feed_date) > 90, FALSE)         AS stale_calc
FROM src s;

-- 3) Good rows -> STG.MEMBER (latest-wins dedup inside the batch happens in the split step).
INSERT INTO SKYPOINTS.STG.MEMBER
SELECT id_c, name_c, enroll_d, flight_d,
       NULLIF(TRIM(tier_code),''), NULLIF(TRIM(agent_name),''), NULLIF(TRIM(state),''), country_c,
       TRY_TO_NUMBER(NULLIF(TRIM(post_code),'')), dob_d, NULLIF(UPPER(TRIM(is_active)),''),
       IFF(dob_d IS NOT NULL AND dob_d <= feed_date, age_calc, NULL), days_since_flight_calc, stale_calc,
       feed_date, source_file, source_row
FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
WHERE name_c IS NOT NULL AND id_c IS NOT NULL AND country_c IS NOT NULL
  AND enroll_d IS NOT NULL AND enroll_d <= feed_date
  AND LENGTH(id_c) <= 18 AND LENGTH(name_c) <= 255;
-- Rejects are written by the checks in 05_validations.sql (same predicates, inverted).

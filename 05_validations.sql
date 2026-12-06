-- =====================================================================
-- Deliverable 5: validations.  Each query returns offending rows; 0 rows == pass.
-- Blocking (reject row)  : B-xx      Non-blocking (warn, keep row): W-xx
-- =====================================================================

-- ---- Row-level, run on RAW/TMP_MEMBER_PARSED -> written to STG.MEMBER_REJECT ----
INSERT INTO SKYPOINTS.STG.MEMBER_REJECT (source_file, source_row, feed_date, raw_record, error_codes)
SELECT source_file, source_row, feed_date,
       OBJECT_CONSTRUCT_KEEP_NULL('name',member_name,'id',member_id,'enroll',enrollment_date,'country',country),
       ARRAY_COMPACT(ARRAY_CONSTRUCT(
         IFF(name_c IS NULL,                         'B01_MISSING_MEMBER_NAME', NULL),
         IFF(id_c   IS NULL,                         'B02_MISSING_MEMBER_ID', NULL),
         IFF(country_c IS NULL,                      'B03_MISSING_COUNTRY', NULL),
         IFF(enroll_d IS NULL,                       'B04_MISSING_OR_UNPARSEABLE_ENROLLMENT_DATE', NULL),  -- e.g. "2021-13-13"
         IFF(enroll_d > feed_date,                   'B05_ENROLLMENT_IN_FUTURE', NULL),
         IFF(LENGTH(id_c) > 18,                      'B06_MEMBER_ID_TOO_LONG', NULL),
         IFF(LENGTH(name_c) > 255,                   'B07_NAME_TOO_LONG', NULL)))
FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
WHERE name_c IS NULL OR id_c IS NULL OR country_c IS NULL OR enroll_d IS NULL OR enroll_d > feed_date
   OR LENGTH(id_c) > 18 OR LENGTH(name_c) > 255;

-- ---- Warnings (row kept; optional column nulled) ----
INSERT INTO SKYPOINTS.STG.MEMBER_WARNING (source_file, source_row, member_id, warning_code, detail)
SELECT source_file, source_row, id_c, code, detail FROM (
  SELECT *, 'W01_UNPARSEABLE_FLIGHT_DATE' code, last_flight_date detail FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE NULLIF(TRIM(last_flight_date),'') IS NOT NULL AND flight_d IS NULL
  UNION ALL SELECT *, 'W02_UNPARSEABLE_DOB', dob FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE NULLIF(TRIM(dob),'') IS NOT NULL AND dob_d IS NULL                       -- 'NULL' strings, month 13 ...
  UNION ALL SELECT *, 'W03_DOB_IN_FUTURE_OR_AGE>120', dob FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE dob_d > feed_date OR age_calc > 120
  UNION ALL SELECT *, 'W04_FLIGHT_BEFORE_ENROLLMENT', last_flight_date FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE flight_d < enroll_d
  UNION ALL SELECT *, 'W05_UNKNOWN_TIER_CODE', tier_code FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE NULLIF(TRIM(tier_code),'') IS NOT NULL AND UPPER(TRIM(tier_code)) NOT IN ('SLV','GLD','PLT')
  UNION ALL SELECT *, 'W06_INVALID_IS_ACTIVE', is_active FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE NULLIF(TRIM(is_active),'') IS NOT NULL AND UPPER(TRIM(is_active)) NOT IN ('A','I')
  UNION ALL SELECT *, 'W07_POST_CODE_NOT_NUMERIC', post_code FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE NULLIF(TRIM(post_code),'') IS NOT NULL AND TRY_TO_NUMBER(post_code) IS NULL
  UNION ALL SELECT *, 'W08_MISSING_AGENT_NAME', NULL FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE NULLIF(TRIM(agent_name),'') IS NULL         -- visible in the staging sample: agent blank for 4 of 5 rows
  UNION ALL SELECT *, 'W09_UNMAPPED_COUNTRY_CODE', country FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE country_c IS NOT NULL AND UPPER(TRIM(country)) NOT IN (SELECT alias FROM SKYPOINTS.CORE.COUNTRY_REF)
  UNION ALL SELECT *, 'W10_DOB_LOST_LEADING_ZERO', dob FROM SKYPOINTS.STG.TMP_MEMBER_PARSED
    WHERE LENGTH(TRIM(dob)) = 7                       -- 3051985 -> padded to 03051985 before parsing
) ;

-- ---- Key uniqueness (batch + target) ----
-- V1: duplicate member_id inside one feed file (resolved by latest-wins, but reported)
SELECT source_file, member_id, COUNT(*) FROM SKYPOINTS.STG.MEMBER
WHERE feed_date = $feed_date GROUP BY 1,2 HAVING COUNT(*) > 1;
-- V2: a member_id present in MORE THAN ONE country table  => split step is broken
SELECT member_id, COUNT(DISTINCT country) FROM SKYPOINTS.CORE.V_MEMBER_CURRENT GROUP BY 1 HAVING COUNT(*) > 1;
-- V3: duplicate member_id inside the union of country tables
SELECT member_id, COUNT(*) FROM SKYPOINTS.CORE.V_MEMBER_CURRENT GROUP BY 1 HAVING COUNT(*) > 1;
-- NOTE ON THE SPEC: the design doc marks MEMBER NAME as "Key Column = Y" and Member ID as "N".
-- A name is not unique (two Sams exist), so we treat member_id as the business key and also report
-- duplicate (member_name, dob) pairs for review:
SELECT member_name, dob, COUNT(DISTINCT member_id) FROM SKYPOINTS.CORE.V_MEMBER_CURRENT
WHERE dob IS NOT NULL GROUP BY 1,2 HAVING COUNT(DISTINCT member_id) > 1;

-- ---- Reconciliation (nothing lost between layers) ----
-- raw detail rows = staged rows + rejected rows   (must be 0)
SELECT (SELECT COUNT(*) FROM SKYPOINTS.RAW.MEMBER_FEED WHERE record_type='D' AND feed_date=$feed_date)
     - (SELECT COUNT(*) FROM SKYPOINTS.STG.MEMBER WHERE feed_date=$feed_date)
     - (SELECT COUNT(*) FROM SKYPOINTS.STG.MEMBER_REJECT WHERE feed_date=$feed_date) AS unaccounted_rows;
-- Derived-column sanity: Age 0..120, Stale flag consistent with days_since_flight
SELECT * FROM SKYPOINTS.STG.MEMBER WHERE age NOT BETWEEN 0 AND 120
   OR stale_member <> COALESCE(days_since_flight > 90, FALSE);

-- ---- Redemption checks ----
-- R1 orphan redemptions (member unknown) -- warn, do not drop
SELECT r.* FROM SKYPOINTS.CORE.REDEMPTION r
LEFT JOIN SKYPOINTS.CORE.V_MEMBER_CURRENT m USING (member_id) WHERE m.member_id IS NULL;
-- R2 txn_id unique
SELECT txn_id, COUNT(*) FROM SKYPOINTS.CORE.REDEMPTION GROUP BY 1 HAVING COUNT(*) > 1;
-- R3 non-positive miles / unknown status / txn after feed date / missing fields
SELECT * FROM SKYPOINTS.STG.TMP_REDEMPTION_FLAT
WHERE txn_id IS NULL OR miles_redeemed IS NULL OR miles_redeemed <= 0
   OR status NOT IN ('COMPLETED','PENDING','CANCELLED','REVERSED') OR txn_date IS NULL OR txn_date > feed_date;

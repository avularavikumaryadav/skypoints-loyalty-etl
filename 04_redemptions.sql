-- =====================================================================
-- Deliverable 4: flatten the JSON redemption feed + join back to members
-- =====================================================================

-- 1) Land: one JSON document per member per day (VARIANT keeps schema drift safe).
COPY INTO SKYPOINTS.RAW.REDEMPTION_FEED (payload, source_file, source_row)
FROM (SELECT $1, METADATA$FILENAME, METADATA$FILE_ROW_NUMBER FROM @SKYPOINTS.RAW.STG_REDEMPTION_FILES)
PATTERN = '.*redemptions_[0-9]{8}\\.jsonl';

-- 2) Flatten: LATERAL FLATTEN explodes the redemptions array -> 1 row per transaction.
--    OUTER => TRUE keeps members with an empty/absent array (they produce a NULL txn row we then filter),
--    so they are visible for monitoring instead of silently disappearing.
CREATE OR REPLACE TEMPORARY TABLE SKYPOINTS.STG.TMP_REDEMPTION_FLAT AS
SELECT
  r.payload:member_id::STRING                                        AS member_id,
  TRY_TO_DATE(r.payload:feed_date::STRING, 'YYYYMMDD')               AS feed_date,
  f.value:txn_id::STRING                                             AS txn_id,
  TRY_TO_DATE(f.value:txn_date::STRING, 'YYYYMMDD')                  AS txn_date,
  f.value:partner::STRING                                            AS partner,
  TRY_TO_NUMBER(f.value:miles_redeemed::STRING)                      AS miles_redeemed,
  UPPER(f.value:status::STRING)                                      AS status,
  r.source_file, r.source_row
FROM SKYPOINTS.RAW.REDEMPTION_FEED r,
     LATERAL FLATTEN(input => r.payload:redemptions, OUTER => TRUE) f
WHERE r.source_file ILIKE '%' || TO_CHAR($feed_date, 'YYYYMMDD') || '%';

-- 3) Good transactions -> STG (validation predicates mirrored in 05_validations.sql).
--    Dedup on txn_id: the same txn can be re-sent in later feeds; the latest feed wins.
INSERT INTO SKYPOINTS.STG.REDEMPTION
SELECT txn_id, member_id, txn_date, partner, miles_redeemed, status, feed_date, source_file
FROM SKYPOINTS.STG.TMP_REDEMPTION_FLAT
WHERE txn_id IS NOT NULL AND member_id IS NOT NULL AND txn_date IS NOT NULL
  AND miles_redeemed > 0 AND status IN ('COMPLETED','PENDING','CANCELLED','REVERSED')
  AND txn_date <= feed_date;

MERGE INTO SKYPOINTS.CORE.REDEMPTION t
USING (SELECT * FROM SKYPOINTS.STG.REDEMPTION WHERE feed_date = $feed_date
       QUALIFY ROW_NUMBER() OVER (PARTITION BY txn_id ORDER BY feed_date DESC, source_file DESC) = 1) s
  ON t.txn_id = s.txn_id
WHEN MATCHED AND s.feed_date >= t.feed_date THEN UPDATE SET
  member_id=s.member_id, txn_date=s.txn_date, partner=s.partner, miles_redeemed=s.miles_redeemed,
  status=s.status, feed_date=s.feed_date, source_file=s.source_file
WHEN NOT MATCHED THEN INSERT VALUES
  (s.txn_id, s.member_id, s.txn_date, s.partner, s.miles_redeemed, s.status, s.feed_date, s.source_file);

-- =====================================================================
-- HOW TO JOIN BACK TO THE MEMBER PROFILE
-- Join key: REDEMPTION.member_id = MEMBER_<country>.member_id (member_id is globally unique
-- because "latest record wins" keeps each member in exactly one country table).
-- The redemption feed carries no country, so join through the union view, or -- at billions of
-- rows -- through a narrow MEMBER_LOCATION(member_id, country) lookup, then to the one country table.
-- =====================================================================
CREATE OR REPLACE VIEW SKYPOINTS.CORE.V_REDEMPTION_WITH_MEMBER AS
SELECT r.txn_id, r.txn_date, r.partner, r.miles_redeemed, r.status,
       m.member_id, m.member_name, m.country, m.tier_code, m.stale_member, m.age
FROM SKYPOINTS.CORE.REDEMPTION r
LEFT JOIN SKYPOINTS.CORE.V_MEMBER_CURRENT m ON m.member_id = r.member_id;   -- LEFT: keep orphans visible

-- Example: completed miles by tier and country
-- SELECT country, tier_code, SUM(miles_redeemed) FROM SKYPOINTS.CORE.V_REDEMPTION_WITH_MEMBER
-- WHERE status = 'COMPLETED' GROUP BY 1,2;

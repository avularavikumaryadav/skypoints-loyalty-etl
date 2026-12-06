-- =====================================================================
-- Deliverable 3: split members into per-country tables, "latest record wins"
--
-- Rule: for each member_id the winning row is the one with the greatest
--   (feed_date, last_flight_date, source_row).  The winner's country decides the table.
--   If a member moved countries, the row is DELETED from the old country table and
--   MERGED into the new one, so a member_id exists in exactly one country table.
--
-- Incremental: only member_ids present in today's batch are touched.
-- =====================================================================

CREATE OR REPLACE TEMPORARY TABLE SKYPOINTS.STG.TMP_WINNERS AS
WITH batch_ids AS (
  SELECT DISTINCT member_id FROM SKYPOINTS.STG.MEMBER WHERE feed_date = $feed_date
)
SELECT *
FROM SKYPOINTS.STG.MEMBER m
WHERE m.member_id IN (SELECT member_id FROM batch_ids)      -- history is compared, not just today's rows
QUALIFY ROW_NUMBER() OVER (
          PARTITION BY m.member_id
          ORDER BY m.feed_date DESC, m.last_flight_date DESC NULLS LAST, m.source_row DESC) = 1;

-- Stored procedure loops over the (small) list of countries, never over rows.
CREATE OR REPLACE PROCEDURE SKYPOINTS.CORE.SP_SPLIT_BY_COUNTRY()
RETURNS VARCHAR
LANGUAGE SQL
AS
$$
DECLARE
  c CURSOR FOR
    SELECT DISTINCT COALESCE(r.table_suffix, w.country) AS suffix, w.country AS code
    FROM SKYPOINTS.STG.TMP_WINNERS w
    LEFT JOIN SKYPOINTS.CORE.COUNTRY_REF r ON r.canonical_code = w.country;
  tbl VARCHAR;
  moved NUMBER DEFAULT 0;
BEGIN
  FOR rec IN c DO
    tbl := 'SKYPOINTS.CORE.MEMBER_' || rec.suffix;
    -- new country => create its table on the fly
    EXECUTE IMMEDIATE 'CREATE TABLE IF NOT EXISTS ' || tbl || ' LIKE SKYPOINTS.CORE.MEMBER_TEMPLATE';

    -- (a) upsert winners whose country = this table
    EXECUTE IMMEDIATE
      'MERGE INTO ' || tbl || ' t USING (SELECT * FROM SKYPOINTS.STG.TMP_WINNERS WHERE country = ''' || rec.code || ''') s
         ON t.member_id = s.member_id
       WHEN MATCHED AND s.feed_date >= t.feed_date THEN UPDATE SET   -- never let an older replay overwrite newer data
         member_name=s.member_name, enrollment_date=s.enrollment_date, last_flight_date=s.last_flight_date,
         tier_code=s.tier_code, agent_name=s.agent_name, state=s.state, country=s.country, post_code=s.post_code,
         dob=s.dob, is_active=s.is_active, age=s.age, stale_member=s.stale_member,
         feed_date=s.feed_date, source_file=s.source_file, updated_at=CURRENT_TIMESTAMP()
       WHEN NOT MATCHED THEN INSERT
         (member_id, member_name, enrollment_date, last_flight_date, tier_code, agent_name, state, country,
          post_code, dob, is_active, age, stale_member, feed_date, source_file)
         VALUES (s.member_id, s.member_name, s.enrollment_date, s.last_flight_date, s.tier_code, s.agent_name,
                 s.state, s.country, s.post_code, s.dob, s.is_active, s.age, s.stale_member, s.feed_date, s.source_file)';

    -- (b) member moved INTO this country => remove from every OTHER country table
    FOR other IN (SELECT DISTINCT COALESCE(r.table_suffix, x.country) AS suffix
                  FROM SKYPOINTS.CORE.COUNTRY_REF r
                  RIGHT JOIN (SELECT DISTINCT country FROM SKYPOINTS.STG.TMP_WINNERS) x ON r.canonical_code = x.country
                  WHERE COALESCE(r.table_suffix, x.country) <> rec.suffix) DO
      EXECUTE IMMEDIATE
        'DELETE FROM SKYPOINTS.CORE.MEMBER_' || other.suffix || ' t
          USING (SELECT member_id FROM SKYPOINTS.STG.TMP_WINNERS WHERE country = ''' || rec.code || ''') s
          WHERE t.member_id = s.member_id';
    END FOR;
  END FOR;
  RETURN 'ok';
END;
$$;

CALL SKYPOINTS.CORE.SP_SPLIT_BY_COUNTRY();
-- NOTE: when a brand-new country table is created, regenerate V_MEMBER_CURRENT
-- (SELECT LISTAGG over INFORMATION_SCHEMA.TABLES where name LIKE 'MEMBER\\_%' and <> TEMPLATE).
-- Production hardening: replace the DELETE-from-others loop with a MEMBER_LOCATION(member_id, country) lookup
-- table so a move touches exactly two tables instead of scanning all country tables.

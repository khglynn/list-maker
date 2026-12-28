-- 015: fold the second copy of one Anthropic post into the first. Data fix, not DDL.
--
-- "Redesigning source control at Anthropic" was saved on 2026-10-19 (episode 12155). Anthropic then
-- moved its posts to /research/<slug>, and the 2026-12-14 intake stored the same post again under the
-- new address (episode 15398), so the daily run has been red on duplicate_episodes_by_show_title_date
-- since 12-15 (issue #101). import_blog.find_moved_post stops the next one; this merges the pair already
-- there, as repair_duplicate_episodes.py would, plus the live address:
--   * mentions of an entity both copies mention are dropped from the second copy, the rest move over;
--   * the second copy's extraction runs have expected_mentions lowered to match (or go, when empty);
--   * the intake log's row points at the kept episode, which takes the live address.
-- The merge is one statement, so all of it happens or none. It stops before changing anything if the
-- rows aren't what this file expects (a re-run included) or if the two texts share under 80% of their
-- words, the importer's own measure of one post (SAME_TEXT_OVERLAP). The last line shows the result.
-- The second copy's page in the Notion Blog Posts list, Item ID 15398, stays behind for Notion's trash.
-- Undo: Neon's point-in-time restore. Kevin's paste: Gabby's Neon connector
-- only reads. His yes, tapped on his Gabby site by 2026-12-26: "Yes, remove the extra copy".
DO $$
DECLARE
  keep CONSTANT int := 12155;
  extra CONSTANT int := 15398;
  live_url text;
  overlap numeric;
  lost record;
BEGIN
  IF (SELECT COUNT(*) FROM episodes e JOIN shows s ON s.id = e.show_id
      WHERE e.id IN (keep, extra) AND s.slug = 'anthropic-blog' AND e.publish_date = '2026-10-13'
        AND LOWER(BTRIM(e.title)) = 'redesigning source control at anthropic') <> 2 THEN
    RAISE EXCEPTION 'episodes % and % are not the expected pair; already merged?', keep, extra;
  END IF;
  SELECT url INTO live_url FROM episodes WHERE id = extra;

  SELECT COUNT(*) FILTER (WHERE in_keep AND in_extra)::numeric / NULLIF(COUNT(*), 0) INTO overlap
    FROM (SELECT word, BOOL_OR(t.episode_id = keep) AS in_keep, BOOL_OR(t.episode_id = extra) AS in_extra
          FROM episode_transcripts t, REGEXP_SPLIT_TO_TABLE(LOWER(t.transcript_text), '\W+') AS word
          WHERE t.episode_id IN (keep, extra) AND word <> ''
          GROUP BY word) words;
  IF overlap IS NULL OR overlap < 0.8 THEN
    RAISE EXCEPTION 'the two texts share only % of their words, so nothing changed', ROUND(COALESCE(overlap, 0), 2);
  END IF;

  UPDATE ai_entities SET updated_at = NOW()
    WHERE id IN (SELECT entity_id FROM ai_mentions WHERE episode_id = extra);

  FOR lost IN
    WITH gone AS (
      DELETE FROM ai_mentions d
      WHERE d.episode_id = extra
        AND EXISTS (SELECT 1 FROM ai_mentions c WHERE c.episode_id = keep AND c.entity_id = d.entity_id)
      RETURNING d.run_id
    )
    SELECT run_id, COUNT(*)::int AS n FROM gone GROUP BY run_id
  LOOP
    UPDATE ai_runs
      SET parameters = jsonb_set(parameters, '{expected_mentions}',
                                 to_jsonb((parameters->>'expected_mentions')::int - lost.n))
      WHERE id = lost.run_id AND jsonb_typeof(parameters->'expected_mentions') = 'number';
    DELETE FROM ai_runs r
      WHERE r.id = lost.run_id AND NOT EXISTS (SELECT 1 FROM ai_mentions m WHERE m.run_id = r.id);
  END LOOP;

  UPDATE ai_mentions SET episode_id = keep,
      transcript_id = (SELECT id FROM episode_transcripts WHERE episode_id = keep)
    WHERE episode_id = extra;
  UPDATE intake_candidates SET episode_id = keep, updated_at = NOW() WHERE episode_id = extra;
  DELETE FROM episode_transcripts WHERE episode_id = extra;
  DELETE FROM episodes WHERE id = extra;
  UPDATE episodes SET url = live_url WHERE id = keep;

  RAISE NOTICE 'merged % into %', extra, keep;  -- what apply_sql.py prints; it doesn't show the SELECT
END $$;

SELECT CASE COUNT(*) WHEN 1 THEN 'Done: one copy left' ELSE COUNT(*) || ' copies' END AS result, MIN(e.url) AS address
  FROM episodes e JOIN shows s ON s.id = e.show_id
  WHERE s.slug = 'anthropic-blog' AND LOWER(BTRIM(e.title)) = 'redesigning source control at anthropic';

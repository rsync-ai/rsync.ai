-- 156_workspace_first_query_at.sql
-- workspaces.first_query_at: when the workspace first had a question of its data
-- answered — an Explorer SQL statement, a document find or aggregate, or a question
-- written for it (Explorer's NL box, Ask rsync.ai). Set once by the gateway
-- (handlers/onboarding_explored.go markWorkspaceExplored) and never cleared.
--
-- The Home checklist's last step ("Run it, then ask a question of your data") reads it
-- through /usage has_queried. It read the NL→SQL meter (monthly_query_count, 075),
-- which counts no direct SQL and resets each month: a workspace that only ran SQL
-- never saw the step done. This is not a meter and nothing bills on it.
--
-- Backfill: a workspace with an NL→SQL ledger row (075) has asked one, from its first
-- row. Direct SQL left no trace before this column, so such a workspace is marked by
-- its next query.
--
-- The migration runner wraps each file in a transaction — no BEGIN/COMMIT here.

ALTER TABLE workspaces
    ADD COLUMN IF NOT EXISTS first_query_at TIMESTAMPTZ;

UPDATE workspaces w
   SET first_query_at = e.first_at
  FROM (SELECT workspace_id, MIN(created_at) AS first_at
          FROM nl_query_usage_events
         GROUP BY workspace_id) e
 WHERE w.id = e.workspace_id
   AND w.first_query_at IS NULL;

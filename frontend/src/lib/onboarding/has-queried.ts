// Has the workspace ever had a question of its data answered? The first-run
// checklist's last step ("Run it, then ask a question of your data") and Home's
// server-side check both read it here, so they agree.
//
// has_queried (GET /api/v1/usage) is a one-time mark: SQL run in the Explorer, a
// document find, or a question written for the member (workspaces.first_query_at,
// api-gateway onboarding_explored.go). It never resets. queries_used is the NL→SQL
// billing meter: it counts no direct SQL and reads 0 each new month, so it cannot
// decide a milestone; it is read here only for a gateway older than has_queried.
//
// No imports: Home's server component and the client checklist both use it.

export interface QueriedUsage {
  has_queried?: boolean
  queries_used?: number
}

export function hasAskedAQuestion(usage: QueriedUsage | null | undefined): boolean {
  if (!usage) return false
  return usage.has_queried === true || Number(usage.queries_used ?? 0) > 0
}

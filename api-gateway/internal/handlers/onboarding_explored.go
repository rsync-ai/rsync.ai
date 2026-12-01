package handlers

import (
	"context"
	"time"

	"api-gateway/internal/db"

	"github.com/gin-gonic/gin"
	log "github.com/sirupsen/logrus"
)

// markWorkspaceExplored records that the active workspace has had a question of its
// data answered: workspaces.first_query_at, set once (migration 156). The Home
// checklist's "ask a question of your data" step reads it through /usage has_queried.
//
// Every path that answers one calls it after its answer is in hand: Explorer SQL
// (ExecuteExplorerQuery), a document find or aggregate, and a question written for
// the member (recordNLQueryUsage: Explorer's NL box and Ask rsync.ai). It is not the
// NL→SQL meter, which counts no direct query and resets each month (the step read
// that meter, so SQL never ticked it).
//
// Best-effort: no workspace, no database or a failed write marks nothing and never
// fails the answer. After the first mark the UPDATE matches no row and writes nothing.
// It runs on a context detached from the request, so a member who stops the request
// after the answer arrived still counts.
func markWorkspaceExplored(c *gin.Context) {
	wsID := activeWorkspaceID(c)
	if wsID == "" {
		return
	}
	database := db.GetDB()
	if database == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(c.Request.Context()), 2*time.Second)
	defer cancel()
	if _, err := database.ExecContext(ctx,
		`UPDATE workspaces SET first_query_at = now() WHERE id = $1 AND first_query_at IS NULL`,
		wsID,
	); err != nil {
		log.WithError(err).Warnf("onboarding: could not mark workspace %s explored; ignoring", wsID)
	}
}

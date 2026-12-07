package workflows

import (
	"context"
	"database/sql"
	"fmt"
	"strings"
	"time"

	log "github.com/sirupsen/logrus"
)

// postflightRewindTimeout bounds the rewind; it runs after the activity's own work,
// so a slow database must not hold the terminal write back for long.
const postflightRewindTimeout = 10 * time.Second

// The rewind's statements, verbatim from backend-orchestrator's
// cdc.RewindCheckpointsOfExecution (this module cannot import that package).
// TestPostflightRewindSQLMatchesTheOrchestrator fails if the two drift apart.
const (
	rewindRecordSavepoint = `SAVEPOINT record_rewound_tables`
	rewindRecordSQL       = `
		INSERT INTO pipeline_run_rewinds (pipeline_id, execution_id, source_table)
		SELECT pipeline_id, $2, source_table FROM pipeline_checkpoints
		WHERE pipeline_id = $1 AND position->>'execution_id' = $2 AND jsonb_typeof(position->'run_start') = 'object'
		ON CONFLICT (pipeline_id, execution_id, source_table) DO UPDATE SET rewound_at = NOW()`
	rewindRecordRollback = `ROLLBACK TO SAVEPOINT record_rewound_tables`
	rewindRecordRelease  = `RELEASE SAVEPOINT record_rewound_tables`
	rewindRestoreSQL     = `
		UPDATE pipeline_checkpoints SET position = position->'run_start', updated_at = NOW()
		WHERE pipeline_id = $1 AND position->>'execution_id' = $2
		  AND jsonb_typeof(position->'run_start') = 'object' AND position->'run_start' <> '{}'::jsonb`
	rewindDeleteSQL = `
		DELETE FROM pipeline_checkpoints
		WHERE pipeline_id = $1 AND position->>'execution_id' = $2 AND position->'run_start' = '{}'::jsonb`
)

// postflightRewind puts back the resume position of a run the postflight check has
// just failed for missing rows (KI-PARTIAL-LANDING-NOT-REWOUND), and returns the text
// to append to the run's error.
//
// The executor rewinds a run only when it knows batches were lost. A destination that
// lands fewer rows than it received without reporting an error looks benign to it, so
// its per-batch checkpoints had already moved the watermark past the missing rows: the
// next incremental run read only newer rows and reported completed. The postflight is
// where that run is judged failed, so the rewind happens here. A Resume then re-reads
// the run's rows; a keyed destination upserts them.
//
// A rewind that finds nothing (no checkpoints, or the executor already rewound them)
// adds no text. Rewinding twice is harmless: a restored position no longer carries
// this execution's id.
func postflightRewind(ctx context.Context, db *sql.DB, pipelineID, executionID string) string {
	if db == nil || strings.TrimSpace(pipelineID) == "" || strings.TrimSpace(executionID) == "" || pipelineID == executionID {
		return ""
	}
	// The run is over either way; a cancelled activity must still rewind.
	rctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), postflightRewindTimeout)
	defer cancel()
	n, err := rewindCheckpointsOfExecution(rctx, db, pipelineID, executionID)
	if err != nil {
		log.WithFields(log.Fields{"pipeline_id": pipelineID, "execution_id": executionID}).
			WithError(err).Error("Postflight: could not rewind the failed run's resume position")
		return "; the resume position could not be rewound, so run a Reload to re-read every row"
	}
	if n == 0 {
		return ""
	}
	return fmt.Sprintf("; %d table(s) were rewound to where this run started, so Resume re-reads the lost rows", n)
}

// rewindCheckpointsOfExecution is cdc.RewindCheckpointsOfExecution: every checkpoint
// executionID wrote goes back to the position its table had before the run, restored
// from run_start or deleted when the table had none. Returns the checkpoints rewound.
func rewindCheckpointsOfExecution(ctx context.Context, db *sql.DB, pipelineID, executionID string) (int64, error) {
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return 0, fmt.Errorf("begin checkpoint rewind: %w", err)
	}
	defer tx.Rollback() //nolint:errcheck // no-op after Commit
	recordRewoundTablesTx(ctx, tx, pipelineID, executionID)
	restored, err := tx.ExecContext(ctx, rewindRestoreSQL, pipelineID, executionID)
	if err != nil {
		return 0, fmt.Errorf("restore checkpoints: %w", err)
	}
	deleted, err := tx.ExecContext(ctx, rewindDeleteSQL, pipelineID, executionID)
	if err != nil {
		return 0, fmt.Errorf("delete checkpoints: %w", err)
	}
	if err := tx.Commit(); err != nil {
		return 0, fmt.Errorf("commit checkpoint rewind: %w", err)
	}
	r, _ := restored.RowsAffected()
	d, _ := deleted.RowsAffected()
	log.WithFields(log.Fields{
		"pipeline_id": pipelineID, "execution_id": executionID, "restored": r, "deleted": d,
	}).Info("Postflight: rewound the checkpoints of a run that landed fewer rows than it read")
	return r + d, nil
}

// recordRewoundTablesTx notes each table about to be rewound, so its table stats say
// "Rewound" (migration 141). Under a savepoint: a failed record costs the label, never
// the rewind.
func recordRewoundTablesTx(ctx context.Context, tx *sql.Tx, pipelineID, executionID string) {
	logger := log.WithFields(log.Fields{"pipeline_id": pipelineID, "execution_id": executionID})
	if _, err := tx.ExecContext(ctx, rewindRecordSavepoint); err != nil {
		logger.WithError(err).Warn("Postflight: could not record the rewound tables")
		return
	}
	if _, err := tx.ExecContext(ctx, rewindRecordSQL, pipelineID, executionID); err != nil {
		logger.WithError(err).Warn("Postflight: could not record the rewound tables")
		if _, err := tx.ExecContext(ctx, rewindRecordRollback); err != nil {
			logger.WithError(err).Warn("Postflight: could not roll back the rewind record")
		}
		return
	}
	if _, err := tx.ExecContext(ctx, rewindRecordRelease); err != nil {
		logger.WithError(err).Warn("Postflight: could not release the rewind record's savepoint")
	}
}

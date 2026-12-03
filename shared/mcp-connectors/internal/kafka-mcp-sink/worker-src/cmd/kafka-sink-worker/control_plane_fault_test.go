package main

// KI-CDC-CONTROL-PLANE-BLIP-DEAD-LETTERS. Every CDC row passes its pipeline's
// consumer transform chain, read from the platform's own database, before it is
// batched. When that read failed — the platform Postgres restarting, its DNS name
// briefly unresolvable — the lanes in front of the batchers took the error for a
// transform that rejected the row: dead-lettered it and committed the offset. A
// platform-DB restart lost a row on the VM (id 9102) and on GKE (row 203) while
// the destination was healthy. The class: a read of the control plane failing in
// front of a write is never the row's fault, so it must hold like an unreachable
// destination, never condemn.

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"
)

// The two wordings the platform-DB restart produced in the release test, plus
// shapes a restarting Postgres gives that carry no network marker at all.
var controlPlaneReadErrors = []string{
	"failed to connect to `user=rsync database=pipeline_db`: hostname resolving error: lookup postgres on 127.0.0.11:53: server misbehaving",
	"failed to connect to `user=rsync database=pipeline_db`: hostname resolving error: lookup rsync-ai-postgres on 10.96.0.10:53: no such host",
	"driver: bad connection",
	"pq: the database system is starting up",
	"pq: terminating connection due to administrator command",
	"sql: database is closed",
	// A refusal of the platform's own query is not the row's fault either.
	"pq: invalid input syntax for type uuid",
}

func TestClassifyDestFault_AControlPlaneReadIsAnOutageWhateverItsText(t *testing.T) {
	for _, e := range controlPlaneReadErrors {
		err := fmt.Errorf("cdc lane: %w", &controlPlaneFault{err: errors.New(e)})
		if !isControlPlaneFault(err) {
			t.Fatalf("isControlPlaneFault lost the type through a %%w wrap: %v", err)
		}
		if got := classifyDestFault(err); got != faultInfra {
			t.Errorf("classifyDestFault(control-plane read %q) = %s, want infra — the row never reached anything that could judge it", e, got)
		}
	}
}

// failingConnector is a control-plane database that cannot be reached.
type failingConnector struct{ err error }

func (c failingConnector) Connect(context.Context) (driver.Conn, error) { return nil, c.err }
func (c failingConnector) Driver() driver.Driver                        { return failingDriver{c.err} }

type failingDriver struct{ err error }

func (d failingDriver) Open(string) (driver.Conn, error) { return nil, d.err }

func unreachableControlPlane(t *testing.T) *sql.DB {
	t.Helper()
	db := sql.OpenDB(failingConnector{err: errors.New(controlPlaneReadErrors[0])})
	t.Cleanup(func() { _ = db.Close() })
	return db
}

func controlPlaneCDCRow(pipelineID string) *SinkMessage {
	row := map[string]interface{}{"id": 9102, "email": "u9102@example.com"}
	return &SinkMessage{
		IsCDC:       true,
		PipelineID:  pipelineID,
		ExecutionID: "6f1c2a9e-3b7d-4e21-9a55-0c8d7e6f5a41",
		Table:       "customers",
		CDCOp:       "c",
		Data:        []map[string]interface{}{row},
		After:       row,
		RowCount:    1,
	}
}

func TestApplyConsumerTransforms_AnUnreadableChainIsAControlPlaneFault(t *testing.T) {
	const pipelineID = "2d7e8f90-1a2b-4c3d-8e9f-0a1b2c3d4e5f"
	consumerTransformsCache.Delete(pipelineID)
	t.Cleanup(func() { consumerTransformsCache.Delete(pipelineID) })

	err := applyConsumerTransforms(context.Background(), unreachableControlPlane(t), &WorkerConfig{}, controlPlaneCDCRow(pipelineID))
	if err == nil {
		t.Fatal("an unreachable control plane applied no transforms and reported success — the row would ship untransformed")
	}
	if !isControlPlaneFault(err) {
		t.Errorf("unreadable transform chain returned %T %q, want a controlPlaneFault the lanes hold for", err, err)
	}
}

func TestApplyConsumerTransforms_AFailedReReadIsAControlPlaneFaultNotTheValidationError(t *testing.T) {
	// A cached chain that fails validation is dropped and re-read once. When the
	// re-read cannot reach the database, the row is no more at fault than above:
	// returning the validation error dead-lettered it.
	const pipelineID = "3e8f9a01-2b3c-4d4e-9f0a-1b2c3d4e5f60"
	consumerTransformsCache.Store(pipelineID, consumerTransformsCacheEntry{
		loadedAt: time.Now().UTC(),
		raw: []map[string]interface{}{{
			"id": "00000000-0000-0000-0000-000000000001", "transform_order": 1, "enabled": true,
			"transform_config": map[string]interface{}{"operation": "no_such_operation"},
		}},
	})
	t.Cleanup(func() { consumerTransformsCache.Delete(pipelineID) })

	err := applyConsumerTransforms(context.Background(), unreachableControlPlane(t), &WorkerConfig{}, controlPlaneCDCRow(pipelineID))
	if err == nil {
		t.Skip("the seeded chain validated; this case needs a chain the validator rejects")
	}
	if !isControlPlaneFault(err) {
		t.Errorf("re-read against an unreachable control plane returned %q, want a controlPlaneFault, not the stale validation error", err)
	}
}

func TestConsumerTransformsOrHold_HoldsThroughAControlPlaneBlip(t *testing.T) {
	t.Setenv("RSYNC_SINK_INFRA_RETRY_SECONDS", "30")
	captureFailClosed(t)
	calls := 0
	err := consumerTransformsOrHold(context.Background(), "test lane", "customers", func() error {
		calls++
		if calls < 2 {
			return &controlPlaneFault{err: errors.New(controlPlaneReadErrors[1])}
		}
		return nil
	})
	if err != nil {
		t.Fatalf("the control plane came back but the lane got %q — that row goes to the DLQ with its offset committed", err)
	}
	if calls != 2 {
		t.Errorf("apply ran %d times, want 2 (one failure, one retry that landed)", calls)
	}
}

func TestConsumerTransformsOrHold_AnOutageOutlastingTheBudgetFailsClosed(t *testing.T) {
	t.Setenv("RSYNC_SINK_INFRA_RETRY_SECONDS", "0")
	got := captureFailClosed(t)
	defer func() {
		if r := recover(); r == nil {
			t.Fatal("an outage outlasting the budget returned to the lane, whose next step is the DLQ and a commit")
		}
		for _, want := range []string{"NOT committed", "NOT dead-lettered", "customers"} {
			if !strings.Contains(*got, want) {
				t.Errorf("fail-closed message %q lacks %q", *got, want)
			}
		}
	}()
	_ = consumerTransformsOrHold(context.Background(), "test lane", "customers", func() error {
		return &controlPlaneFault{err: errors.New(controlPlaneReadErrors[0])}
	})
}

func TestConsumerTransformsOrHold_ARowFaultIsReturnedAtOnce(t *testing.T) {
	t.Setenv("RSYNC_SINK_INFRA_RETRY_SECONDS", "30")
	captureFailClosed(t)
	calls := 0
	rowFault := errors.New("type_convert: cannot convert \"abc\" to integer")
	start := time.Now()
	err := consumerTransformsOrHold(context.Background(), "test lane", "customers", func() error {
		calls++
		return rowFault
	})
	if !errors.Is(err, rowFault) {
		t.Fatalf("a transform rejecting the row returned %v, want the row fault for the DLQ path", err)
	}
	if calls != 1 || time.Since(start) > time.Second {
		t.Errorf("a row fault was retried (%d calls, %s) — only a control-plane read holds", calls, time.Since(start))
	}
}

func TestConsumerTransformsOrHold_ShutdownIsNotAnOutage(t *testing.T) {
	t.Setenv("RSYNC_SINK_INFRA_RETRY_SECONDS", "3600")
	captureFailClosed(t)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	err := consumerTransformsOrHold(ctx, "test lane", "customers", func() error {
		return &controlPlaneFault{err: errors.New(controlPlaneReadErrors[0])}
	})
	if err == nil || ctx.Err() == nil {
		t.Fatalf("a cancelled hold must return an error with ctx done, so the lane returns uncommitted; got %v", err)
	}
}

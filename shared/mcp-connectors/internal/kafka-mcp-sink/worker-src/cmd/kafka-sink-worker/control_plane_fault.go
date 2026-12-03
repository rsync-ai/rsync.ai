package main

// A CDC row is batched only after its pipeline's consumer transform chain has
// been read from the platform's own database (transform_definitions). When that
// read failed — the platform Postgres restarting, its DNS name briefly
// unresolvable — the lanes in front of the CDC batchers took the error for a
// transform that rejected the row: they dead-lettered it and committed the
// offset. A platform-DB restart lost a row on a VM and on GKE while the
// destination was healthy (KI-CDC-CONTROL-PLANE-BLIP-DEAD-LETTERS).
//
// The class: a read of the control plane failing in front of a write is never
// the row's fault. The read error is typed as controlPlaneFault, which
// classifyDestFault always reads as an outage whatever its text, and the lanes
// hold for it through holdForInfraFault exactly as the write paths hold for an
// unreachable destination: no dead-letter, no commit, fail closed when the
// budget runs out so Kafka redelivers.

import (
	"context"
	"errors"
)

// controlPlaneFault is a read of the platform's own database failing in front of
// a CDC write.
type controlPlaneFault struct{ err error }

func (e *controlPlaneFault) Error() string {
	return "control-plane database unreachable (consumer transform rules not read): " + e.err.Error()
}

func (e *controlPlaneFault) Unwrap() error { return e.err }

// isControlPlaneFault reports whether err, at any depth, is a controlPlaneFault.
func isControlPlaneFault(err error) bool {
	var cp *controlPlaneFault
	return errors.As(err, &cp)
}

// consumerTransformsOrHold runs apply (the consumer transform chain for one CDC
// message) for the lanes in front of the CDC batchers. A control-plane read
// failure holds the offsets and retries for the infrastructure-fault budget;
// when the budget runs out the worker fails closed (sinkFailClosed: no commit,
// no dead-letter). Any other error — a transform that rejects the row — is
// returned at once for the lane's DLQ path.
//
// On a non-nil return the caller checks ctx.Err() and isControlPlaneFault before
// its DLQ path: either means return with the offset uncommitted.
func consumerTransformsOrHold(ctx context.Context, where, table string, apply func() error) error {
	err := apply()
	if err == nil || !isControlPlaneFault(err) {
		return err
	}
	err, landed := holdForInfraFault(ctx, where, table, err, apply)
	if landed {
		return nil
	}
	if ctx.Err() != nil {
		return err // graceful shutdown, not an outage
	}
	if isControlPlaneFault(err) {
		sinkFailClosed("fatal: %s: the control-plane database stayed unreachable for the whole %s infrastructure-fault budget, so the consumer transform rules could not be read — failing closed: offset NOT committed and the event NOT dead-lettered, so Kafka redelivers it (table=%s): %v",
			where, infraRetryBudget(), table, err)
	}
	return err
}

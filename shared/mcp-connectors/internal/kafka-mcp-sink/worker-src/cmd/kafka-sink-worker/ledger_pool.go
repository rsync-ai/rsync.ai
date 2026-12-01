package main

import (
	"os"
	"strconv"
	"strings"
)

// The ledger pool is per WORKER, and the connector runs one worker per sink pipeline,
// so the connections this process may hold on pipeline_db multiply by the number of
// running sinks. On a 2 vCPU / 8 GB install that shares one Postgres (max_connections
// 100) with Temporal, the gateway and the orchestrator, the hardcoded 10 open / 5 idle
// was the largest unbounded term. These read the same variable names the gateway and
// the orchestrator read, so one budget table in the chart and compose covers all three.
const (
	EnvLedgerMaxOpenConns = "DB_MAX_OPEN_CONNS"
	EnvLedgerMaxIdleConns = "DB_MAX_IDLE_CONNS"

	defaultLedgerMaxOpenConns = 10
	defaultLedgerMaxIdleConns = 5
)

// resolveLedgerPool reads the ledger pool size. A malformed or out-of-range value warns
// and uses the default rather than failing the worker, like resolveBufferBudgetBytes: an
// operator typo must not stop the stream. Idle is clamped to open, because database/sql
// silently lowers it anyway and the log should say what is actually in effect.
func resolveLedgerPool() (maxOpen, maxIdle int) {
	maxOpen = envPoolSize(EnvLedgerMaxOpenConns, defaultLedgerMaxOpenConns, 1)
	maxIdle = envPoolSize(EnvLedgerMaxIdleConns, defaultLedgerMaxIdleConns, 0)
	if maxIdle > maxOpen {
		maxIdle = maxOpen
	}
	return maxOpen, maxIdle
}

func envPoolSize(name string, def, min int) int {
	raw := strings.TrimSpace(os.Getenv(name))
	if raw == "" {
		return def
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n < min || n > 1000 {
		logf("warning", "ignoring invalid %s=%q, using %d", name, raw, def)
		return def
	}
	return n
}

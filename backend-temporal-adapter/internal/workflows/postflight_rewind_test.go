package workflows

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"os"
	"strings"
	"sync"
	"testing"
)

// KI-PARTIAL-LANDING-NOT-REWOUND (v0.3.1 VM, 2026-12-03): exec 4bc29328 read 26 rows,
// landed 2, and was failed silent_drop_detected, but its per-batch checkpoints had
// moved the watermark past all 26. The next runs read 0 rows and completed, so 24 rows
// were never copied. The class: any run the postflight fails for missing rows keeps a
// resume position past those rows. These tests pin that the postflight rewinds it.

type rewindRecorder struct {
	mu         sync.Mutex
	statements []string
	args       [][]driver.Value
	affected   map[string]int64 // statement prefix -> rows affected
	failOn     string           // statement prefix that errors
}

func (r *rewindRecorder) record(q string, a []driver.Value) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.statements = append(r.statements, strings.Join(strings.Fields(q), " "))
	r.args = append(r.args, a)
}

func (r *rewindRecorder) prefixes() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make([]string, len(r.statements))
	for i, s := range r.statements {
		f := strings.Fields(s)
		if len(f) > 2 {
			f = f[:2]
		}
		out[i] = strings.Join(f, " ")
	}
	return out
}

var (
	rewindRegistry     sync.Map
	registerRewindOnce sync.Once
)

const rewindDriverName = "workflows-postflight-rewind-recorder"

func openRewindDB(t *testing.T, state *rewindRecorder) *sql.DB {
	t.Helper()
	registerRewindOnce.Do(func() { sql.Register(rewindDriverName, rewindDriver{}) })
	rewindRegistry.Store(t.Name(), state)
	t.Cleanup(func() { rewindRegistry.Delete(t.Name()) })
	db, err := sql.Open(rewindDriverName, t.Name())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	return db
}

type rewindDriver struct{}

func (rewindDriver) Open(dsn string) (driver.Conn, error) {
	v, ok := rewindRegistry.Load(dsn)
	if !ok {
		return nil, errors.New("rewind db not registered: " + dsn)
	}
	return &rewindConn{state: v.(*rewindRecorder)}, nil
}

type rewindConn struct{ state *rewindRecorder }

func (c *rewindConn) Prepare(q string) (driver.Stmt, error) {
	return &rewindStmt{state: c.state, query: q}, nil
}
func (c *rewindConn) Close() error { return nil }
func (c *rewindConn) Begin() (driver.Tx, error) {
	c.state.record("BEGIN", nil)
	return rewindTx{state: c.state}, nil
}

type rewindTx struct{ state *rewindRecorder }

func (t rewindTx) Commit() error   { t.state.record("COMMIT", nil); return nil }
func (t rewindTx) Rollback() error { t.state.record("ROLLBACK", nil); return nil }

type rewindStmt struct {
	state *rewindRecorder
	query string
}

func (s *rewindStmt) Close() error  { return nil }
func (s *rewindStmt) NumInput() int { return -1 }
func (s *rewindStmt) Exec(args []driver.Value) (driver.Result, error) {
	s.state.record(s.query, args)
	q := strings.Join(strings.Fields(s.query), " ")
	if s.state.failOn != "" && strings.HasPrefix(q, s.state.failOn) {
		return nil, errors.New("connection reset")
	}
	for p, n := range s.state.affected {
		if strings.HasPrefix(q, p) {
			return driver.RowsAffected(n), nil
		}
	}
	return driver.RowsAffected(0), nil
}
func (s *rewindStmt) Query([]driver.Value) (driver.Rows, error) {
	return nil, errors.New("no query in the rewind fake")
}

const (
	rewindPipeline = "4bc29328-0000-4000-8000-0000000000p1"
	rewindExec     = "4bc29328-0000-4000-8000-0000000000e1"
)

func TestPostflightRewindPutsTheResumePositionBack(t *testing.T) {
	state := &rewindRecorder{affected: map[string]int64{"UPDATE pipeline_checkpoints": 1, "DELETE FROM": 1}}
	got := postflightRewind(context.Background(), openRewindDB(t, state), rewindPipeline, rewindExec)

	want := []string{"BEGIN", "SAVEPOINT record_rewound_tables", "INSERT INTO", "RELEASE SAVEPOINT",
		"UPDATE pipeline_checkpoints", "DELETE FROM", "COMMIT"}
	if p := state.prefixes(); strings.Join(p, "|") != strings.Join(want, "|") {
		t.Fatalf("statements:\n got %q\nwant %q", p, want)
	}
	for i, s := range state.statements {
		if strings.Contains(s, "$2") && (len(state.args[i]) != 2 || state.args[i][0] != rewindPipeline || state.args[i][1] != rewindExec) {
			t.Errorf("%q ran with %v, want [pipeline execution]", s, state.args[i])
		}
	}
	if !strings.Contains(got, "2 table(s) were rewound") {
		t.Fatalf("reason suffix %q does not say the rewind happened", got)
	}
}

// Control: with nothing to rewind (no checkpoints, or the executor already rewound
// them) the error gains no text that claims a rewind.
func TestPostflightRewindWithNothingToRewindAddsNoText(t *testing.T) {
	state := &rewindRecorder{}
	if got := postflightRewind(context.Background(), openRewindDB(t, state), rewindPipeline, rewindExec); got != "" {
		t.Fatalf("want no text, got %q", got)
	}
	if p := state.prefixes(); p[len(p)-1] != "COMMIT" {
		t.Fatalf("the empty rewind still commits: %q", p)
	}
}

func TestPostflightRewindFailureTellsTheUserToReload(t *testing.T) {
	state := &rewindRecorder{failOn: "UPDATE pipeline_checkpoints"}
	got := postflightRewind(context.Background(), openRewindDB(t, state), rewindPipeline, rewindExec)
	if !strings.Contains(got, "run a Reload") {
		t.Fatalf("a failed rewind must say so, got %q", got)
	}
	p := state.prefixes()
	if p[len(p)-1] != "ROLLBACK" {
		t.Fatalf("a failed rewind must roll back, got %q", p)
	}
}

// A record that fails (a gateway without migration 141) costs the label, not the rewind.
func TestPostflightRewindSurvivesAFailedRecord(t *testing.T) {
	state := &rewindRecorder{failOn: "INSERT INTO", affected: map[string]int64{"UPDATE pipeline_checkpoints": 3}}
	got := postflightRewind(context.Background(), openRewindDB(t, state), rewindPipeline, rewindExec)
	if !strings.Contains(got, "3 table(s) were rewound") {
		t.Fatalf("got %q", got)
	}
	want := []string{"BEGIN", "SAVEPOINT record_rewound_tables", "INSERT INTO", "ROLLBACK TO",
		"UPDATE pipeline_checkpoints", "DELETE FROM", "COMMIT"}
	if p := state.prefixes(); strings.Join(p, "|") != strings.Join(want, "|") {
		t.Fatalf("statements:\n got %q\nwant %q", p, want)
	}
}

func TestPostflightRewindSkipsWithoutIDs(t *testing.T) {
	state := &rewindRecorder{}
	db := openRewindDB(t, state)
	for _, ids := range [][2]string{{"", rewindExec}, {rewindPipeline, ""}, {rewindExec, rewindExec}} {
		if got := postflightRewind(context.Background(), db, ids[0], ids[1]); got != "" {
			t.Errorf("%v: want no rewind, got %q", ids, got)
		}
	}
	if len(state.statements) != 0 {
		t.Fatalf("ran %q without both ids", state.statements)
	}
}

// The site: the postflight that fails a run for missing rows must rewind it, and the
// rewind's text must reach the error the user sees.
func TestThePostflightFailureRewindsTheRun(t *testing.T) {
	raw, err := os.ReadFile("pipeline_status_activity.go")
	if err != nil {
		t.Fatalf("cannot read the site under test: %v", err)
	}
	src := string(raw)
	fn := strings.Index(src, "func writePipelineStatus(")
	if fn < 0 {
		t.Fatal("cannot find writePipelineStatus; this guard is now inert")
	}
	body := src[fn:]
	if end := strings.Index(body[1:], "\nfunc "); end >= 0 {
		body = body[:end+1]
	}
	check := strings.Index(body, "if dropReason, ok := postflightSilentDropCheck(ctx, db, executionID); ok {")
	if check < 0 {
		t.Fatal("the postflight drop branch moved; this guard is anchored to it and is now inert")
	}
	branch := body[check:]
	if end := strings.Index(branch, "\n\t\t}\n"); end >= 0 {
		branch = branch[:end]
	}
	if !strings.Contains(branch, "postflightRewind(ctx, db, pipelineID, executionID)") {
		t.Fatal("a run the postflight fails for missing rows keeps its resume position, " +
			"so the next incremental run skips those rows (KI-PARTIAL-LANDING-NOT-REWOUND)")
	}
}

// This module cannot import backend-orchestrator's cdc package, so the rewind's SQL is
// a copy. Each statement must still appear, whitespace aside, in the original.
func TestPostflightRewindSQLMatchesTheOrchestrator(t *testing.T) {
	const orig = "../../../backend-orchestrator/internal/cdc/checkpoints.go"
	raw, err := os.ReadFile(orig)
	if err != nil {
		t.Fatalf("cannot read %s, the rewind this copies: %v", orig, err)
	}
	norm := func(s string) string { return strings.Join(strings.Fields(s), " ") }
	src := norm(string(raw))
	if !strings.Contains(src, "func RewindCheckpointsOfExecution(") {
		t.Fatalf("%s no longer defines RewindCheckpointsOfExecution; re-point this guard", orig)
	}
	for name, q := range map[string]string{
		"savepoint": rewindRecordSavepoint, "record": rewindRecordSQL, "rollback": rewindRecordRollback,
		"release": rewindRecordRelease, "restore": rewindRestoreSQL, "delete": rewindDeleteSQL,
	} {
		if !strings.Contains(src, norm(q)) {
			t.Errorf("the %s statement drifted from the orchestrator's rewind:\n%s", name, norm(q))
		}
	}
}

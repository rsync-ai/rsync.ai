package handlers

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/gin-gonic/gin"
	"github.com/rsync-ai/shared/crypto"
)

// The Home checklist's last step, "Run it, then ask a question of your data", read
// /usage queries_used: the NL→SQL billing meter. That meter counts no Explorer SQL and
// no document find (direct queries are unlimited and unmetered) and reads 0 again each
// new month, so a workspace that ran SQL in the Explorer never saw the step done, and
// one that had asked in an earlier month saw the checklist come back. The class: a
// one-time activation milestone read from a partial, monthly billing meter.
//
// The fix stamps workspaces.first_query_at (migration 156) on every path that answers
// a question of the workspace's data, and /usage reports it as has_queried. These pin
// the stamp on each path, its absence when no answer came back, that a failed stamp
// never fails the answer, and the /usage field.

const exploredStampSQL = `UPDATE workspaces SET first_query_at = now\(\) WHERE id = \$1 AND first_query_at IS NULL`

func expectExploredStamp(mock sqlmock.Sqlmock) *sqlmock.ExpectedExec {
	return mock.ExpectExec(exploredStampSQL).WithArgs(wsScopeWS).WillReturnResult(sqlmock.NewResult(0, 1))
}

// exploredSQLConnection expects the Explorer's load of a BigQuery connection, which
// runs its statements through the orchestrator (a delegated engine), so a test server
// can answer them.
func exploredSQLConnection(t *testing.T, mock sqlmock.Sqlmock) {
	t.Helper()
	t.Setenv("ENCRYPTION_KEY", "unit-test-encryption-key-0123456789ab")
	enc, err := crypto.EncryptString(`{"project_id":"p","dataset":"d"}`)
	if err != nil {
		t.Fatalf("encrypt: %v", err)
	}
	mock.ExpectQuery(`SELECT connector_type, config\s+FROM connections\s+WHERE id = \$1 AND workspace_id = \$2`).
		WithArgs(docFindConnID, wsScopeWS).
		WillReturnRows(sqlmock.NewRows([]string{"connector_type", "config"}).AddRow("bigquery", enc))
}

// exploredPath is one way a member asks a question of the workspace's data.
type exploredPath struct {
	name  string
	route string // the orchestrator route that answers it
	ok    string // the orchestrator's answer
	setup func(*testing.T, sqlmock.Sqlmock)
	serve func(*testing.T) *httptest.ResponseRecorder
}

func exploredPaths() []exploredPath {
	conn := `"connection_id":"` + docFindConnID + `"`
	return []exploredPath{
		{
			name:  "explorer SQL",
			route: "/api/v1/agent/explorer-query",
			ok:    `{"columns":["n"],"rows":[{"n":1}],"row_count":1}`,
			setup: exploredSQLConnection,
			serve: func(t *testing.T) *httptest.ResponseRecorder {
				r := wsScopeRouter(http.MethodPost, "/api/v1/explorer/query", ExecuteExplorerQuery)
				rr := httptest.NewRecorder()
				r.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, "/api/v1/explorer/query",
					strings.NewReader(`{`+conn+`,"sql":"SELECT 1 AS n"}`)))
				return rr
			},
		},
		{
			name:  "document find",
			route: "/api/v1/agent/explorer-find",
			ok:    `{"success":true,"collection":"c","returned":1,"has_more":false,"columns":["_id"],"documents":[{"_id":1}]}`,
			setup: func(t *testing.T, mock sqlmock.Sqlmock) { docFindConnection(t, mock, "mongodb") },
			serve: func(t *testing.T) *httptest.ResponseRecorder {
				return serveDocFind(t, `{`+conn+`,"collection":"c"}`)
			},
		},
		{
			name:  "document aggregate",
			route: "/api/v1/agent/explorer-aggregate",
			ok:    `{"success":true,"collection":"c","returned":1,"has_more":false,"columns":["_id"],"documents":[{"_id":"paid"}]}`,
			setup: func(t *testing.T, mock sqlmock.Sqlmock) { docFindConnection(t, mock, "mongodb") },
			serve: func(t *testing.T) *httptest.ResponseRecorder {
				return serveDocAggregate(t, `{`+conn+`,"collection":"c","pipeline":[]}`)
			},
		},
	}
}

// A question answered marks the workspace explored, on every path.
func TestAnsweredQuestionMarksWorkspaceExplored(t *testing.T) {
	for _, p := range exploredPaths() {
		t.Run(p.name, func(t *testing.T) {
			mock, cleanup := wsScopeMockDB(t)
			defer cleanup()
			p.setup(t, mock)
			docFindOrchestrator(t, p.route, http.StatusOK, p.ok)
			expectExploredStamp(mock)

			rr := p.serve(t)
			if rr.Code != http.StatusOK {
				t.Fatalf("want 200, got %d: %s", rr.Code, rr.Body.String())
			}
			if err := mock.ExpectationsWereMet(); err != nil {
				t.Fatalf("the workspace was not marked explored: %v", err)
			}
		})
	}
}

// No answer, no mark: a statement the warehouse refused is not a question answered.
func TestFailedQuestionDoesNotMarkWorkspaceExplored(t *testing.T) {
	for _, p := range exploredPaths() {
		t.Run(p.name, func(t *testing.T) {
			mock, cleanup := wsScopeMockDB(t)
			defer cleanup()
			p.setup(t, mock)
			docFindOrchestrator(t, p.route, http.StatusBadRequest,
				`{"error":"query failed","error_code":"invalid_query","details":"no such table: nope"}`)
			stamp := expectExploredStamp(mock)

			rr := p.serve(t)
			if rr.Code == http.StatusOK {
				t.Fatalf("control: a refused statement answered 200: %s", rr.Body.String())
			}
			if err := mock.ExpectationsWereMet(); err == nil || !strings.Contains(err.Error(), "first_query_at") {
				t.Fatalf("a failed question marked the workspace explored (stamp %v, err %v)", stamp, err)
			}
		})
	}
}

// The mark is best-effort: a failed stamp never fails the answer the member got.
func TestExploredStampFailureNeverFailsTheAnswer(t *testing.T) {
	for _, p := range exploredPaths() {
		t.Run(p.name, func(t *testing.T) {
			mock, cleanup := wsScopeMockDB(t)
			defer cleanup()
			p.setup(t, mock)
			docFindOrchestrator(t, p.route, http.StatusOK, p.ok)
			mock.ExpectExec(exploredStampSQL).WithArgs(wsScopeWS).WillReturnError(errors.New("connection reset"))

			rr := p.serve(t)
			if rr.Code != http.StatusOK {
				t.Fatalf("a failed stamp failed the answer: %d %s", rr.Code, rr.Body.String())
			}
			if err := mock.ExpectationsWereMet(); err != nil {
				t.Fatalf("control: the stamp was never tried: %v", err)
			}
		})
	}
}

// A question written for the member (Explorer's NL box, Ask rsync.ai) meters the
// NL→SQL allowance and marks the workspace explored.
func TestNLQueryMarksWorkspaceExplored(t *testing.T) {
	mock, cleanup := wsScopeMockDB(t)
	defer cleanup()
	mock.ExpectExec(`INSERT INTO nl_query_usage_events`).
		WithArgs(wsScopeWS, wsScopeUser, docFindConnID).
		WillReturnResult(sqlmock.NewResult(0, 1))
	expectExploredStamp(mock)

	gin.SetMode(gin.TestMode)
	c, _ := gin.CreateTestContext(httptest.NewRecorder())
	c.Request = httptest.NewRequest(http.MethodPost, "/api/v1/sql/generate", nil)
	c.Set("user_id", wsScopeUser)
	c.Set(ctxWorkspaceID, wsScopeWS)
	recordNLQueryUsage(c, docFindConnID)

	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatalf("an NL question did not mark the workspace explored: %v", err)
	}
}

// /usage reports has_queried from the stamp, not from the monthly meter: a workspace
// that only ran SQL (queries_used 0) has queried.
func TestWorkspaceUsageReportsHasQueried(t *testing.T) {
	for _, tc := range []struct {
		name        string
		stamped     bool
		metered     int64
		wantQueried bool
		wantNLUsed  int64
	}{
		{"SQL only: stamped, meter 0", true, 0, true, 0},
		{"never asked", false, 0, false, 0},
		{"NL this month, stamp missed", false, 3, true, 3},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mock, cleanup := wsScopeMockDB(t)
			defer cleanup()
			// The plan, expiry and transfer reads fail open; leave them unanswered.
			mock.MatchExpectationsInOrder(false)
			mock.ExpectQuery(`SELECT first_query_at IS NOT NULL FROM workspaces WHERE id = \$1`).
				WithArgs(wsScopeWS).
				WillReturnRows(sqlmock.NewRows([]string{"queried"}).AddRow(tc.stamped))
			mock.ExpectQuery(`THEN monthly_query_count ELSE 0 END`).
				WithArgs(wsScopeWS).
				WillReturnRows(sqlmock.NewRows([]string{"used"}).AddRow(tc.metered))
			mock.ExpectQuery(`FROM pipelines p\s+LEFT JOIN pipeline_run_table_stats`).
				WithArgs(wsScopeWS).
				WillReturnRows(sqlmock.NewRows([]string{"id", "name", "status", "rows_read", "rows_written",
					"records_processed", "cdc_inserts", "cdc_updates", "cdc_deletes", "cdc_applied", "last_activity"}))

			r := wsScopeRouter(http.MethodGet, "/api/v1/usage", GetWorkspaceUsage)
			rr := httptest.NewRecorder()
			r.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/api/v1/usage", nil))
			if rr.Code != http.StatusOK {
				t.Fatalf("want 200, got %d: %s", rr.Code, rr.Body.String())
			}
			var body struct {
				HasQueried  *bool `json:"has_queried"`
				QueriesUsed int64 `json:"queries_used"`
			}
			if err := json.Unmarshal(rr.Body.Bytes(), &body); err != nil {
				t.Fatalf("decode: %v", err)
			}
			if body.HasQueried == nil || *body.HasQueried != tc.wantQueried {
				t.Fatalf("has_queried = %v, want %v: %s", body.HasQueried, tc.wantQueried, rr.Body.String())
			}
			if body.QueriesUsed != tc.wantNLUsed {
				t.Fatalf("queries_used = %d, want %d: the meter must stay the NL meter", body.QueriesUsed, tc.wantNLUsed)
			}
		})
	}
}

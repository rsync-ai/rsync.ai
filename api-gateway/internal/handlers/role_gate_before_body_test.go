package handlers

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
)

// v0.3.0 release test: a workspace viewer's POST /connections with an incomplete
// body got 400 "Type is required" with the field list, not 403. The handler
// bound and validated the body before its role check, so a caller with no right
// to the endpoint learned its schema, and whether it was refused depended on how
// well it filled the form.
//
// The class: a mutation whose workspace-role gate needs nothing from the body,
// run after the body is bound. Every such handler in this package (found by a
// sweep for a bind that precedes requireWorkspaceRole / requireResourceRole in
// the same function) is listed below. A handler whose resource id is in the body
// (TriggerScan, CreateApproval) keeps its resource gate after the bind, and now
// also checks the workspace role first; the role in the active workspace is the
// role requireResourceRole checks, so a viewer is refused the same way.
//
// A malformed body cannot pass any bind, so before the fix every case answered
// 400. The member control proves each body is still validated after the gate.
func TestARoleGateRunsBeforeTheBodyIsRead(t *testing.T) {
	t.Setenv("ENVIRONMENT", "development")
	t.Setenv("ENCRYPTION_KEY", "unit-test-encryption-key-0123456789ab")

	pii := &PIIHandler{}
	cases := []struct {
		name, method, route, path string
		h                         gin.HandlerFunc
	}{
		{"CreateConnection", http.MethodPost, "/api/v1/connections", "/api/v1/connections", CreateConnection},
		{"UpdateConnection", http.MethodPut, "/api/v1/connections/:id", "/api/v1/connections/" + wsScopePipeline, UpdateConnection},
		{"TriggerScan", http.MethodPost, "/api/v1/pii/scan", "/api/v1/pii/scan", pii.TriggerScan},
		{"CreateApproval", http.MethodPost, "/api/v1/pii/approvals", "/api/v1/pii/approvals", pii.CreateApproval},
		{"CreatePolicy", http.MethodPost, "/api/v1/pii/policies", "/api/v1/pii/policies", pii.CreatePolicy},
		{"CreateHashFunction", http.MethodPost, "/api/v1/pii/hash-functions", "/api/v1/pii/hash-functions", pii.CreateHashFunction},
	}
	const malformed = `{"name":`

	for _, tc := range cases {
		t.Run(tc.name+"/viewer is refused before the body is read", func(t *testing.T) {
			_, cleanup := wsScopeMockDB(t) // no expectations: the gate must answer before any query
			defer cleanup()
			r := wsScopeRouterAsRole(tc.method, tc.route, tc.h, "viewer")
			w := httptest.NewRecorder()
			req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(malformed))
			req.Header.Set("Content-Type", "application/json")
			r.ServeHTTP(w, req)
			if w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), "insufficient workspace role") {
				t.Fatalf("a viewer must get the role refusal whatever the body; got %d: %s", w.Code, w.Body.String())
			}
		})
		t.Run(tc.name+"/member still gets the body error", func(t *testing.T) {
			_, cleanup := wsScopeMockDB(t)
			defer cleanup()
			r := wsScopeRouterAsRole(tc.method, tc.route, tc.h, "member")
			w := httptest.NewRecorder()
			req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(malformed))
			req.Header.Set("Content-Type", "application/json")
			r.ServeHTTP(w, req)
			if w.Code != http.StatusBadRequest {
				t.Fatalf("a member's malformed body must still be refused as one; got %d: %s", w.Code, w.Body.String())
			}
		})
	}
}

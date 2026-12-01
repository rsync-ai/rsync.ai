package handlers

import (
	"context"
	"net/http"
	"testing"
)

// GeneratorTakesURLs decides whether the agent gateway lists generate_connector.
// The self-host build's generator answers /health with generate_from_url false
// (llm-service/src/lifecycle/main.py): every generate_connector call there is
// refused with upload_spec_required, so the tool is not listed.
func TestGeneratorTakesURLs(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		health string
		want   bool
	}{
		{"the spec-only lifecycle generator takes an uploaded spec only", http.StatusOK, `{"generate_from_url": false, "catalog_shared": true}`, false},
		{"a generator whose catalog is not shared cannot keep one", http.StatusOK, `{"generate_from_url": true, "catalog_shared": false}`, false},
		// Control: without it, a function that always said false would pass the two above.
		{"the full generator takes a URL", http.StatusOK, `{"generate_from_url": true, "catalog_shared": true}`, true},
		{"an older generator that reports neither keeps the full flow", http.StatusOK, `{}`, true},
		// Unreachable or failing: the call refuses with generator_unavailable,
		// which says to retry; hiding the tool would say it does not exist.
		{"a generator that fails its health check counts as able", http.StatusServiceUnavailable, `{}`, true},
		{"a generator that answers junk counts as able", http.StatusOK, `not json`, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newFakeGenerator(t, tc.status, tc.health, http.StatusOK, genOK)
			if got := GeneratorTakesURLs(context.Background()); got != tc.want {
				t.Fatalf("GeneratorTakesURLs = %v, want %v", got, tc.want)
			}
			if g.health.Load() != 1 {
				t.Fatalf("health probed %d times, want 1", g.health.Load())
			}
		})
	}
}

// The lists are read on every tools/list and every Ask question, so one answer
// is reused instead of a probe per read; a different generator URL is probed
// afresh.
func TestGeneratorTakesURLs_ReusesOneAnswerPerGenerator(t *testing.T) {
	first := newFakeGenerator(t, http.StatusOK, `{"generate_from_url": false}`, http.StatusOK, genOK)
	for i := 0; i < 5; i++ {
		if GeneratorTakesURLs(context.Background()) {
			t.Fatalf("read %d: want false", i)
		}
	}
	if n := first.health.Load(); n != 1 {
		t.Fatalf("five reads probed /health %d times, want 1", n)
	}

	second := newFakeGenerator(t, http.StatusOK, `{"generate_from_url": true}`, http.StatusOK, genOK)
	if !GeneratorTakesURLs(context.Background()) {
		t.Fatal("a new generator URL reused the old answer")
	}
	if second.health.Load() != 1 {
		t.Fatalf("the new generator was probed %d times, want 1", second.health.Load())
	}
}

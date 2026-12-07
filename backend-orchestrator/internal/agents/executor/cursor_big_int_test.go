package executor

import (
	"encoding/json"
	"testing"
)

// KI-ORCH-JSON-ROUNDS-INTS-ABOVE-2-53, the cursor sibling: replies now carry ids
// above 2^53 as json.Number, and the high-water must order them exactly. Through
// float64 both ids below are 18446744073709552000, compare equal, and the
// high-water keeps whichever came first — so the next page re-reads, or (with the
// older id kept) a resume starts below rows it already has.
func TestMaxCursorValueOrdersIdsAbove2To53Exactly(t *testing.T) {
	lo, hi := json.Number("18446744073709551001"), json.Number("18446744073709551025")
	for _, tc := range []struct{ a, b interface{} }{{lo, hi}, {hi, lo}} {
		if got := maxCursorValue(tc.a, tc.b); got != hi {
			t.Errorf("maxCursorValue(%v, %v) = %v, want %v", tc.a, tc.b, got, hi)
		}
	}
	if got := maxCursorValue([]interface{}{"x", hi}, []interface{}{"x", lo}); got.([]interface{})[1] != hi {
		t.Errorf("composite key: got %v, want the %v row", got, hi)
	}
	// Controls: a small id compares with a float64 as before, and equal values tie.
	if c := compareCursorScalars(json.Number("42"), float64(42)); c != 0 {
		t.Errorf("42 vs 42.0: got %d, want 0", c)
	}
	if c := compareCursorScalars(float64(41), json.Number("42")); c != -1 {
		t.Errorf("41 vs 42: got %d, want -1", c)
	}
	if c := compareCursorScalars("b", "a"); c != 1 {
		t.Errorf("strings: got %d, want 1", c)
	}
}

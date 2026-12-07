package mcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// KI-ORCH-JSON-ROUNDS-INTS-ABOVE-2-53: a connector reply's whole numbers above 2^53
// must reach the caller with every digit. Before the fix the reply was decoded into
// float64, so 18446744073709551001 and …025 both became 18446744073709552000 and
// merged into one destination row. The small id and the price are the controls: they
// must stay float64, which every existing `.(float64)` caller relies on.
func TestHTTPReplyKeepsWholeNumbersAbove2To53(t *testing.T) {
	const id = "zzfakebigint"
	tools := writeFakeConnector(t, id, "Fake DB")
	tg, _ := countingToolGenerator(t)
	t.Setenv("TOOL_GENERATOR_URL", tg.URL)

	reply := `{"jsonrpc":"2.0","id":1,"result":{"success":true,"rows_affected":4,"rows":[` +
		`{"id":42,"price":19.99},{"id":18446744073709551001},{"id":18446744073709551025},{"id":-9007199254740993}]}}`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/mcp" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(reply))
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	sm := NewServerManager(tools)
	host, port := hostPort(t, srv.URL)
	cacheHTTPServer(sm, id, host, port)
	client := NewClient(sm)

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	resp, err := client.ExecuteWithContext(ctx, ExecuteRequest{
		Connector: id, Version: "latest", Operation: "execute",
		Config: map[string]string{}, Params: map[string]interface{}{"query": "select 1"},
	})
	if err != nil {
		t.Fatalf("execute: %v", err)
	}
	if _, ok := resp.Result["rows_affected"].(float64); !ok {
		t.Fatalf("rows_affected must stay float64, got %T", resp.Result["rows_affected"])
	}
	rows, _ := resp.Result["rows"].([]interface{})
	if len(rows) != 4 {
		t.Fatalf("want 4 rows, got %v", resp.Result["rows"])
	}
	first := rows[0].(map[string]interface{})
	if _, ok := first["id"].(float64); !ok {
		t.Errorf("id 42 must stay float64, got %T", first["id"])
	}
	if _, ok := first["price"].(float64); !ok {
		t.Errorf("price must stay float64, got %T", first["price"])
	}
	out, _ := json.Marshal(rows)
	for _, want := range []string{"18446744073709551001", "18446744073709551025", "-9007199254740993"} {
		if !strings.Contains(string(out), want) {
			t.Errorf("rows %s lost %s", out, want)
		}
	}
}

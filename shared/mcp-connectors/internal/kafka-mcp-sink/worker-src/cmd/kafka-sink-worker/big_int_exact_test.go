package main

// Whole numbers above 2^53 must reach the destination digit for digit
// (KI-ORCH-JSON-ROUNDS-INTS-ABOVE-2-53). The class: any place the worker decodes a
// row value or a key out of JSON. One case per decode site: an inline message, a
// staged (claim-check) batch, a CDC row, and a CDC message key.

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/segmentio/kafka-go"
)

// The two pairs each round to one float64, so a lossy decode merges their rows.
var bigIntLiterals = []string{
	"9007199254740992", "9007199254740993", // around 2^53
	"18446744073709551024", "18446744073709551025", // above 2^63-1, MySQL BIGINT UNSIGNED
	"-9007199254740993",
	"123456789012345678901234567890", // NUMERIC(30,0)
}

func literalOf(t *testing.T, v interface{}) string {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal %T: %v", v, err)
	}
	return string(b)
}

func bigIntRows() string {
	rows := make([]string, 0, len(bigIntLiterals))
	for _, lit := range bigIntLiterals {
		rows = append(rows, `{"id":`+lit+`,"doc":{"ref":[`+lit+`]},"amount":12.5}`)
	}
	return "[" + strings.Join(rows, ",") + "]"
}

func assertBigIntRows(t *testing.T, rows []map[string]interface{}) {
	t.Helper()
	if len(rows) != len(bigIntLiterals) {
		t.Fatalf("got %d rows, want %d", len(rows), len(bigIntLiterals))
	}
	for i, lit := range bigIntLiterals {
		if got := literalOf(t, rows[i]["id"]); got != lit {
			t.Errorf("id %s landed as %s (%T)", lit, got, rows[i]["id"])
		}
		if got, want := literalOf(t, rows[i]["doc"]), `{"ref":[`+lit+`]}`; got != want {
			t.Errorf("nested %s landed as %s", want, got)
		}
		if f, ok := rows[i]["amount"].(float64); !ok || f != 12.5 {
			t.Errorf("a fraction must stay float64: got %T %v", rows[i]["amount"], rows[i]["amount"])
		}
	}
}

func TestInlineBatchKeepsBigIntegersExact(t *testing.T) {
	cfg := &WorkerConfig{PipelineID: "p", ExecutionID: "e", Topic: "t", SinkMode: "batch"}
	sm, err := parseSinkMessage(cfg, kafka.Message{Value: []byte(
		`{"table":"t","storage_type":"inline","row_count":6,"data":` + bigIntRows() + `}`)})
	if err != nil {
		t.Fatalf("parseSinkMessage: %v", err)
	}
	assertBigIntRows(t, sm.Data)
}

type fixedBodyRT string

func (b fixedBodyRT) RoundTrip(*http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(string(b))), Header: make(http.Header)}, nil
}

func TestStagedBatchKeepsBigIntegersExact(t *testing.T) {
	for name, body := range map[string]string{
		"staging object": `{"result":{"success":true,"data":{"data":{"data":` + bigIntRows() + `}}}}`,
		"bare list":      `{"result":{"success":true,"data":{"data":` + bigIntRows() + `}}}`,
	} {
		t.Run(name, func(t *testing.T) {
			rows, err := fetchFromMinIOOnce(context.Background(), &http.Client{Transport: fixedBodyRT(body)}, "s3://b/k.json")
			if err != nil {
				t.Fatalf("fetchFromMinIOOnce: %v", err)
			}
			assertBigIntRows(t, rows)
		})
	}
}

// A delete carries no row, only the key, so a rounded key deletes the wrong row or none.
func TestCDCKeepsBigIntegersExact(t *testing.T) {
	cfg := &WorkerConfig{PipelineID: "p", ExecutionID: "e", Topic: "t", SinkMode: "cdc"}
	fields := []interface{}{map[string]interface{}{"field": "id", "type": "int64", "optional": false}}
	for _, lit := range bigIntLiterals {
		for _, key := range []string{`{"id":` + lit + `}`, `{"schema":{"type":"struct"},"payload":{"id":` + lit + `}}`} {
			value := cdcEnvelopeWithFields("c", map[string]interface{}{"id": json.Number(lit)}, fields)
			sm, err := parseSinkMessage(cfg, kafka.Message{Key: []byte(key), Value: value})
			if err != nil {
				t.Fatalf("%s: parseSinkMessage: %v", lit, err)
			}
			if got := literalOf(t, sm.PK["id"]); got != lit {
				t.Errorf("key %s decoded as %s", key, got)
			}
			if got := literalOf(t, sm.After["id"]); got != lit {
				t.Errorf("row id %s decoded as %s", lit, got)
			}
		}
	}
}

// A compound MongoDB _id arrives as JSON text and is stored as the row's key.
func TestCompoundMongoIDKeepsBigIntegersExact(t *testing.T) {
	for _, lit := range bigIntLiterals {
		want := `{"acct":` + lit + `}`
		if got := normalizeMongoID(want); got != want {
			t.Errorf("normalizeMongoID(%s) = %s", want, got)
		}
	}
}

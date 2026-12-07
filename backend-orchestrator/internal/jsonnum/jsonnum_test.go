package jsonnum

import (
	"encoding/json"
	"strings"
	"testing"
)

// The class: any whole number in a decoded interface{} beyond ±2^53. Each case is
// one that float64 rounds, next to the control a float64 holds exactly.
func TestUnmarshalKeepsWholeNumbersBeyond2To53(t *testing.T) {
	type reply struct {
		ID     int                    `json:"id"`
		Result map[string]interface{} `json:"result"`
	}
	in := `{"id":7,"result":{"rows":[{"id":18446744073709551001,"neg":-9007199254740993,"small":42,"price":19.99,"edge":9007199254740992,"huge":1e400}],"rows_affected":26}}`
	var r reply
	if err := Unmarshal([]byte(in), &r); err != nil {
		t.Fatal(err)
	}
	if r.ID != 7 {
		t.Fatalf("typed field changed: %d", r.ID)
	}
	if _, ok := r.Result["rows_affected"].(float64); !ok {
		t.Fatalf("a count must stay float64 for existing callers, got %T", r.Result["rows_affected"])
	}
	row := r.Result["rows"].([]interface{})[0].(map[string]interface{})
	for _, k := range []string{"small", "price", "edge"} {
		if _, ok := row[k].(float64); !ok {
			t.Errorf("%s: want float64, got %T", k, row[k])
		}
	}
	out, err := json.Marshal(row)
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{`"id":18446744073709551001`, `"neg":-9007199254740993`, `"huge":1e400`, `"price":19.99`} {
		if !strings.Contains(string(out), want) {
			t.Errorf("re-encoded row %s lost %s", out, want)
		}
	}
}

func TestUnmarshalRejectsTrailingData(t *testing.T) {
	var v map[string]interface{}
	if err := Unmarshal([]byte(`{"a":1} {"b":2}`), &v); err == nil {
		t.Fatal("trailing data must be an error, as with json.Unmarshal")
	}
	if err := Unmarshal([]byte(`{"a":1}`+"\n"), &v); err != nil {
		t.Fatalf("trailing whitespace is fine: %v", err)
	}
}

func TestNormalizeAfterOwnDecoder(t *testing.T) {
	dec := json.NewDecoder(strings.NewReader(`{"result":{"v":3,"big":18446744073709551025}}`))
	dec.UseNumber()
	var m map[string]interface{}
	if err := dec.Decode(&m); err != nil {
		t.Fatal(err)
	}
	Normalize(&m)
	res := m["result"].(map[string]interface{})
	if _, ok := res["v"].(float64); !ok {
		t.Fatalf("v: want float64, got %T", res["v"])
	}
	if n, ok := res["big"].(json.Number); !ok || n.String() != "18446744073709551025" {
		t.Fatalf("big: want json.Number 18446744073709551025, got %T %v", res["big"], res["big"])
	}
}

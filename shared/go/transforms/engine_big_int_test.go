package transforms

import (
	"context"
	"encoding/json"
	"testing"
)

// A whole number above 2^53 reaches the engine as json.Number, because float64 cannot
// hold it (KI-ORCH-JSON-ROUNDS-INTS-ABOVE-2-53). Every rule must accept one, and no
// rule may round it.

const bigUnsigned = "18446744073709551025"

func jsonOf(t *testing.T, v interface{}) string {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal %T: %v", v, err)
	}
	return string(b)
}

func TestConvertValue_BigIntegers(t *testing.T) {
	cases := []struct {
		name string
		in   interface{}
		to   string
		want string
	}{
		{"number within int64", json.Number("9007199254740993"), "int", "9007199254740993"},
		{"number above int64", json.Number(bigUnsigned), "int", bigUnsigned},
		{"negative below int64", json.Number("-" + bigUnsigned), "int", "-" + bigUnsigned},
		{"string above int64", bigUnsigned, "int", bigUnsigned},
		{"signed string above int64", "+0" + bigUnsigned, "int", bigUnsigned},
		{"fraction truncates", json.Number("12.9"), "int", "12"},
		{"to string", json.Number(bigUnsigned), "string", `"` + bigUnsigned + `"`},
		{"to float", json.Number("9007199254740994"), "float", "9007199254740994"},
		{"to bool", json.Number(bigUnsigned), "bool", "true"},
		{"zero to bool", json.Number("0"), "bool", "false"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got, err := convertValue(c.in, c.to)
			if err != nil {
				t.Fatalf("convertValue(%v, %s): %v", c.in, c.to, err)
			}
			if j := jsonOf(t, got); j != c.want {
				t.Fatalf("convertValue(%v, %s) = %s (%T), want %s", c.in, c.to, j, got, c.want)
			}
		})
	}
}

// Small values keep the Go types callers already switch on.
func TestConvertValue_SmallIntegersKeepTheirType(t *testing.T) {
	for _, in := range []interface{}{json.Number("42"), "42", 42.0, int64(42)} {
		got, err := convertValue(in, "int")
		if err != nil || got != 42 {
			t.Errorf("convertValue(%T 42, int) = %#v, %v; want int 42", in, got, err)
		}
	}
}

func TestNestedJSONTextKeepsBigIntegersExact(t *testing.T) {
	obj := `{"ref":` + bigUnsigned + `,"near":9007199254740993,"small":7,"deep":{"ids":[` + bigUnsigned + `]}}`
	arr := `[` + obj + `]`
	for _, in := range []interface{}{obj, []byte(obj)} {
		m, ok := toStringMap(in)
		if !ok {
			t.Fatalf("toStringMap(%T) refused the object", in)
		}
		assertNested(t, m)
	}
	for _, in := range []interface{}{arr, []byte(arr)} {
		s, ok := toSlice(in)
		if !ok || len(s) != 1 {
			t.Fatalf("toSlice(%T) = %v, %v", in, s, ok)
		}
		assertNested(t, s[0].(map[string]interface{}))
	}
	for _, bad := range []string{`{"a":1} x`, `{"a":1}{"b":2}`, `{"a":`} {
		if _, ok := toStringMap(bad); ok {
			t.Errorf("toStringMap accepted %q, which is not one JSON object", bad)
		}
	}
}

func assertNested(t *testing.T, m map[string]interface{}) {
	t.Helper()
	if got := jsonOf(t, m["ref"]); got != bigUnsigned {
		t.Errorf("ref = %s, want %s", got, bigUnsigned)
	}
	if got := jsonOf(t, m["near"]); got != "9007199254740993" {
		t.Errorf("near = %s", got)
	}
	if got := jsonOf(t, m["deep"]); got != `{"ids":[`+bigUnsigned+`]}` {
		t.Errorf("deep = %s", got)
	}
	if f, ok := m["small"].(float64); !ok || f != 7 {
		t.Errorf("a small number must stay float64: got %T", m["small"])
	}
}

func TestTypeConvertRule_BigInteger(t *testing.T) {
	out, err := NewSimpleTransformEngine().Apply(context.Background(),
		[]Row{{"id": json.Number(bigUnsigned)}},
		Transform{Type: "type_convert", Config: map[string]interface{}{"column": "id", "to": "int", "on_error": "error"}})
	if err != nil {
		t.Fatalf("type_convert: %v", err)
	}
	if got := jsonOf(t, out[0]["id"]); got != bigUnsigned {
		t.Fatalf("id = %s, want %s", got, bigUnsigned)
	}
}

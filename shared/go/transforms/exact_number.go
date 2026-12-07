package transforms

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"strconv"
	"strings"
)

// A float64 holds whole numbers exactly only up to 2^53, and encoding/json decodes
// every number into one. These helpers keep a larger whole number as json.Number, whose
// JSON form is the original digits (KI-ORCH-JSON-ROUNDS-INTS-ABOVE-2-53). The rule is
// the orchestrator's internal/jsonnum, which this module cannot import.

const maxExactFloatInt = 1 << 53

// unmarshalExact is json.Unmarshal into a map or slice, without rounding: a whole number
// beyond ±2^53 stays json.Number and every other number is a float64, as before.
func unmarshalExact(data []byte, v interface{}) error {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	if err := dec.Decode(v); err != nil {
		return err
	}
	// json.Unmarshal rejects anything after the value; keep that contract.
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errors.New("invalid character after top-level value")
	}
	switch t := v.(type) {
	case *map[string]interface{}:
		exactNumbers(*t)
	case *[]interface{}:
		exactNumbers(*t)
	}
	return nil
}

func exactNumbers(v interface{}) interface{} {
	switch t := v.(type) {
	case map[string]interface{}:
		for k, e := range t {
			t[k] = exactNumbers(e)
		}
	case []interface{}:
		for i, e := range t {
			t[i] = exactNumbers(e)
		}
	case json.Number:
		if i, err := t.Int64(); err == nil {
			if i >= -maxExactFloatInt && i <= maxExactFloatInt {
				return float64(i)
			}
			return t
		}
		if strings.ContainsAny(t.String(), ".eE") {
			if f, err := t.Float64(); err == nil {
				return f
			}
		}
	}
	return v
}

// intFromText converts a number's text to a whole number: an int when it fits int64,
// the exact digits as json.Number when it is a larger whole number, and the truncated
// value when it has a fraction or an exponent.
func intFromText(s string) (interface{}, error) {
	if i, err := strconv.ParseInt(s, 10, 64); err == nil {
		return int(i), nil
	}
	if b, ok := new(big.Int).SetString(s, 10); ok {
		return json.Number(b.String()), nil
	}
	if f, err := strconv.ParseFloat(s, 64); err == nil {
		return int(f), nil
	}
	return nil, fmt.Errorf("invalid int: %q", s)
}

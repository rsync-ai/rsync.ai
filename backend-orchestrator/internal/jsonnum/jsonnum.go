// Package jsonnum decodes JSON so that a whole number above 2^53 keeps every digit
// (KI-ORCH-JSON-ROUNDS-INTS-ABOVE-2-53).
//
// encoding/json turns every number it decodes into an interface{} into a float64,
// which holds integers exactly only up to 2^53. A connector reply carrying the id
// 18446744073709551025 therefore reached the destination as 18446744073709552000,
// and ids that round alike merged into one row, with no error anywhere.
//
// Decoding with UseNumber alone would fix the digits but break every caller that
// type-asserts a reply number as float64 (counts, flags, sizes). So the numbers are
// normalised after decoding:
//
//   - an integer literal within ±2^53, or any non-integer that fits a float64,
//     becomes float64 exactly as before — float64 holds it without loss;
//   - an integer literal beyond ±2^53, or a number too large for a float64, stays
//     json.Number, whose json.Marshal output is the original literal.
//
// Only numbers held in an interface{} are touched; typed fields (int, float64,
// string) decode as encoding/json always decoded them.
package jsonnum

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"reflect"
	"strconv"
	"strings"
)

// maxExact is 2^53: every integer of magnitude up to it is a float64 exactly.
const maxExact = 1 << 53

// Unmarshal is json.Unmarshal that keeps whole numbers above 2^53 exact.
func Unmarshal(data []byte, v interface{}) error {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	if err := dec.Decode(v); err != nil {
		return err
	}
	// json.Unmarshal rejects anything after the value; keep that contract.
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errors.New("invalid character after top-level value")
	}
	Normalize(v)
	return nil
}

// Normalize rewrites, in place, every json.Number held in an interface{} under v
// (v is a pointer, as passed to Decode) by the rule in the package comment. Use it
// after decoding with a json.Decoder that has UseNumber set.
func Normalize(v interface{}) {
	if v == nil {
		return
	}
	walk(reflect.ValueOf(v))
}

// Value applies the number rule to one decoded value and returns the result.
func Value(v interface{}) interface{} {
	switch t := v.(type) {
	case json.Number:
		return number(t)
	case map[string]interface{}:
		for k, e := range t {
			t[k] = Value(e)
		}
		return t
	case []interface{}:
		for i, e := range t {
			t[i] = Value(e)
		}
		return t
	default:
		return v
	}
}

func number(n json.Number) interface{} {
	s := n.String()
	if !strings.ContainsAny(s, ".eE") {
		if i, err := strconv.ParseInt(s, 10, 64); err == nil && i >= -maxExact && i <= maxExact {
			return float64(i)
		}
		return n // a whole number float64 would round
	}
	if f, err := n.Float64(); err == nil {
		return f
	}
	return n // out of float64 range: keep the literal
}

func walk(rv reflect.Value) {
	switch rv.Kind() {
	case reflect.Ptr:
		if !rv.IsNil() {
			walk(rv.Elem())
		}
	case reflect.Interface:
		if rv.IsNil() {
			return
		}
		inner := rv.Elem()
		if inner.Kind() == reflect.Ptr {
			walk(inner)
			return
		}
		if !rv.CanSet() {
			// A map or slice in a non-settable interface is still shared, so its
			// elements can be rewritten through Value.
			Value(inner.Interface())
			return
		}
		rv.Set(reflect.ValueOf(Value(inner.Interface())))
	case reflect.Struct:
		for i := 0; i < rv.NumField(); i++ {
			if rv.Type().Field(i).IsExported() {
				walk(rv.Field(i))
			}
		}
	case reflect.Map:
		if rv.IsNil() {
			return
		}
		et := rv.Type().Elem()
		if et.Kind() != reflect.Interface && !containsInterface(et) {
			return
		}
		iter := rv.MapRange()
		for iter.Next() {
			k, e := iter.Key(), iter.Value()
			if et.Kind() == reflect.Interface {
				if e.IsNil() {
					continue
				}
				rv.SetMapIndex(k, reflect.ValueOf(Value(e.Interface())))
				continue
			}
			// Map elements are not addressable: copy, normalise, store back.
			cp := reflect.New(et).Elem()
			cp.Set(e)
			walk(cp)
			rv.SetMapIndex(k, cp)
		}
	case reflect.Slice, reflect.Array:
		for i := 0; i < rv.Len(); i++ {
			walk(rv.Index(i))
		}
	}
}

// containsInterface reports whether values of t can hold an interface{} anywhere.
func containsInterface(t reflect.Type) bool {
	switch t.Kind() {
	case reflect.Interface:
		return true
	case reflect.Ptr, reflect.Slice, reflect.Array, reflect.Map:
		return containsInterface(t.Elem())
	case reflect.Struct:
		for i := 0; i < t.NumField(); i++ {
			if containsInterface(t.Field(i).Type) {
				return true
			}
		}
	}
	return false
}

package handlers

// The pre-run assessment narrows the discovered catalog to the pipeline's
// selected_tables before judging it; an empty result is EMPTY_CATALOG, which
// blocks a manual run. A selection persisted schema-qualified
// (`public.customers`) against a source whose discovery has no schema
// (sample-data: `{"schema": null, "name": "customers"}`) matched nothing, so
// every manual run of that pipeline was refused with "Source returned no
// tables" while discovery returned all three and the scheduled ticks, which
// skip the gate, ran fine (v0.3.0 release test, pipeline rel030-batch).
//
// The class: the assessment and the run must agree on what a selection names.
// The run (executor missingSelectedTables) accepts a qualified selection whose
// last dotted segment is a discovered bare name; the gate must too.

import (
	"sort"
	"testing"
)

func selectedNames(ts []TableMetadata) []string {
	out := make([]string, 0, len(ts))
	for _, t := range ts {
		out = append(out, t.Schema+"|"+t.Name)
	}
	sort.Strings(out)
	return out
}

func TestFilterSelectedTables_AQualifiedSelectionFindsASchemaLessTable(t *testing.T) {
	catalog := []TableMetadata{{Name: "customers"}, {Name: "orders"}, {Name: "products"}}
	for _, sel := range [][]string{
		{"public.customers", "public.orders"},
		{"sample.customers", "sample.orders"},
		{" PUBLIC.Customers ", "orders"},
	} {
		got := selectedNames(filterSelectedTables(catalog, sel))
		if len(got) != 2 || got[0] != "|customers" || got[1] != "|orders" {
			t.Errorf("selection %q against a schema-less catalog kept %q, want customers and orders — an empty result is a false EMPTY_CATALOG that blocks every manual run", sel, got)
		}
	}
}

func TestFilterSelectedTables_ASchemaQualifiedTableStillNeedsItsOwnSchema(t *testing.T) {
	// The last-segment match is only for a table discovery gave no schema: a
	// selection of shop_a.orders must not pull in shop_b.orders.
	catalog := []TableMetadata{{Schema: "shop_a", Name: "orders"}, {Schema: "shop_b", Name: "orders"}}
	got := selectedNames(filterSelectedTables(catalog, []string{"shop_a.orders"}))
	if len(got) != 1 || got[0] != "shop_a|orders" {
		t.Errorf("selection shop_a.orders kept %q, want only shop_a|orders", got)
	}
}

func TestFilterSelectedTables_ExistingShapesStillMatch(t *testing.T) {
	catalog := []TableMetadata{{Schema: "shopify", Name: "products"}, {Schema: "shopify", Name: "orders"}, {Name: "db.coll"}}
	cases := []struct {
		sel  []string
		want []string
	}{
		{[]string{"shopify.products"}, []string{"shopify|products"}}, // qualified (KI-1)
		{[]string{"orders"}, []string{"shopify|orders"}},             // bare
		{[]string{"db.coll"}, []string{"|db.coll"}},                  // a dotted name kept whole
		{nil, []string{"shopify|orders", "shopify|products", "|db.coll"}},
		{[]string{"nope.missing"}, []string{}},
	}
	for _, c := range cases {
		got := selectedNames(filterSelectedTables(catalog, c.sel))
		sort.Strings(c.want)
		if len(got) != len(c.want) {
			t.Errorf("selection %q kept %q, want %q", c.sel, got, c.want)
			continue
		}
		for i := range got {
			if got[i] != c.want[i] {
				t.Errorf("selection %q kept %q, want %q", c.sel, got, c.want)
				break
			}
		}
	}
}

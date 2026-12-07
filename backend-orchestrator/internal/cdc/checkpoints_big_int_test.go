package cdc

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
)

// KI-ORCH-JSON-ROUNDS-INTS-ABOVE-2-53, the checkpoint sibling: a resume point whose
// key is an id above 2^53 must read back with every digit. Through float64 the
// saved 18446744073709551025 read back as 18446744073709552000, so a resume asked
// for id > 18446744073709552000 and skipped the rows in between. pk_rows is a
// small number and must stay float64 for the callers that assert it.
func TestGetCheckpointForTableKeepsIdsAbove2To53(t *testing.T) {
	db, mock, err := sqlmock.New()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	now := time.Now()
	mock.ExpectQuery(`FROM pipeline_checkpoints`).WithArgs("p1", "shop.products").
		WillReturnRows(sqlmock.NewRows([]string{"id", "pipeline_id", "connection_id", "source_table", "cdc_resource_id", "position", "created_at", "updated_at"}).
			AddRow("c1", "p1", "conn1", "shop.products", nil, []byte(`{"pk_high_water":18446744073709551025,"pk_rows":26,"cursor":[7,18446744073709551001]}`), now, now))

	cp, err := GetCheckpointForTable(context.Background(), db, "p1", "shop.products")
	if err != nil || cp == nil {
		t.Fatalf("GetCheckpointForTable: %v %v", cp, err)
	}
	out, _ := json.Marshal(cp.Position)
	for _, want := range []string{`"pk_high_water":18446744073709551025`, `18446744073709551001]`} {
		if !strings.Contains(string(out), want) {
			t.Errorf("position %s lost %s", out, want)
		}
	}
	if _, ok := cp.Position["pk_rows"].(float64); !ok {
		t.Errorf("pk_rows must stay float64, got %T", cp.Position["pk_rows"])
	}
}

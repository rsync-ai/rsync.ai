package executor

import "testing"

// v0.3.1 (rel030 VM): a chat-created CDC pipeline asked to "Stream changes from
// the accounts table in Shop CDC source to Demo warehouse" wrote every row to a
// destination table named "in". English puts a table's name BEFORE the noun ("the
// accounts table"), the NL patterns read the word AFTER it, and the gateway's
// "Stream CDC from <src> to <dst>. " prefix let the `to … table <word>` pattern
// reach into the user's own sentence. A CDC restart then rebuilt the sink without
// that override, so later changes landed in "accounts" and the data split.
//
// Bug class: an NL-captured word that is not a table name decides the table the
// sink writes, and the restart path decides it differently from the run.

const cdcPrefix = "Stream CDC from postgresql to postgresql. "

func TestInferredTableIsNeverAFunctionWord(t *testing.T) {
	for _, w := range []string{"in", "on", "of", "at", "for", "with", "via", "using", "and", "or", "by"} {
		req := cdcPrefix + "Stream changes from the accounts table " + w + " Shop CDC source to Demo warehouse using CDC"
		src, dst := inferTablesFromUserRequest(req, "postgresql", "postgresql")
		if dst != "" {
			t.Errorf("%q: destTable = %q, want empty (the selected table must decide)", w, dst)
		}
		if src == w {
			t.Errorf("%q: sourceTable = %q, a function word", w, src)
		}
	}
}

// A function word the patterns reject must not hide a real name later in the
// request: rejecting it at the end (as the article guard did) left destTable
// empty even when the user named one.
func TestARejectedCaptureDoesNotHideTheNamedTable(t *testing.T) {
	cases := []struct{ req, want string }{
		{cdcPrefix + "Sync the accounts table in shop into analytics_accounts", "analytics_accounts"},
		{cdcPrefix + "Copy the accounts table in shop to table accounts_copy", "accounts_copy"},
	}
	for _, c := range cases {
		if _, dst := inferTablesFromUserRequest(c.req, "postgresql", "postgresql"); dst != c.want {
			t.Errorf("%q: destTable = %q, want %q", c.req, dst, c.want)
		}
	}
}

// The run reads the prefixed request; the table the sink pins must not depend on
// the gateway's prefix sentence, and a restart (SinkDestinationTable over the stored
// request) must pin what the run pinned.
func TestTheRunAndARestartPinTheSameTable(t *testing.T) {
	cases := []struct {
		name, req string
		tables    []string
		want      string
	}{
		{"the rel030 repro", "Stream changes from the accounts table in Shop CDC source to Demo warehouse using CDC", []string{"public.accounts"}, "accounts"},
		{"a named destination table", "Stream changes from table accounts to Demo warehouse table acct_copy", []string{"public.accounts"}, "acct_copy"},
		{"into <name>", "copy orders into analytics_orders", []string{"shop.orders"}, "analytics_orders"},
		{"multi-table routes per table", "Stream changes from the accounts table in Shop", []string{"public.accounts", "public.orders"}, ""},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			run := SinkDestinationTable(cdcPrefix+c.req, "postgresql", "postgresql", c.tables)
			bare := SinkDestinationTable(c.req, "postgresql", "postgresql", c.tables)
			if run != c.want || bare != c.want {
				t.Fatalf("pinned table: prefixed request %q, bare request %q, want %q", run, bare, c.want)
			}
			task := &ExecutorTask{
				Source: &ConnectorConfig{Type: "postgresql"}, Destination: &ConnectorConfig{Type: "postgresql"},
				Params: map[string]interface{}{"tables": c.tables, "user_request": cdcPrefix + c.req},
			}
			if got := singleTableDestination(taskInferredDestTable(task), taskSinkTables(task)); got != run {
				t.Fatalf("the run path pins %q, SinkDestinationTable %q", got, run)
			}
		})
	}
}

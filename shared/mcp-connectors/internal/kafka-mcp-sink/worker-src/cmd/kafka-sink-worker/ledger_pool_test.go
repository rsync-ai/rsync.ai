package main

import "testing"

func TestResolveLedgerPool(t *testing.T) {
	for _, c := range []struct {
		open, idle         string
		wantOpen, wantIdle int
	}{
		{"", "", 10, 5}, // unset keeps the historical 10/5
		{"4", "2", 4, 2},
		{" 6 ", " 3 ", 6, 3},
		{"3", "5", 3, 3}, // idle clamped to open
		{"4", "0", 4, 0}, // zero idle is legal: close every connection when idle
		{"0", "2", 10, 2},
		{"-1", "-1", 10, 5},
		{"lots", "few", 10, 5},
		{"5000", "", 10, 5},
	} {
		t.Setenv(EnvLedgerMaxOpenConns, c.open)
		t.Setenv(EnvLedgerMaxIdleConns, c.idle)
		gotOpen, gotIdle := resolveLedgerPool()
		if gotOpen != c.wantOpen || gotIdle != c.wantIdle {
			t.Errorf("open=%q idle=%q: got %d/%d, want %d/%d", c.open, c.idle, gotOpen, gotIdle, c.wantOpen, c.wantIdle)
		}
	}
}

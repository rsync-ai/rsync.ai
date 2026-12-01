package workers

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// Every worker that polls the correlation store must wait in
// pollCorrelationRequests, on the agent type it polls for.
//
// The class this guards: a poller on its own ticker. Seven workers each ran
// PollPendingRequests (a Redis SCAN) on a 100ms ticker, ~70 SCAN/s on an idle
// stack. And a wake-up subscription for the wrong agent type is silent: that
// worker never wakes and only finds its requests on the 5s fallback poll, so
// every step it runs is 5s slower with nothing in the logs.
func TestCorrelationPollersWaitForWakeUps(t *testing.T) {
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	pollCall := regexp.MustCompile(`\.PollPendingRequests\([^,]+, "([a-z_]+)"\)`)
	waitCall := regexp.MustCompile(`pollCorrelationRequests\([^,]+, [^,]+, "([a-z_]+)"`)
	ownTicker := regexp.MustCompile(`time\.(NewTicker|Tick)\(`)

	pollers := 0
	for _, f := range files {
		if strings.HasSuffix(f, "_test.go") {
			continue
		}
		src, err := os.ReadFile(f)
		if err != nil {
			t.Fatal(err)
		}
		polls := pollCall.FindAllSubmatch(src, -1)
		if len(polls) == 0 {
			continue
		}
		pollers++
		if len(polls) != 1 {
			t.Errorf("%s: %d PollPendingRequests calls; one poller per file keeps its wake-up next to it", f, len(polls))
			continue
		}
		polled := string(polls[0][1])

		if ownTicker.Match(src) {
			t.Errorf("%s polls %q on its own ticker; wait in pollCorrelationRequests instead (request_wakeup.go)", f, polled)
		}
		waits := waitCall.FindAllSubmatch(src, -1)
		if len(waits) != 1 {
			t.Errorf("%s polls %q but has %d pollCorrelationRequests calls, want 1", f, polled, len(waits))
			continue
		}
		if woken := string(waits[0][1]); woken != polled {
			t.Errorf("%s polls %q but waits for wake-ups for %q: it would only ever run on the fallback poll", f, polled, woken)
		}
	}
	// Armed: a rename that hides every poller from this scan must fail, not pass.
	if pollers == 0 {
		t.Fatal("found no PollPendingRequests caller in this package; the guard is scanning nothing")
	}
	t.Logf("%d correlation pollers checked", pollers)
}

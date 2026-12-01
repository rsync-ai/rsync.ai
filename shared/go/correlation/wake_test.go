package correlation

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-redis/redis/v8"
)

type received struct {
	msg interface{}
	err error
}

// fakeReceiver hands out queued pub/sub replies and then blocks, like an idle
// subscription, until ctx ends.
type fakeReceiver struct{ q chan received }

func (f *fakeReceiver) Receive(ctx context.Context) (interface{}, error) {
	select {
	case r := <-f.q:
		return r.msg, r.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func startWatch(t *testing.T, agentType string) (*fakeReceiver, <-chan struct{}) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	f := &fakeReceiver{q: make(chan received, 8)}
	wake := make(chan struct{}, 1)
	go watchRequests(ctx, f, agentType, wake, time.Millisecond)
	return f, wake
}

func expectWake(t *testing.T, wake <-chan struct{}, want bool, why string) {
	t.Helper()
	select {
	case <-wake:
		if !want {
			t.Fatalf("%s: woke, want no wake-up", why)
		}
	case <-time.After(100 * time.Millisecond):
		if want {
			t.Fatalf("%s: no wake-up, want one", why)
		}
	}
}

func TestWatchRequestsWakesOnlyForItsAgentType(t *testing.T) {
	f, wake := startWatch(t, "planner")

	f.q <- received{msg: &redis.Message{Channel: RequestNotifyChannel, Payload: "executor"}}
	expectWake(t, wake, false, "publish for another agent type")

	f.q <- received{msg: &redis.Message{Channel: RequestNotifyChannel, Payload: "planner"}}
	expectWake(t, wake, true, "publish for this agent type")

	f.q <- received{msg: &redis.Message{Channel: RequestNotifyChannel, Payload: ""}}
	expectWake(t, wake, true, "empty payload (broadcast)")
}

func TestWatchRequestsWakesOnEverySubscribe(t *testing.T) {
	f, wake := startWatch(t, "planner")

	f.q <- received{msg: &redis.Subscription{Kind: "subscribe", Channel: RequestNotifyChannel, Count: 1}}
	expectWake(t, wake, true, "initial subscribe")

	// A dropped connection: go-redis returns the error, then re-subscribes and the
	// next Receive returns the confirmation. Whatever was published in between is
	// gone, so the re-subscribe must wake the worker to look.
	f.q <- received{err: errors.New("read: connection reset by peer")}
	f.q <- received{msg: &redis.Subscription{Kind: "subscribe", Channel: RequestNotifyChannel, Count: 1}}
	expectWake(t, wake, true, "re-subscribe after an error")
}

func TestWatchRequestsCoalescesWakeUps(t *testing.T) {
	f, wake := startWatch(t, "planner")
	for i := 0; i < 5; i++ {
		f.q <- received{msg: &redis.Message{Payload: "planner"}}
	}
	time.Sleep(50 * time.Millisecond)
	expectWake(t, wake, true, "first of a burst")
	expectWake(t, wake, false, "rest of the burst (one pending wake-up covers it)")
}

func TestRunPollLoopPollsAtStartOnWakeAndOnFallback(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	wake := make(chan struct{}, 1)
	var polls atomic.Int32
	done := make(chan struct{})
	go func() {
		RunPollLoop(ctx, wake, time.Hour, func() { polls.Add(1) })
		close(done)
	}()

	waitFor := func(n int32, why string) {
		t.Helper()
		deadline := time.Now().Add(time.Second)
		for polls.Load() < n {
			if time.Now().After(deadline) {
				t.Fatalf("%s: %d polls, want %d", why, polls.Load(), n)
			}
			time.Sleep(time.Millisecond)
		}
	}
	waitFor(1, "start")
	wake <- struct{}{}
	waitFor(2, "wake-up")

	// With an hour-long fallback and no wake-up, nothing else polls.
	time.Sleep(50 * time.Millisecond)
	if got := polls.Load(); got != 2 {
		t.Fatalf("idle loop polled: %d polls, want 2", got)
	}

	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("RunPollLoop did not return after ctx was cancelled")
	}
}

func TestRunPollLoopFallbackPollsWithoutWakeUps(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var polls atomic.Int32
	go RunPollLoop(ctx, make(chan struct{}), 10*time.Millisecond, func() { polls.Add(1) })

	time.Sleep(100 * time.Millisecond)
	if got := polls.Load(); got < 3 {
		t.Fatalf("fallback ticker: %d polls in 100ms at a 10ms interval, want >= 3", got)
	}
}

func TestFallbackPollIntervalFromEnv(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want time.Duration
	}{
		{"", 5 * time.Second},
		{"30s", 30 * time.Second},
		{" 2s ", 2 * time.Second},
		{"0s", 5 * time.Second},
		{"-1s", 5 * time.Second},
		{"soon", 5 * time.Second},
	} {
		t.Setenv(EnvFallbackPollInterval, tc.raw)
		if got := FallbackPollIntervalFromEnv(); got != tc.want {
			t.Errorf("%s=%q: got %s, want %s", EnvFallbackPollInterval, tc.raw, got, tc.want)
		}
	}
}

package correlation

import (
	"context"
	"os"
	"strings"
	"time"

	"github.com/go-redis/redis/v8"
	log "github.com/sirupsen/logrus"
)

// ==============================================================================
// REQUEST WAKE-UPS
// ==============================================================================
// Workers used to run PollPendingRequests on a 100ms ticker: seven orchestrator
// workers, each a SCAN over agent:request:* ten times a second, so an idle stack
// sent Redis ~70 SCAN/s and kept a 2-core node measurably busy doing nothing.
//
// Now the temporal-adapter PUBLISHes the agent type on RequestNotifyChannel right
// after it writes agent:request:<id> (backend-temporal-adapter
// internal/correlation/store.go WriteRequest), and a worker polls when that wakes
// it. A slow fallback poll stays, for everything a publish can miss: a wake-up
// sent while the subscriber was reconnecting, an adapter that predates the
// publish (mixed versions during an upgrade), and a claim that expired after its
// worker crashed. None of those lose a request; they only wait for the fallback.

// RequestNotifyChannel is the pub/sub channel the adapter publishes an agent type
// on after writing a request. The adapter does not import this package and keeps
// its own copy of the name; a test there checks the two stay equal.
const RequestNotifyChannel = "agent:request:new"

const (
	// EnvFallbackPollInterval overrides how often a worker polls with no wake-up.
	EnvFallbackPollInterval     = "CORRELATION_FALLBACK_POLL_INTERVAL"
	defaultFallbackPollInterval = 5 * time.Second

	// How long to wait before receiving again after a pub/sub error (Redis down,
	// connection dropped), so a Redis outage is not a hot loop.
	resubscribeBackoff = time.Second
)

// FallbackPollIntervalFromEnv returns how often a worker polls when nothing wakes
// it: CORRELATION_FALLBACK_POLL_INTERVAL as a Go duration, default 5s.
func FallbackPollIntervalFromEnv() time.Duration {
	raw := strings.TrimSpace(os.Getenv(EnvFallbackPollInterval))
	if raw == "" {
		return defaultFallbackPollInterval
	}
	if d, err := time.ParseDuration(raw); err == nil && d > 0 {
		return d
	}
	log.WithField("value", raw).Warnf("Invalid %s; using default %s", EnvFallbackPollInterval, defaultFallbackPollInterval)
	return defaultFallbackPollInterval
}

// WatchRequests subscribes to RequestNotifyChannel and returns a channel that
// receives a value whenever a request for agentType may be waiting: a publish
// naming agentType, a publish with an empty payload (wakes every type), and every
// (re)subscribe, since anything published while unsubscribed was missed. Wake-ups
// coalesce: the channel holds at most one, which is enough because one poll
// returns every pending request of the type. The subscription ends with ctx.
//
// It holds one Redis connection that sends nothing while idle: Receive blocks
// with no read deadline and no health-check ping, so an idle worker costs Redis
// zero commands per second.
func (c *Client) WatchRequests(ctx context.Context, agentType string) <-chan struct{} {
	wake := make(chan struct{}, 1)
	ps := c.redis.Subscribe(ctx, RequestNotifyChannel)
	go func() {
		<-ctx.Done()
		// Receive does not watch ctx; closing the PubSub is what unblocks it.
		_ = ps.Close()
	}()
	go watchRequests(ctx, ps, agentType, wake, resubscribeBackoff)
	return wake
}

// receiver is the one PubSub method watchRequests uses, so a test can feed it.
type receiver interface {
	Receive(ctx context.Context) (interface{}, error)
}

func watchRequests(ctx context.Context, r receiver, agentType string, wake chan<- struct{}, backoff time.Duration) {
	for {
		msg, err := r.Receive(ctx)
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			// go-redis reconnects and re-subscribes on the next Receive, which then
			// returns the subscribe confirmation handled below.
			log.WithError(err).WithField("agent_type", agentType).Debug("correlation wake-up subscription error; retrying")
			select {
			case <-ctx.Done():
				return
			case <-time.After(backoff):
			}
			continue
		}
		switch m := msg.(type) {
		case *redis.Subscription:
			if m.Kind == "subscribe" {
				signal(wake)
			}
		case *redis.Message:
			if wakes(m.Payload, agentType) {
				signal(wake)
			}
		}
	}
}

// wakes reports whether a published payload concerns agentType. An empty payload
// is a broadcast.
func wakes(payload, agentType string) bool {
	p := strings.TrimSpace(payload)
	return p == "" || p == agentType
}

// signal does a non-blocking send: a wake-up already pending covers this one.
func signal(wake chan<- struct{}) {
	select {
	case wake <- struct{}{}:
	default:
	}
}

// RunPollLoop calls poll once at start, then on every wake-up, and at least every
// fallback interval, until ctx is done. poll runs on this goroutine, so wake-ups
// that arrive during a poll collapse into one more poll after it.
func RunPollLoop(ctx context.Context, wake <-chan struct{}, fallback time.Duration, poll func()) {
	if fallback <= 0 {
		fallback = defaultFallbackPollInterval
	}
	poll()
	t := time.NewTicker(fallback)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-wake:
			poll()
		case <-t.C:
			poll()
		}
	}
}

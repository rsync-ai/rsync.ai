package workers

import (
	"context"

	"github.com/rsync-ai/shared/correlation"
	log "github.com/sirupsen/logrus"
)

// pollCorrelationRequests runs a worker's poll when the temporal-adapter
// publishes a request for agentType, and at least every
// CORRELATION_FALLBACK_POLL_INTERVAL (5s) otherwise, until ctx is done.
//
// Every worker's startRedisPoller used to run its poll on a 100ms ticker: seven
// workers, each a SCAN of agent:request:* ten times a second, ~70 Redis SCAN/s on
// a stack with nothing to do. agentType must be the same string the worker's
// poll passes to PollPendingRequests (request_wakeup_guard_test.go checks it).
func pollCorrelationRequests(ctx context.Context, client *correlation.Client, agentType string, logger *log.Entry, poll func() error) {
	run := func() {
		if err := poll(); err != nil {
			logger.WithError(err).Debug("Poll error")
		}
	}
	correlation.RunPollLoop(ctx, client.WatchRequests(ctx, agentType), correlation.FallbackPollIntervalFromEnv(), run)
	logger.Info("Redis poller stopped")
}

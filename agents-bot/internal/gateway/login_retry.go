package gateway

import (
	"context"
	"fmt"
	"math/rand/v2"
	"time"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/logging"
)

// Mezon login retry pacing: start at loginRetryInitialDelay, double up to
// loginRetryMaxDelay, spread each wait by ±loginRetryJitter. Variables so tests
// can shorten them.
var (
	loginRetryInitialDelay = 5 * time.Second
	loginRetryMaxDelay     = 5 * time.Minute
)

const loginRetryJitter = 0.2

// loginWithRetry calls login until it succeeds or ctx is cancelled. Exiting on
// the first failure would let systemd restart the bot in a tight loop, and
// every restart authenticates again: while the server is refusing the bot's IP
// that only adds requests held against it.
func loginWithRetry(ctx context.Context, login func() error) error {
	delay := loginRetryInitialDelay
	for attempt := 1; ; attempt++ {
		err := login()
		if err == nil {
			return nil
		}
		wait := jitterDelay(delay)
		logging.L.Warn("agents-bot: mezon login failed, retrying",
			append([]any{"attempt", attempt, "retry_in", wait.Round(time.Millisecond).String()}, logging.ErrAttrs(err)...)...)
		timer := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			timer.Stop()
			return fmt.Errorf("gateway: mezon login: %w", err)
		case <-timer.C:
		}
		if delay *= 2; delay > loginRetryMaxDelay {
			delay = loginRetryMaxDelay
		}
	}
}

// jitterDelay spreads d by ±loginRetryJitter.
func jitterDelay(d time.Duration) time.Duration {
	if d <= 0 {
		return d
	}
	spread := float64(d) * loginRetryJitter
	return d + time.Duration((rand.Float64()*2-1)*spread)
}

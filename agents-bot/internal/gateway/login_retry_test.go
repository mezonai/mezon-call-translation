package gateway

import (
	"context"
	"errors"
	"testing"
	"time"
)

func shortLoginRetry(t *testing.T) {
	t.Helper()
	origInit, origMax := loginRetryInitialDelay, loginRetryMaxDelay
	loginRetryInitialDelay, loginRetryMaxDelay = time.Millisecond, 4*time.Millisecond
	t.Cleanup(func() { loginRetryInitialDelay, loginRetryMaxDelay = origInit, origMax })
}

func TestLoginWithRetryRetriesUntilSuccess(t *testing.T) {
	shortLoginRetry(t)
	calls := 0
	err := loginWithRetry(context.Background(), func() error {
		calls++
		if calls < 4 {
			return errors.New("dial tcp: connection refused")
		}
		return nil
	})
	if err != nil {
		t.Fatalf("loginWithRetry: %v", err)
	}
	if calls != 4 {
		t.Errorf("login calls = %d, want 4", calls)
	}
}

func TestLoginWithRetryStopsOnCancel(t *testing.T) {
	shortLoginRetry(t)
	ctx, cancel := context.WithCancel(context.Background())
	loginErr := errors.New("authenticate: status 503")
	calls := 0
	err := loginWithRetry(ctx, func() error {
		calls++
		if calls == 3 {
			cancel()
		}
		return loginErr
	})
	if !errors.Is(err, loginErr) {
		t.Fatalf("err = %v, want the last login error", err)
	}
	if calls != 3 {
		t.Errorf("login calls = %d, want 3 (none after cancel)", calls)
	}
}

func TestLoginWithRetryNoRetryOnSuccess(t *testing.T) {
	shortLoginRetry(t)
	calls := 0
	if err := loginWithRetry(context.Background(), func() error { calls++; return nil }); err != nil || calls != 1 {
		t.Errorf("loginWithRetry = %v after %d calls, want nil after 1", err, calls)
	}
}

func TestJitterDelay(t *testing.T) {
	const d = time.Second
	lo, hi := time.Duration(float64(d)*(1-loginRetryJitter)), time.Duration(float64(d)*(1+loginRetryJitter))
	for range 1000 {
		if got := jitterDelay(d); got < lo || got > hi {
			t.Fatalf("jitterDelay(%s) = %s, want within [%s, %s]", d, got, lo, hi)
		}
	}
	if got := jitterDelay(0); got != 0 {
		t.Errorf("jitterDelay(0) = %s", got)
	}
}

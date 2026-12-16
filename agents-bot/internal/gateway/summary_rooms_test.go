package gateway

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/config"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

// queueSummaryStream behaves like one Redis consumer group: ReadGroup hands
// out queued messages once, and AutoClaim returns delivered messages that have
// not been acked yet when autoClaimAll is set.
type queueSummaryStream struct {
	mu           sync.Mutex
	queue        []redis.XMessage
	delivered    map[string]redis.XMessage
	acked        []string
	autoClaimAll bool
	autoClaims   int
	keptAlive    map[string]int
	maxRooms     int
	readWhenFull bool
}

func newQueueSummaryStream(maxRooms int, messages ...redis.XMessage) *queueSummaryStream {
	return &queueSummaryStream{queue: messages, delivered: map[string]redis.XMessage{}, keptAlive: map[string]int{}, maxRooms: maxRooms}
}

func (s *queueSummaryStream) EnsureGroup(context.Context, string, string) error { return nil }

func (s *queueSummaryStream) ReadGroup(ctx context.Context, _, _, _ string, block time.Duration) ([]redis.XMessage, error) {
	s.mu.Lock()
	// Every delivered, unacked message holds a room slot, and the notifier
	// must take a free slot before reading.
	if len(s.delivered) >= s.maxRooms {
		s.readWhenFull = true
	}
	if len(s.queue) > 0 {
		msg := s.queue[0]
		s.queue = s.queue[1:]
		s.delivered[msg.ID] = msg
		s.mu.Unlock()
		return []redis.XMessage{msg}, nil
	}
	s.mu.Unlock()
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-time.After(block):
		return nil, nil
	}
}

func (s *queueSummaryStream) AutoClaim(context.Context, string, string, string, time.Duration, string) ([]redis.XMessage, string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.autoClaims++
	if !s.autoClaimAll {
		return nil, "0-0", nil
	}
	var messages []redis.XMessage
	for _, msg := range s.delivered {
		messages = append(messages, msg)
	}
	return messages, "0-0", nil
}

func (s *queueSummaryStream) DeliveryCount(context.Context, string, string, string) (int64, error) {
	return 1, nil
}

func (s *queueSummaryStream) MoveToDLQ(context.Context, string, map[string]any) error { return nil }

func (s *queueSummaryStream) KeepAlive(_ context.Context, _, _, _ string, ids ...string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, id := range ids {
		s.keptAlive[id]++
	}
	return nil
}

func (s *queueSummaryStream) keepAliveCount(id string) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.keptAlive[id]
}

func (s *queueSummaryStream) Ack(_ context.Context, _, _ string, ids ...string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, id := range ids {
		delete(s.delivered, id)
		s.acked = append(s.acked, id)
	}
	return nil
}

func (s *queueSummaryStream) Close() error { return nil }

func (s *queueSummaryStream) snapshot() (acked []string, autoClaims int, readWhenFull bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.acked), s.autoClaims, s.readWhenFull
}

func summaryTaskMessage(n int) redis.XMessage {
	room := fmt.Sprintf("room-%d", n)
	return redis.XMessage{
		ID: fmt.Sprintf("1700000000000-%d", n),
		Values: map[string]any{
			"room_id":      room,
			"summary":      `{"room_id":"` + room + `","summary_data":{"summary":"Context\nMeeting content"}}`,
			"participants": `[{"identity":"123","name":"Alice"}]`,
		},
	}
}

// summaryTaskGateway returns a gateway whose orchestrator claim endpoint is
// served by onClaim. Claims return no recipients, so no DM is sent.
func summaryTaskGateway(t *testing.T, stream summaryStreamClient, maxRooms int, claimIdle time.Duration, onClaim func(room string)) *Gateway {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/summary-dm/claim") {
			t.Errorf("unexpected request %s", r.URL.Path)
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		onClaim(strings.Split(r.URL.Path, "/")[4])
		_, _ = io.WriteString(w, `{"recipient_ids":[]}`)
	}))
	t.Cleanup(server.Close)
	g := &Gateway{
		client: testMezonClient(t, server.URL),
		cfg: config.Config{
			MeetingTimezone: "UTC", MeetingDetailBaseURL: "https://example.com/room",
			SummaryDMMaxRooms: maxRooms, SummaryDMBlockTimeout: 5 * time.Millisecond, SummaryDMClaimIdle: claimIdle,
		},
		summaryOrch:   orchestratorclient.New(server.URL, "internal-api-key"),
		summaryStream: stream,
	}
	g.client.ClientID = "999"
	return g
}

// runNotifier starts the notifier and returns a function that stops it and
// waits for it to return.
func runNotifier(t *testing.T, g *Gateway) (stop func()) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		g.runSummaryStreamConsumer(ctx)
	}()
	return func() {
		cancel()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Fatal("notifier did not stop")
		}
	}
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(2 * time.Millisecond)
	}
}

func TestSummaryTasksRunInParallelUpToRoomLimit(t *testing.T) {
	const maxRooms, taskCount = 3, 8
	var messages []redis.XMessage
	for i := range taskCount {
		messages = append(messages, summaryTaskMessage(i))
	}
	stream := newQueueSummaryStream(maxRooms, messages...)

	var mu sync.Mutex
	var active, peak int
	limitReached := make(chan struct{})
	g := summaryTaskGateway(t, stream, maxRooms, time.Minute, func(string) {
		mu.Lock()
		active++
		if active > peak {
			peak = active
			if peak == maxRooms {
				close(limitReached)
			}
		}
		mu.Unlock()
		// Hold the first rooms until the limit is reached, proving they overlap.
		select {
		case <-limitReached:
		case <-time.After(3 * time.Second):
			t.Error("rooms did not run in parallel")
		}
		time.Sleep(5 * time.Millisecond) // Let any room above the limit show up.
		mu.Lock()
		active--
		mu.Unlock()
	})

	stop := runNotifier(t, g)
	waitFor(t, "every task to be acked", func() bool {
		acked, _, _ := stream.snapshot()
		return len(acked) == taskCount
	})
	stop()

	acked, _, readWhenFull := stream.snapshot()
	slices.Sort(acked)
	for i := range taskCount {
		if _, found := slices.BinarySearch(acked, messages[i].ID); !found {
			t.Errorf("task %s was not acked: %v", messages[i].ID, acked)
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if peak != maxRooms {
		t.Errorf("peak parallel rooms = %d, want %d", peak, maxRooms)
	}
	if readWhenFull {
		t.Error("read a task from Redis while every room slot was busy")
	}
}

func TestReclaimDoesNotRestartRunningTask(t *testing.T) {
	// Two slots: with every slot busy the notifier waits instead of reclaiming.
	stream := newQueueSummaryStream(2, summaryTaskMessage(1))
	stream.autoClaimAll = true // Redis returns the running task once it is idle long enough.
	var claims atomic.Int32
	release := make(chan struct{})
	var releaseOnce sync.Once
	unblock := func() { releaseOnce.Do(func() { close(release) }) }
	t.Cleanup(unblock) // Runs before the server closes, even if the test fails.
	g := summaryTaskGateway(t, stream, 2, 20*time.Millisecond, func(string) {
		claims.Add(1)
		<-release
	})

	stop := runNotifier(t, g)
	defer stop()
	waitFor(t, "the task to start", func() bool { return claims.Load() == 1 })
	waitFor(t, "several reclaim passes", func() bool {
		_, autoClaims, _ := stream.snapshot()
		return autoClaims >= 5
	})
	unblock()
	waitFor(t, "the task to be acked", func() bool {
		acked, _, _ := stream.snapshot()
		return len(acked) == 1
	})
	time.Sleep(50 * time.Millisecond) // Give a wrongly restarted task time to show up.
	if got := claims.Load(); got != 1 {
		t.Errorf("task processed %d times, want 1", got)
	}
}

func TestNotifierWaitsForRunningTasksBeforeReturning(t *testing.T) {
	pool := newSummaryRoomPool(2)
	if !pool.acquire(context.Background()) {
		t.Fatal("no free slot")
	}
	release := make(chan struct{})
	var finished atomic.Bool
	pool.start("1-0", func() {
		<-release
		finished.Store(true)
	})
	if !pool.running("1-0") {
		t.Fatal("task not tracked as running")
	}
	// A second start of the same message gives its slot back.
	if !pool.acquire(context.Background()) || pool.start("1-0", func() { t.Error("started twice") }) {
		t.Fatal("same message started twice")
	}
	waited := make(chan struct{})
	go func() {
		pool.wait()
		close(waited)
	}()
	select {
	case <-waited:
		t.Fatal("wait returned while a task was running")
	case <-time.After(20 * time.Millisecond):
	}
	close(release)
	<-waited
	if !finished.Load() || pool.running("1-0") || len(pool.slots) != 0 {
		t.Fatalf("finished=%v running=%v slots in use=%d", finished.Load(), pool.running("1-0"), len(pool.slots))
	}
}

func TestRunningTasksAreKeptAliveInRedis(t *testing.T) {
	stream := newQueueSummaryStream(2, summaryTaskMessage(1))
	release := make(chan struct{})
	var releaseOnce sync.Once
	unblock := func() { releaseOnce.Do(func() { close(release) }) }
	t.Cleanup(unblock)
	started := make(chan struct{})
	g := summaryTaskGateway(t, stream, 2, 30*time.Millisecond, func(string) {
		close(started)
		<-release
	})

	stop := runNotifier(t, g)
	defer stop()
	<-started
	id := summaryTaskMessage(1).ID
	waitFor(t, "the running task to be kept alive", func() bool { return stream.keepAliveCount(id) >= 3 })
	unblock()
	waitFor(t, "the task to be acked", func() bool {
		acked, _, _ := stream.snapshot()
		return len(acked) == 1
	})
	before := stream.keepAliveCount(id)
	time.Sleep(60 * time.Millisecond)
	if after := stream.keepAliveCount(id); after != before {
		t.Errorf("finished task still kept alive: %d -> %d calls", before, after)
	}
}

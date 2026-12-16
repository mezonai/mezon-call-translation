package gateway

import (
	"context"
	"sync"
)

// summaryRoomPool runs summary DM tasks (one per room) in the background, at
// most a fixed number at a time. It also remembers which stream messages are
// still running: XAUTOCLAIM can return a message this bot is still working on
// once it has been running longer than the claim idle time, and that message
// must not be started a second time. Running messages are also kept alive in
// Redis (see keepRunningSummaryTasksAlive) so this rarely happens.
type summaryRoomPool struct {
	slots chan struct{}
	wg    sync.WaitGroup

	mu       sync.Mutex
	inFlight map[string]struct{} // stream message IDs being processed
}

func newSummaryRoomPool(maxRooms int) *summaryRoomPool {
	return &summaryRoomPool{
		slots:    make(chan struct{}, max(1, maxRooms)),
		inFlight: make(map[string]struct{}),
	}
}

// acquire waits for a free room slot. It returns false if ctx ends first.
func (p *summaryRoomPool) acquire(ctx context.Context) bool {
	select {
	case p.slots <- struct{}{}:
		return true
	case <-ctx.Done():
		return false
	}
}

func (p *summaryRoomPool) release() { <-p.slots }

// running reports whether the message is still being processed.
func (p *summaryRoomPool) running(messageID string) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	_, ok := p.inFlight[messageID]
	return ok
}

// start runs process in the background on a slot taken with acquire. If the
// message is already running, it gives the slot back and returns false.
func (p *summaryRoomPool) start(messageID string, process func()) bool {
	p.mu.Lock()
	if _, ok := p.inFlight[messageID]; ok {
		p.mu.Unlock()
		p.release()
		return false
	}
	p.inFlight[messageID] = struct{}{}
	p.mu.Unlock()

	p.wg.Go(func() {
		defer func() {
			p.mu.Lock()
			delete(p.inFlight, messageID)
			p.mu.Unlock()
			p.release()
		}()
		process()
	})
	return true
}

// ids returns the IDs of the messages being processed.
func (p *summaryRoomPool) ids() []string {
	p.mu.Lock()
	defer p.mu.Unlock()
	ids := make([]string, 0, len(p.inFlight))
	for id := range p.inFlight {
		ids = append(ids, id)
	}
	return ids
}

// wait blocks until every started task has finished.
func (p *summaryRoomPool) wait() { p.wg.Wait() }

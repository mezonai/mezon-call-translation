package gateway

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/logging"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

// Refresh first. Only missing/rejected refresh credentials require full login.
func (g *Gateway) recoverOrchestratorSession(ctx context.Context, session *orchestratorclient.BotSession) error {
	if session.RefreshToken != "" {
		newSession, err := g.summaryOrch.RefreshSession(ctx, session.RefreshToken)
		if err == nil {
			*session = *newSession
			return nil
		}
		if !errors.Is(err, orchestratorclient.ErrUnauthorized) {
			return err // Timeout/500: try later. 403: permission failure.
		}
		session.RefreshToken = ""
	}
	newSession, err := g.summaryOrch.AuthenticateBot(ctx, g.cfg.BotID, g.cfg.BotToken)
	if err != nil {
		return err
	}
	*session = *newSession
	return nil
}

// Keep this event's data in local variables until both reads succeed. The SSE
// callback waits here, so reconnect/replay is not needed to retry this event.
// No formatting or DM sending happens in this retry loop.
func (g *Gateway) fetchSummaryData(ctx context.Context, session *orchestratorclient.BotSession, roomID string, retryDelay time.Duration) (*orchestratorclient.RoomSummary, []orchestratorclient.Participant, error) {
	var summary *orchestratorclient.RoomSummary
	var participants []orchestratorclient.Participant
	rosterLoaded := false
	needsRecovery := false
	var err error
	const maxAttempts = 3

	for attempt := 1; attempt <= maxAttempts; attempt++ {
		if attempt > 1 {
			timer := time.NewTimer(retryDelay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return nil, nil, ctx.Err()
			case <-timer.C:
			}
			retryDelay *= 2
		}
		if ctx.Err() != nil {
			return nil, nil, ctx.Err()
		}

		// 1. Recover authentication if the previous read returned 401.
		err = nil
		if needsRecovery {
			err = g.recoverOrchestratorSession(ctx, session)
			if err == nil {
				needsRecovery = false
			}
		}

		// 2. Fetch only what we have not already fetched successfully.
		if err == nil && summary == nil {
			summary, err = g.summaryOrch.GetRoomSummary(ctx, session.AccessToken, roomID)
		}
		if err == nil && !rosterLoaded {
			participants, err = g.summaryOrch.GetRoomParticipants(ctx, session.AccessToken, roomID)
			rosterLoaded = err == nil // An empty roster is still a successful read.
		}
		if err == nil {
			return summary, participants, nil
		}

		// 3. Permission/invalid-data errors stop now. Authentication and
		// temporary network/server failures may use the next bounded attempt.
		if ctx.Err() != nil {
			return nil, nil, ctx.Err()
		}
		if !orchestratorclient.Retryable(err) || attempt == maxAttempts {
			return nil, nil, fmt.Errorf("room %s: fetch failed after %d attempt(s): %w", roomID, attempt, err)
		}
		if errors.Is(err, orchestratorclient.ErrUnauthorized) {
			needsRecovery = true
		}
		logging.L.Warn("agents-bot: keeping summary event pending for retry",
			"room_id", roomID, "attempt", attempt, "retry_in", retryDelay)
	}
	return nil, nil, err
}

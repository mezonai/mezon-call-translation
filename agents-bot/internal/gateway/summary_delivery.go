package gateway

import (
	"context"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/logging"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

// deliverSummaryDMs sends one room's summary to its claimed recipients in
// parallel, at most cfg.SummaryDMMaxPerRoom at a time, and returns once every
// recipient has been handled. It returns how many sends failed. The shared
// limiter still caps the request rate.
//
// Once ctx is cancelled (shutdown), recipients not started yet are recorded as
// failed without contacting Mezon. They must not stay "pending": a pending
// claim is skipped for SUMMARY_DM_CLAIM_TIMEOUT_MINUTES, so the retried task
// could be acked without them, while a failed one is claimed again at once.
func (g *Gateway) deliverSummaryDMs(ctx context.Context, roomID string, recipients []string, content *MeetingContent) int {
	slots := make(chan struct{}, max(1, g.cfg.SummaryDMMaxPerRoom))
	var wg sync.WaitGroup
	var failed atomic.Int64
	for i, participantID := range recipients {
		if ctx.Err() == nil {
			select {
			case slots <- struct{}{}:
			case <-ctx.Done():
			}
		}
		if ctx.Err() != nil {
			// The slot taken above, if any, is never released: nothing else starts.
			wg.Wait()
			return int(failed.Load()) + g.recordUnsentSummaryDMs(ctx, roomID, recipients[i:])
		}
		wg.Go(func() {
			defer func() { <-slots }()
			if !g.deliverSummaryDM(ctx, roomID, participantID, content) {
				failed.Add(1)
			}
		})
	}
	wg.Wait()
	return int(failed.Load())
}

// deliverSummaryDM sends to one recipient and records the outcome. Delivery is
// independent per participant: one invalid/unreachable DM must not prevent the
// remaining attendees from receiving a summary.
//
// There is no overall deadline: waiting for the shared rate limiter can take
// long when the rate is low and many sends are queued, and it ends only when
// ctx is cancelled. Each Mezon call has its own timeout instead (systemHTTP for
// SendSystemMessage, the SDK for DM channel creation).
func (g *Gateway) deliverSummaryDM(ctx context.Context, roomID, participantID string, content *MeetingContent) bool {
	ack, sendErr := g.sendSummaryDM(ctx, participantID, content)

	result := orchestratorclient.SummaryDMResult{RecipientID: participantID, Status: "sent"}
	if sendErr != nil {
		result.Status = "failed"
		result.Error = sendErr.Error()
	} else {
		result.ChannelID = strconv.FormatInt(ack.GetChannelId(), 10)
		result.MessageID = strconv.FormatInt(ack.GetMessageId(), 10)
	}
	g.reportSummaryDMResult(ctx, roomID, result)
	if sendErr != nil {
		logging.L.Error(
			"agents-bot: send summary DM failed",
			append(logging.ErrAttrs(sendErr), "room_id", roomID, "participant_id", participantID)...,
		)
		return false
	}
	logging.L.Info(
		"agents-bot: summary DM sent",
		"room_id", roomID,
		"participant_id", participantID,
		"channel_id", ack.GetChannelId(),
		"message_id", ack.GetMessageId(),
	)
	return true
}

// recordUnsentSummaryDMs records recipients that were never started as failed,
// a few at a time, and returns how many there were.
func (g *Gateway) recordUnsentSummaryDMs(ctx context.Context, roomID string, recipients []string) int {
	if len(recipients) == 0 {
		return 0
	}
	logging.L.Warn(
		"agents-bot: stopping before sending summary DMs; recording them as failed for retry",
		"room_id", roomID, "count", len(recipients),
	)
	slots := make(chan struct{}, max(1, g.cfg.SummaryDMMaxPerRoom))
	var wg sync.WaitGroup
	for _, participantID := range recipients {
		slots <- struct{}{}
		wg.Go(func() {
			defer func() { <-slots }()
			g.reportSummaryDMResult(ctx, roomID, orchestratorclient.SummaryDMResult{
				RecipientID: participantID,
				Status:      "failed",
				Error:       "summary DM not sent: agents-bot stopped before sending",
			})
		})
	}
	wg.Wait()
	return len(recipients)
}

// reportSummaryDMResult records one outcome with orchestrator. It still runs
// when ctx is cancelled, so results reach orchestrator during shutdown.
func (g *Gateway) reportSummaryDMResult(ctx context.Context, roomID string, result orchestratorclient.SummaryDMResult) {
	reportCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	if err := g.summaryOrch.ReportSummaryDMResult(reportCtx, roomID, result); err != nil {
		logging.L.Error("agents-bot: record summary DM result failed",
			append(logging.ErrAttrs(err), "room_id", roomID, "participant_id", result.RecipientID)...)
	}
}

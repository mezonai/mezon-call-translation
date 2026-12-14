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
func (g *Gateway) deliverSummaryDMs(ctx context.Context, roomID string, recipients []string, content *MeetingContent) int {
	slots := make(chan struct{}, max(1, g.cfg.SummaryDMMaxPerRoom))
	var wg sync.WaitGroup
	var failed atomic.Int64
	for _, participantID := range recipients {
		// Wait for a free slot before starting, so queueing for one does not
		// count toward the recipient's send timeout.
		slots <- struct{}{}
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
func (g *Gateway) deliverSummaryDM(ctx context.Context, roomID, participantID string, content *MeetingContent) bool {
	sendCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
	ack, sendErr := g.sendSummaryDM(sendCtx, participantID, content)
	cancel()

	result := orchestratorclient.SummaryDMResult{RecipientID: participantID, Status: "sent"}
	if sendErr != nil {
		result.Status = "failed"
		result.Error = sendErr.Error()
	} else {
		result.ChannelID = strconv.FormatInt(ack.GetChannelId(), 10)
		result.MessageID = strconv.FormatInt(ack.GetMessageId(), 10)
	}
	reportCtx, reportCancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer reportCancel()
	if err := g.summaryOrch.ReportSummaryDMResult(reportCtx, roomID, result); err != nil {
		logging.L.Error("agents-bot: record summary DM result failed",
			append(logging.ErrAttrs(err), "room_id", roomID, "participant_id", participantID)...)
	}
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

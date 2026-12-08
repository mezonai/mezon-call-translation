package gateway

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	mezon "github.com/quangledang23/mezon-sdk-go"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/logging"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

const roomSummaryDoneEvent = "room_summary_done"

// runSummaryNotifier owns the long-lived metadata SSE subscription. A fresh
// orchestrator JWT is obtained on every reconnect, which also recovers from
// access-token expiry without persisting credentials locally.
func (g *Gateway) runSummaryNotifier(ctx context.Context) {
	backoff := time.Second
	for ctx.Err() == nil {
		// Authenticate with orchestrator. This token is used only for orchestrator endpoints:
		// - Metadata SSE
		// - Summary retrieval
		// - Participant retrieval
		session, err := g.summaryOrch.AuthenticateBot(ctx, g.cfg.BotID, g.cfg.BotToken)
		if err == nil {
			logging.L.Info("agents-bot: authenticated for summary metadata SSE")
			// This opens a long-running connection to: GET /api/v2/sse/metadata
			err = g.summaryOrch.StreamMetadata(
				ctx,
				session.AccessToken,
				func(event orchestratorclient.MetadataEvent) error {
					if event.EventType != roomSummaryDoneEvent {
						return nil
					}
					if event.Room.RoomID == "" {
						logging.L.Warn("agents-bot: room_summary_done event missing room_id", "event_id", event.EventID)
						return nil
					}

					handleErr := g.handleRoomSummaryDone(ctx, session, event)
					if handleErr != nil {
						logging.L.Error(
							"agents-bot: process room_summary_done failed",
							append(logging.ErrAttrs(handleErr), "room_id", event.Room.RoomID, "event_id", event.EventID)...,
						)
					}
					return nil
				},
			)
		}

		if ctx.Err() != nil {
			return
		}
		if errors.Is(err, orchestratorclient.ErrForbidden) {
			logging.L.Error("agents-bot: metadata SSE access denied; fix permissions and restart", logging.ErrAttrs(err)...)
			return
		}
		logging.L.Warn("agents-bot: summary metadata SSE disconnected", append(logging.ErrAttrs(err), "retry_in", backoff)...)

		// Reconnect after disconnection
		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		if backoff < 30*time.Second {
			backoff *= 2
			if backoff > 30*time.Second {
				backoff = 30 * time.Second
			}
		}
	}
}

func (g *Gateway) handleRoomSummaryDone(
	ctx context.Context,
	session *orchestratorclient.BotSession,
	event orchestratorclient.MetadataEvent,
) error {
	// Finish authentication/read retries before entering the delivery loop.
	summary, participants, err := g.fetchSummaryData(ctx, session, event.Room.RoomID, time.Second)
	if err != nil {
		return err
	}
	if strings.TrimSpace(summary.RoomName) == "" {
		summary.RoomName = event.Room.RoomName
	}
	location, err := time.LoadLocation(g.cfg.MeetingTimezone)
	if err != nil {
		return fmt.Errorf("meeting timezone: %w", err)
	}
	messageContent := buildSummaryContent(MeetingMessageData{
		Summary: summary, Participants: participants, BotUserID: g.client.ClientID,
		Timezone:  location,
		DetailURL: strings.TrimRight(g.cfg.MeetingDetailBaseURL, "/") + "/" + summary.RoomID,
	})
	if messageContent == nil {
		return fmt.Errorf("completed summary contains no message text")
	}
	recipients := g.recipientIDs(participants)
	if len(recipients) == 0 {
		logging.L.Warn("agents-bot: completed room has no eligible DM recipients", "room_id", event.Room.RoomID)
		return nil
	}

	claimedRecipients, err := g.summaryOrch.ClaimSummaryDMs(ctx, session.AccessToken, event.Room.RoomID, recipients)
	if err != nil {
		return fmt.Errorf("claim summary DM recipients: %w", err)
	}
	for _, participantID := range claimedRecipients {
		sendCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
		ack, sendErr := g.sendSummaryDM(sendCtx, participantID, messageContent)
		cancel()
		result := orchestratorclient.SummaryDMResult{RecipientID: participantID, Status: "sent"}
		if sendErr != nil {
			result.Status = "failed"
			result.Error = sendErr.Error()
		} else {
			result.ChannelID = strconv.FormatInt(ack.GetChannelId(), 10)
			result.MessageID = strconv.FormatInt(ack.GetMessageId(), 10)
		}
		if err := g.summaryOrch.ReportSummaryDMResult(ctx, session.AccessToken, event.Room.RoomID, result); err != nil {
			logging.L.Error("agents-bot: record summary DM result failed",
				append(logging.ErrAttrs(err), "room_id", event.Room.RoomID, "participant_id", participantID)...)
		}
		if sendErr != nil {
			// Delivery is independent per participant: one invalid/unreachable DM
			// must not prevent the remaining attendees from receiving a summary.
			logging.L.Error(
				"agents-bot: send summary DM failed",
				append(logging.ErrAttrs(sendErr), "room_id", event.Room.RoomID, "participant_id", participantID)...,
			)
			continue
		}
		logging.L.Info(
			"agents-bot: summary DM sent",
			"room_id", event.Room.RoomID,
			"participant_id", participantID,
			"channel_id", ack.GetChannelId(),
			"message_id", ack.GetMessageId(),
		)
	}
	return nil
}

// recipientIDs uses the orchestrator room roster as the source of truth.
// External/guest identities cannot form a Mezon DM, and the SFU roster may
// contain this agent itself, so those two cases are excluded.
func (g *Gateway) recipientIDs(participants []orchestratorclient.Participant) []string {
	result := make([]string, 0, len(participants))
	for _, participant := range participants {
		participantID := strings.TrimSpace(participant.Identity)
		if !mezon.IsValidUserID(participantID) || participantID == g.client.ClientID {
			continue
		}
		result = append(result, participantID)
	}
	return result
}

package gateway

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	mezon "github.com/quangledang23/mezon-sdk-go"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/logging"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

type permanentSummaryTaskError struct {
	err error
}

func (e permanentSummaryTaskError) Error() string { return e.err.Error() }
func (e permanentSummaryTaskError) Unwrap() error { return e.err }

func isPermanentSummaryTaskError(err error) bool {
	var perm permanentSummaryTaskError
	if errors.As(err, &perm) {
		return true
	}
	var httpErr *orchestratorclient.HTTPError
	if errors.As(err, &httpErr) {
		return httpErr.StatusCode >= 400 && httpErr.StatusCode < 500 &&
			httpErr.StatusCode != http.StatusRequestTimeout &&
			httpErr.StatusCode != http.StatusTooManyRequests
	}
	return false
}

func (g *Gateway) handleDMSummaryTask(ctx context.Context, task *DMSummaryTask) error {
	location, err := time.LoadLocation(g.cfg.MeetingTimezone)
	if err != nil {
		return permanentSummaryTaskError{err: fmt.Errorf("meeting timezone: %w", err)}
	}
	messageContent := buildSummaryContent(MeetingMessageData{
		Summary:      task.Summary,
		Participants: task.Participants,
		BotUserID:    g.client.ClientID,
		Timezone:     location,
		DetailURL:    strings.TrimRight(g.cfg.MeetingDetailBaseURL, "/") + "/" + task.Summary.RoomID,
	})
	if messageContent == nil {
		return permanentSummaryTaskError{err: fmt.Errorf("completed summary contains no message text")}
	}
	recipients := g.recipientIDs(task.Participants)
	if len(recipients) == 0 {
		logging.L.Warn("agents-bot: completed room has no eligible DM recipients", "room_id", task.RoomID)
		return nil
	}

	claimedRecipients, err := g.summaryOrch.ClaimSummaryDMs(ctx, task.RoomID, recipients)
	if err != nil {
		return fmt.Errorf("claim summary DM recipients: %w", err)
	}

	failedCount := 0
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
		reportCtx, reportCancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		if err := g.summaryOrch.ReportSummaryDMResult(reportCtx, task.RoomID, result); err != nil {
			logging.L.Error("agents-bot: record summary DM result failed",
				append(logging.ErrAttrs(err), "room_id", task.RoomID, "participant_id", participantID)...)
		}
		reportCancel()
		if sendErr != nil {
			failedCount++
			// Delivery is independent per participant: one invalid/unreachable DM
			// must not prevent the remaining attendees from receiving a summary.
			logging.L.Error(
				"agents-bot: send summary DM failed",
				append(logging.ErrAttrs(sendErr), "room_id", task.RoomID, "participant_id", participantID)...,
			)
			continue
		}
		logging.L.Info(
			"agents-bot: summary DM sent",
			"room_id", task.RoomID,
			"participant_id", participantID,
			"channel_id", ack.GetChannelId(),
			"message_id", ack.GetMessageId(),
		)
	}
	if failedCount > 0 {
		return fmt.Errorf("send summary DM failed for %d/%d claimed recipient(s)", failedCount, len(claimedRecipients))
	}
	return nil
}

// recipientIDs uses the room roster in the task as the source of truth.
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

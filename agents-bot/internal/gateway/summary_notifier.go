package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	mezon "github.com/quangledang23/mezon-sdk-go"
	"github.com/redis/go-redis/v9"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/logging"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

type summaryStreamClient interface {
	EnsureGroup(ctx context.Context, stream, group string) error
	ReadGroup(ctx context.Context, stream, group, consumer string, block time.Duration) ([]redis.XMessage, error)
	AutoClaim(ctx context.Context, stream, group, consumer string, minIdle time.Duration, start string) ([]redis.XMessage, string, error)
	Ack(ctx context.Context, stream, group string, ids ...string) error
	Close() error
}

type redisSummaryStream struct {
	client *redis.Client
}

func newRedisSummaryStream(host string, port int, password string, db int) *redisSummaryStream {
	return &redisSummaryStream{
		client: redis.NewClient(&redis.Options{
			Addr:     fmt.Sprintf("%s:%d", host, port),
			Password: password,
			DB:       db,
		}),
	}
}

func (r *redisSummaryStream) EnsureGroup(ctx context.Context, stream, group string) error {
	err := r.client.XGroupCreateMkStream(ctx, stream, group, "$").Err()
	if err != nil && strings.Contains(err.Error(), "BUSYGROUP") {
		return nil
	}
	return err
}

func (r *redisSummaryStream) ReadGroup(
	ctx context.Context,
	stream, group, consumer string,
	block time.Duration,
) ([]redis.XMessage, error) {
	streams, err := r.client.XReadGroup(ctx, &redis.XReadGroupArgs{
		Group:    group,
		Consumer: consumer,
		Streams:  []string{stream, ">"},
		Count:    1,
		Block:    block,
	}).Result()
	if errors.Is(err, redis.Nil) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var messages []redis.XMessage
	for _, s := range streams {
		messages = append(messages, s.Messages...)
	}
	return messages, nil
}

func (r *redisSummaryStream) AutoClaim(
	ctx context.Context,
	stream, group, consumer string,
	minIdle time.Duration,
	start string,
) ([]redis.XMessage, string, error) {
	return r.client.XAutoClaim(ctx, &redis.XAutoClaimArgs{
		Stream:   stream,
		Group:    group,
		Consumer: consumer,
		MinIdle:  minIdle,
		Start:    start,
		Count:    10,
	}).Result()
}

func (r *redisSummaryStream) Ack(ctx context.Context, stream, group string, ids ...string) error {
	return r.client.XAck(ctx, stream, group, ids...).Err()
}

func (r *redisSummaryStream) Close() error {
	return r.client.Close()
}

// DMSummaryTask is the payload published by orchestrator to the summary DM Redis Stream.
type DMSummaryTask struct {
	TaskID       string
	RoomID       string
	RoomName     string
	Summary      *orchestratorclient.RoomSummary
	Participants []orchestratorclient.Participant
}

func parseDMSummaryTask(values map[string]any) (*DMSummaryTask, error) {
	roomID := strings.TrimSpace(stringField(values, "room_id"))
	if roomID == "" {
		return nil, fmt.Errorf("missing room_id")
	}
	roomName := strings.TrimSpace(stringField(values, "room_name"))
	rawSummary := stringField(values, "summary")
	if strings.TrimSpace(rawSummary) == "" {
		return nil, fmt.Errorf("missing summary")
	}
	var summary orchestratorclient.RoomSummary
	if err := json.Unmarshal([]byte(rawSummary), &summary); err != nil {
		return nil, fmt.Errorf("decode summary: %w", err)
	}
	if strings.TrimSpace(summary.RoomID) == "" {
		summary.RoomID = roomID
	}
	if strings.TrimSpace(summary.RoomName) == "" {
		summary.RoomName = roomName
	}

	var participants []orchestratorclient.Participant
	if rawParticipants := strings.TrimSpace(stringField(values, "participants")); rawParticipants != "" {
		if err := json.Unmarshal([]byte(rawParticipants), &participants); err != nil {
			return nil, fmt.Errorf("decode participants: %w", err)
		}
	}

	return &DMSummaryTask{
		TaskID:       strings.TrimSpace(stringField(values, "task_id")),
		RoomID:       roomID,
		RoomName:     roomName,
		Summary:      &summary,
		Participants: participants,
	}, nil
}

func stringField(values map[string]any, key string) string {
	raw, ok := values[key]
	if !ok || raw == nil {
		return ""
	}
	switch v := raw.(type) {
	case string:
		return v
	case []byte:
		return string(v)
	default:
		return fmt.Sprint(v)
	}
}

// runSummaryNotifier consumes DMSummaryTask entries from the shared Redis Stream
// using a consumer group. Tasks remain un-acked in the PEL on failure and are
// reclaimed via XAUTOCLAIM after SummaryDMClaimIdle.
func (g *Gateway) runSummaryNotifier(ctx context.Context) {
	if g.summaryStream == nil {
		logging.L.Error("agents-bot: summary DM Redis stream client not initialized")
		return
	}

	stream := g.cfg.SummaryDMStreamKey
	group := g.cfg.SummaryDMConsumerGroup
	consumer := g.cfg.SummaryDMConsumerName
	blockTimeout := g.cfg.SummaryDMBlockTimeout
	claimIdle := g.cfg.SummaryDMClaimIdle
	if blockTimeout <= 0 {
		blockTimeout = 5 * time.Second
	}
	if claimIdle <= 0 {
		claimIdle = 60 * time.Second
	}

	backoff := time.Second
	groupReady := false
	lastClaimCheck := time.Time{}

	for ctx.Err() == nil {
		if !groupReady {
			if err := g.summaryStream.EnsureGroup(ctx, stream, group); err != nil {
				if ctx.Err() != nil {
					return
				}
				logging.L.Warn(
					"agents-bot: ensure summary DM Redis consumer group failed",
					append(logging.ErrAttrs(err), "stream", stream, "group", group, "retry_in", backoff)...,
				)
				if !sleepWithContext(ctx, backoff) {
					return
				}
				backoff = nextBackoff(backoff, 30*time.Second)
				continue
			}
			groupReady = true
			backoff = time.Second
			logging.L.Info(
				"agents-bot: subscribed to summary DM Redis stream",
				"stream", stream,
				"group", group,
				"consumer", consumer,
			)
		}

		// Reclaim un-acked pending tasks (failed deliveries or crashed bots).
		if time.Since(lastClaimCheck) >= claimIdle/2 {
			lastClaimCheck = time.Now()
			g.reclaimPendingSummaryTasks(ctx, stream, group, consumer, claimIdle)
		}

		messages, err := g.summaryStream.ReadGroup(ctx, stream, group, consumer, blockTimeout)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			if strings.Contains(err.Error(), "NOGROUP") {
				groupReady = false
				continue
			}
			logging.L.Warn(
				"agents-bot: read summary DM Redis stream failed",
				append(logging.ErrAttrs(err), "stream", stream, "retry_in", backoff)...,
			)
			if !sleepWithContext(ctx, backoff) {
				return
			}
			backoff = nextBackoff(backoff, 30*time.Second)
			continue
		}
		backoff = time.Second

		for _, msg := range messages {
			g.processSummaryStreamMessage(ctx, stream, group, msg)
		}
	}
}

func (g *Gateway) reclaimPendingSummaryTasks(
	ctx context.Context,
	stream, group, consumer string,
	minIdle time.Duration,
) {
	start := "0-0"
	for ctx.Err() == nil {
		messages, nextStart, err := g.summaryStream.AutoClaim(ctx, stream, group, consumer, minIdle, start)
		if err != nil {
			if ctx.Err() == nil {
				logging.L.Warn(
					"agents-bot: reclaim pending summary DM tasks failed",
					append(logging.ErrAttrs(err), "stream", stream, "group", group)...,
				)
			}
			return
		}
		for _, msg := range messages {
			g.processSummaryStreamMessage(ctx, stream, group, msg)
		}
		if len(messages) == 0 || nextStart == "" || nextStart == "0-0" {
			return
		}
		start = nextStart
	}
}

func (g *Gateway) processSummaryStreamMessage(ctx context.Context, stream, group string, msg redis.XMessage) {
	task, err := parseDMSummaryTask(msg.Values)
	if err != nil {
		logging.L.Error(
			"agents-bot: invalid summary DM task payload; acknowledging to drop",
			append(logging.ErrAttrs(err), "message_id", msg.ID)...,
		)
		if ackErr := g.summaryStream.Ack(ctx, stream, group, msg.ID); ackErr != nil {
			logging.L.Error(
				"agents-bot: ack invalid summary DM task failed",
				append(logging.ErrAttrs(ackErr), "message_id", msg.ID)...,
			)
		}
		return
	}

	if err := g.handleDMSummaryTask(ctx, task); err != nil {
		// Leave un-acked in the Redis PEL so XAUTOCLAIM retries it after SummaryDMClaimIdle.
		logging.L.Error(
			"agents-bot: process summary DM task failed; leaving un-acked in Redis PEL for retry",
			append(logging.ErrAttrs(err), "message_id", msg.ID, "task_id", task.TaskID, "room_id", task.RoomID)...,
		)
		return
	}

	ackCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	if err := g.summaryStream.Ack(ackCtx, stream, group, msg.ID); err != nil {
		logging.L.Error(
			"agents-bot: ack summary DM task failed",
			append(logging.ErrAttrs(err), "message_id", msg.ID, "task_id", task.TaskID, "room_id", task.RoomID)...,
		)
	}
}

func (g *Gateway) handleDMSummaryTask(ctx context.Context, task *DMSummaryTask) error {
	location, err := time.LoadLocation(g.cfg.MeetingTimezone)
	if err != nil {
		return fmt.Errorf("meeting timezone: %w", err)
	}
	messageContent := buildSummaryContent(MeetingMessageData{
		Summary:      task.Summary,
		Participants: task.Participants,
		BotUserID:    g.client.ClientID,
		Timezone:     location,
		DetailURL:    strings.TrimRight(g.cfg.MeetingDetailBaseURL, "/") + "/" + task.Summary.RoomID,
	})
	if messageContent == nil {
		return fmt.Errorf("completed summary contains no message text")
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

func sleepWithContext(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

func nextBackoff(current, max time.Duration) time.Duration {
	next := current * 2
	if next > max {
		return max
	}
	return next
}

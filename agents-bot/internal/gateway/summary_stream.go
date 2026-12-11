package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/logging"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

const (
	defaultSummaryDMBlockTimeout  = 5 * time.Second
	defaultSummaryDMClaimIdle     = 60 * time.Second
	defaultSummaryDMMaxDeliveries = 5
	summaryDMDLQMaxLen            = 10000
)

type summaryStreamClient interface {
	EnsureGroup(ctx context.Context, stream, group string) error
	ReadGroup(ctx context.Context, stream, group, consumer string, block time.Duration) ([]redis.XMessage, error)
	AutoClaim(ctx context.Context, stream, group, consumer string, minIdle time.Duration, start string) ([]redis.XMessage, string, error)
	DeliveryCount(ctx context.Context, stream, group, id string) (int64, error)
	MoveToDLQ(ctx context.Context, dlqStream string, values map[string]any) error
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

func (r *redisSummaryStream) DeliveryCount(ctx context.Context, stream, group, id string) (int64, error) {
	entries, err := r.client.XPendingExt(ctx, &redis.XPendingExtArgs{
		Stream: stream,
		Group:  group,
		Start:  id,
		End:    id,
		Count:  1,
	}).Result()
	if err != nil {
		return 0, err
	}
	if len(entries) == 0 {
		return 0, nil
	}
	return entries[0].RetryCount, nil
}

func (r *redisSummaryStream) MoveToDLQ(ctx context.Context, dlqStream string, values map[string]any) error {
	return r.client.XAdd(ctx, &redis.XAddArgs{
		Stream: dlqStream,
		MaxLen: summaryDMDLQMaxLen,
		Approx: true,
		Values: values,
	}).Err()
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

// runSummaryStreamConsumer consumes DMSummaryTask entries from the shared Redis Stream
// using a consumer group. Retryable failures stay un-acked in the PEL for
// XAUTOCLAIM up to SummaryDMMaxDeliveries, then move to <stream>:dlq.
func (g *Gateway) runSummaryStreamConsumer(ctx context.Context) {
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
		blockTimeout = defaultSummaryDMBlockTimeout
	}
	if claimIdle <= 0 {
		claimIdle = defaultSummaryDMClaimIdle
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
		g.ackSummaryMessage(ctx, stream, group, msg.ID, "", "")
		return
	}

	err = g.handleDMSummaryTask(ctx, task)
	if err == nil {
		g.ackSummaryMessage(ctx, stream, group, msg.ID, task.TaskID, task.RoomID)
		return
	}

	if isPermanentSummaryTaskError(err) {
		logging.L.Error(
			"agents-bot: permanent summary DM task error; acknowledging to drop",
			append(logging.ErrAttrs(err), "message_id", msg.ID, "task_id", task.TaskID, "room_id", task.RoomID)...,
		)
		g.ackSummaryMessage(ctx, stream, group, msg.ID, task.TaskID, task.RoomID)
		return
	}

	maxDeliveries := g.cfg.SummaryDMMaxDeliveries
	if maxDeliveries <= 0 {
		maxDeliveries = defaultSummaryDMMaxDeliveries
	}
	delivered, countErr := g.summaryStream.DeliveryCount(ctx, stream, group, msg.ID)
	if countErr != nil {
		logging.L.Warn(
			"agents-bot: failed to read XPENDING delivery count; leaving un-acked for retry",
			append(logging.ErrAttrs(countErr), "message_id", msg.ID, "task_id", task.TaskID, "room_id", task.RoomID)...,
		)
		return
	}

	if delivered >= int64(maxDeliveries) {
		dlqStream := stream + ":dlq"
		dlqValues := buildDLQPayload(msg, delivered, err)
		dlqCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		dlqErr := g.summaryStream.MoveToDLQ(dlqCtx, dlqStream, dlqValues)
		cancel()
		if dlqErr != nil {
			logging.L.Error(
				"agents-bot: failed to move summary DM task to DLQ; leaving un-acked in PEL",
				append(logging.ErrAttrs(dlqErr), "message_id", msg.ID, "task_id", task.TaskID, "room_id", task.RoomID, "dlq_stream", dlqStream)...,
			)
			return
		}
		logging.L.Error(
			"agents-bot: summary DM task exceeded max deliveries; moved to DLQ and acknowledged",
			append(logging.ErrAttrs(err), "message_id", msg.ID, "task_id", task.TaskID, "room_id", task.RoomID, "times_delivered", delivered, "dlq_stream", dlqStream)...,
		)
		g.ackSummaryMessage(ctx, stream, group, msg.ID, task.TaskID, task.RoomID)
		return
	}

	// Leave un-acked in the Redis PEL so XAUTOCLAIM retries it after SummaryDMClaimIdle.
	logging.L.Error(
		"agents-bot: process summary DM task failed; leaving un-acked in Redis PEL for retry",
		append(logging.ErrAttrs(err), "message_id", msg.ID, "task_id", task.TaskID, "room_id", task.RoomID, "times_delivered", delivered, "max_deliveries", maxDeliveries)...,
	)
}

func (g *Gateway) ackSummaryMessage(ctx context.Context, stream, group, msgID, taskID, roomID string) {
	ackCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	if err := g.summaryStream.Ack(ackCtx, stream, group, msgID); err != nil {
		logging.L.Error(
			"agents-bot: ack summary DM task failed",
			append(logging.ErrAttrs(err), "message_id", msgID, "task_id", taskID, "room_id", roomID)...,
		)
	}
}

func buildDLQPayload(msg redis.XMessage, timesDelivered int64, finalErr error) map[string]any {
	payload := make(map[string]any, len(msg.Values)+4)
	for k, v := range msg.Values {
		payload[k] = v
	}
	payload["original_message_id"] = msg.ID
	payload["times_delivered"] = strconv.FormatInt(timesDelivered, 10)
	payload["final_error"] = finalErr.Error()
	payload["dead_letter_at"] = time.Now().UTC().Format(time.RFC3339)
	return payload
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

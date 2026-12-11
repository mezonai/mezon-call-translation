package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/config"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
	mezonapi "github.com/quangledang23/mezon-sdk-go/api"
	"github.com/quangledang23/mezon-sdk-go/rtapi"
	"github.com/redis/go-redis/v9"
	"golang.org/x/time/rate"
	"google.golang.org/protobuf/proto"
)

type dlqEntry struct {
	stream string
	values map[string]any
}

type fakeSummaryStream struct {
	mu            sync.Mutex
	deliveryCount int64
	dlqErr        error
	ackedIDs      []string
	dlqEntries    []dlqEntry
}

func (f *fakeSummaryStream) EnsureGroup(ctx context.Context, stream, group string) error { return nil }
func (f *fakeSummaryStream) ReadGroup(ctx context.Context, stream, group, consumer string, block time.Duration) ([]redis.XMessage, error) {
	return nil, nil
}
func (f *fakeSummaryStream) AutoClaim(ctx context.Context, stream, group, consumer string, minIdle time.Duration, start string) ([]redis.XMessage, string, error) {
	return nil, "0-0", nil
}
func (f *fakeSummaryStream) DeliveryCount(ctx context.Context, stream, group, id string) (int64, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.deliveryCount == 0 {
		return 1, nil
	}
	return f.deliveryCount, nil
}
func (f *fakeSummaryStream) MoveToDLQ(ctx context.Context, dlqStream string, values map[string]any) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.dlqErr != nil {
		return f.dlqErr
	}
	f.dlqEntries = append(f.dlqEntries, dlqEntry{stream: dlqStream, values: values})
	return nil
}
func (f *fakeSummaryStream) Ack(ctx context.Context, stream, group string, ids ...string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.ackedIDs = append(f.ackedIDs, ids...)
	return nil
}
func (f *fakeSummaryStream) Close() error { return nil }

func TestSummaryDeliveryClaimsReportsAndAckPolicy(t *testing.T) {
	for _, tc := range []struct {
		name          string
		summaryText   string
		claimStatus   int
		claimed       []string
		deliveryCount int64
		dlqErr        error
		wantClaims    int
		wantChannels  []int64
		wantResults   []orchestratorclient.SummaryDMResult
		wantAcked     bool
		wantDLQ       bool
	}{
		{
			name:        "empty summary is permanent error and acked without DLQ",
			summaryText: "Key Discussions\nNo context section",
			wantClaims:  0,
			wantAcked:   true,
			wantDLQ:     false,
		},
		{
			name:        "claim 422 is permanent error and acked without DLQ",
			claimStatus: http.StatusUnprocessableEntity,
			wantClaims:  1,
			wantAcked:   true,
			wantDLQ:     false,
		},
		{
			name:        "claim 429 is retryable and stays un-acked below max deliveries",
			claimStatus: http.StatusTooManyRequests,
			wantClaims:  1,
			wantAcked:   false,
			wantDLQ:     false,
		},
		{
			name:        "claim 408 is retryable and stays un-acked below max deliveries",
			claimStatus: http.StatusRequestTimeout,
			wantClaims:  1,
			wantAcked:   false,
			wantDLQ:     false,
		},
		{
			name:        "claim 503 prevents sending and keeps message un-acked",
			claimStatus: http.StatusServiceUnavailable,
			wantClaims:  1,
			wantAcked:   false,
			wantDLQ:     false,
		},
		{
			name:       "already claimed recipients skipped and message acked",
			claimed:    []string{},
			wantClaims: 1,
			wantAcked:  true,
			wantDLQ:    false,
		},
		{
			name:         "partial failure reports results and keeps message un-acked for retry",
			claimed:      []string{"456", "123"},
			wantClaims:   1,
			wantChannels: []int64{456, 123},
			wantResults: []orchestratorclient.SummaryDMResult{
				{RecipientID: "456", Status: "failed", Error: "send system message: HTTP 500"},
				{RecipientID: "123", Status: "sent", ChannelID: "321", MessageID: "888"},
			},
			wantAcked: false,
			wantDLQ:   false,
		},
		{
			name:          "retryable failure at max deliveries moves to DLQ and acks",
			claimed:       []string{"456"},
			deliveryCount: 5,
			wantClaims:    1,
			wantChannels:  []int64{456},
			wantResults: []orchestratorclient.SummaryDMResult{
				{RecipientID: "456", Status: "failed", Error: "send system message: HTTP 500"},
			},
			wantAcked: true,
			wantDLQ:   true,
		},
		{
			name:          "DLQ write failure leaves message un-acked in PEL",
			claimStatus:   http.StatusServiceUnavailable,
			deliveryCount: 5,
			dlqErr:        errors.New("redis down"),
			wantClaims:    1,
			wantAcked:     false,
			wantDLQ:       false,
		},
		{
			name:         "all claimed recipients succeed and message is acked",
			claimed:      []string{"123"},
			wantClaims:   1,
			wantChannels: []int64{123},
			wantResults: []orchestratorclient.SummaryDMResult{
				{RecipientID: "123", Status: "sent", ChannelID: "321", MessageID: "888"},
			},
			wantAcked: true,
			wantDLQ:   false,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var claimCalls int
			var sentChannels []int64
			var results []orchestratorclient.SummaryDMResult
			mux := http.NewServeMux()
			mux.HandleFunc("POST /api/v2/rooms/room-1/summary-dm/claim", func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				claimCalls++
				mu.Unlock()
				if got := r.Header.Get("Authorization"); got != "Bearer internal-api-key" {
					t.Errorf("claim Authorization = %q, want Bearer internal-api-key", got)
				}
				var body struct {
					RecipientIDs []string `json:"recipient_ids"`
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || !reflect.DeepEqual(body.RecipientIDs, []string{"123", "456", "789"}) {
					t.Errorf("claim body=%+v err=%v", body, err)
				}
				if tc.claimStatus != 0 {
					w.WriteHeader(tc.claimStatus)
					return
				}
				_ = json.NewEncoder(w).Encode(map[string]any{"recipient_ids": tc.claimed})
			})
			mux.HandleFunc("POST /api/v2/rooms/room-1/summary-dm/result", func(w http.ResponseWriter, r *http.Request) {
				if got := r.Header.Get("Authorization"); got != "Bearer internal-api-key" {
					t.Errorf("result Authorization = %q, want Bearer internal-api-key", got)
				}
				var result orchestratorclient.SummaryDMResult
				if err := json.NewDecoder(r.Body).Decode(&result); err != nil {
					t.Error(err)
				}
				mu.Lock()
				results = append(results, result)
				mu.Unlock()
				_, _ = io.WriteString(w, `{"status":"ok"}`)
			})
			mux.HandleFunc("POST /v2/apps/authenticate/token", func(w http.ResponseWriter, r *http.Request) {
				body, _ := proto.Marshal(&mezonapi.Session{Token: testMezonToken(), UserId: 999})
				_, _ = w.Write(body)
			})
			mux.HandleFunc("POST /mezon.api.Mezon/SendSystemMessage", func(w http.ResponseWriter, r *http.Request) {
				raw, err := io.ReadAll(r.Body)
				if err != nil {
					t.Error(err)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				message := &rtapi.ChannelMessageSend{}
				if err := proto.Unmarshal(raw, message); err != nil {
					t.Error(err)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				mu.Lock()
				sentChannels = append(sentChannels, message.ChannelId)
				mu.Unlock()
				if message.ChannelId == 456 {
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				body, _ := proto.Marshal(&rtapi.ChannelMessageAck{ChannelId: 321, MessageId: 888})
				_, _ = w.Write(body)
			})
			server := httptest.NewServer(mux)
			defer server.Close()

			stream := &fakeSummaryStream{deliveryCount: tc.deliveryCount, dlqErr: tc.dlqErr}
			g := &Gateway{
				client: testMezonClient(t, server.URL),
				cfg: config.Config{
					MeetingTimezone:        "UTC",
					MeetingDetailBaseURL:   "https://example.com/room",
					MezonSystemAPIURL:      server.URL,
					SummaryDMMaxDeliveries: 5,
				},
				summaryOrch:      orchestratorclient.New(server.URL, "internal-api-key"),
				summaryStream:    stream,
				systemHTTP:       server.Client(),
				summaryDMLimiter: rate.NewLimiter(100, 1),
				dmChannels: map[string]summaryDMChannel{
					"123": {ChannelID: 123},
					"456": {ChannelID: 456},
					"789": {ChannelID: 789},
				},
			}
			g.client.ClientID = "999"

			summaryText := tc.summaryText
			if summaryText == "" {
				summaryText = "Context\nMeeting content"
			}
			summaryJSON, _ := json.Marshal(map[string]any{
				"room_id":      "room-1",
				"summary_data": map[string]any{"summary": summaryText},
			})
			msg := redis.XMessage{
				ID: "1700000000000-0",
				Values: map[string]any{
					"task_id":      "task-1",
					"room_id":      "room-1",
					"room_name":    "daily",
					"summary":      string(summaryJSON),
					"participants": `[{"identity":"123","name":"Alice"},{"identity":"456","name":"Bob"},{"identity":"789","name":"Charlie"}]`,
				},
			}

			g.processSummaryStreamMessage(context.Background(), "summary_dm:stream", "agents-bot-summary-dm", msg)

			mu.Lock()
			defer mu.Unlock()
			if claimCalls != tc.wantClaims {
				t.Errorf("claim calls = %d, want %d", claimCalls, tc.wantClaims)
			}
			if !reflect.DeepEqual(sentChannels, tc.wantChannels) {
				t.Errorf("DM channel IDs = %v, want %v", sentChannels, tc.wantChannels)
			}
			if !reflect.DeepEqual(results, tc.wantResults) {
				t.Errorf("reported results = %+v, want %+v", results, tc.wantResults)
			}
			wantAcked := []string(nil)
			if tc.wantAcked {
				wantAcked = []string{"1700000000000-0"}
			}
			if !reflect.DeepEqual(stream.ackedIDs, wantAcked) {
				t.Errorf("acked IDs = %v, want %v", stream.ackedIDs, wantAcked)
			}
			if tc.wantDLQ {
				if len(stream.dlqEntries) != 1 {
					t.Fatalf("dlq entries = %d, want 1", len(stream.dlqEntries))
				}
				entry := stream.dlqEntries[0]
				if entry.stream != "summary_dm:stream:dlq" {
					t.Errorf("dlq stream = %q, want summary_dm:stream:dlq", entry.stream)
				}
				if entry.values["original_message_id"] != "1700000000000-0" || entry.values["times_delivered"] != "5" {
					t.Errorf("unexpected dlq metadata: %+v", entry.values)
				}
				if entry.values["final_error"] == "" || entry.values["dead_letter_at"] == "" {
					t.Errorf("missing dlq error/timestamp: %+v", entry.values)
				}
			} else if len(stream.dlqEntries) != 0 {
				t.Errorf("unexpected dlq entries: %+v", stream.dlqEntries)
			}
		})
	}
}

func TestParseDMSummaryTaskAndInvalidMessageAck(t *testing.T) {
	if _, err := parseDMSummaryTask(map[string]any{"summary": "{}"}); err == nil {
		t.Fatal("expected error for missing room_id")
	}
	if _, err := parseDMSummaryTask(map[string]any{"room_id": "room-1", "summary": "not-json"}); err == nil {
		t.Fatal("expected error for invalid summary JSON")
	}

	stream := &fakeSummaryStream{}
	g := &Gateway{summaryStream: stream}
	g.processSummaryStreamMessage(context.Background(), "summary_dm:stream", "agents-bot-summary-dm", redis.XMessage{
		ID:     "bad-1",
		Values: map[string]any{"room_id": ""},
	})
	if !reflect.DeepEqual(stream.ackedIDs, []string{"bad-1"}) {
		t.Fatalf("invalid message was not acked: %v", stream.ackedIDs)
	}
	if len(stream.dlqEntries) != 0 {
		t.Fatalf("invalid message should not be pushed to DLQ: %+v", stream.dlqEntries)
	}
}

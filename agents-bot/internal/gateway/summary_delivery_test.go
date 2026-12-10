package gateway

import (
	"context"
	"encoding/json"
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

type fakeSummaryStream struct {
	mu       sync.Mutex
	ackedIDs []string
}

func (f *fakeSummaryStream) EnsureGroup(ctx context.Context, stream, group string) error { return nil }
func (f *fakeSummaryStream) ReadGroup(ctx context.Context, stream, group, consumer string, block time.Duration) ([]redis.XMessage, error) {
	return nil, nil
}
func (f *fakeSummaryStream) AutoClaim(ctx context.Context, stream, group, consumer string, minIdle time.Duration, start string) ([]redis.XMessage, string, error) {
	return nil, "0-0", nil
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
		name         string
		claimStatus  int
		claimed      []string
		wantChannels []int64
		wantResults  []orchestratorclient.SummaryDMResult
		wantAcked    bool
	}{
		{
			name:        "claim failure prevents sending and keeps message un-acked",
			claimStatus: http.StatusServiceUnavailable,
			wantAcked:   false,
		},
		{
			name:      "already claimed recipients skipped and message acked",
			claimed:   []string{},
			wantAcked: true,
		},
		{
			name:         "partial failure reports results and keeps message un-acked for retry",
			claimed:      []string{"456", "123"},
			wantChannels: []int64{456, 123},
			wantResults: []orchestratorclient.SummaryDMResult{
				{RecipientID: "456", Status: "failed", Error: "send system message: HTTP 500"},
				{RecipientID: "123", Status: "sent", ChannelID: "321", MessageID: "888"},
			},
			wantAcked: false,
		},
		{
			name:         "all claimed recipients succeed and message is acked",
			claimed:      []string{"123"},
			wantChannels: []int64{123},
			wantResults: []orchestratorclient.SummaryDMResult{
				{RecipientID: "123", Status: "sent", ChannelID: "321", MessageID: "888"},
			},
			wantAcked: true,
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

			stream := &fakeSummaryStream{}
			g := &Gateway{
				client:        testMezonClient(t, server.URL),
				cfg:           config.Config{MeetingTimezone: "UTC", MeetingDetailBaseURL: "https://example.com/room", MezonSystemAPIURL: server.URL},
				summaryOrch:   orchestratorclient.New(server.URL, "internal-api-key"),
				summaryStream: stream,
				systemHTTP:    server.Client(),
				summaryDMLimiter: rate.NewLimiter(100, 1),
				dmChannels: map[string]summaryDMChannel{
					"123": {ChannelID: 123},
					"456": {ChannelID: 456},
					"789": {ChannelID: 789},
				},
			}
			g.client.ClientID = "999"

			msg := redis.XMessage{
				ID: "1700000000000-0",
				Values: map[string]any{
					"task_id":      "task-1",
					"room_id":      "room-1",
					"room_name":    "daily",
					"summary":      `{"room_id":"room-1","summary_data":{"summary":"Context\nMeeting content"}}`,
					"participants": `[{"identity":"123","name":"Alice"},{"identity":"456","name":"Bob"},{"identity":"789","name":"Charlie"}]`,
				},
			}

			g.processSummaryStreamMessage(context.Background(), "summary_dm:stream", "agents-bot-summary-dm", msg)

			mu.Lock()
			defer mu.Unlock()
			if claimCalls != 1 {
				t.Errorf("claim calls = %d, want 1", claimCalls)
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
}

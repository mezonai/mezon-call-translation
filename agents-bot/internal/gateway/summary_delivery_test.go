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

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/config"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
	mezonapi "github.com/quangledang23/mezon-sdk-go/api"
	"github.com/quangledang23/mezon-sdk-go/rtapi"
	"golang.org/x/time/rate"
	"google.golang.org/protobuf/proto"
)

func TestSummaryDeliveryClaimsAndReports(t *testing.T) {
	for _, tc := range []struct {
		name         string
		claimStatus  int
		claimed      []string
		wantChannels []int64
		wantResults  []orchestratorclient.SummaryDMResult
	}{
		{name: "claim failure prevents sending", claimStatus: http.StatusServiceUnavailable},
		{name: "already claimed recipients skipped", claimed: []string{}},
		{
			name:         "only claimed recipients sent and results reported",
			claimed:      []string{"456", "123"},
			wantChannels: []int64{456, 123},
			wantResults: []orchestratorclient.SummaryDMResult{
				{RecipientID: "456", Status: "failed", Error: "send system message: HTTP 500"},
				{RecipientID: "123", Status: "sent", ChannelID: "321", MessageID: "888"},
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var claimCalls int
			var sentChannels []int64
			var results []orchestratorclient.SummaryDMResult
			mux := http.NewServeMux()
			mux.HandleFunc("GET /api/v2/summary/room/id/room-1", func(w http.ResponseWriter, r *http.Request) {
				if got := r.Header.Get("Authorization"); got != "Bearer orch-token" {
					t.Errorf("summary Authorization = %q, want Bearer orch-token", got)
				}
				_, _ = io.WriteString(w, `{"data":{"room_id":"room-1","summary_data":{"summary":"Context\nMeeting content"}}}`)
			})
			mux.HandleFunc("GET /api/v2/rooms/participant/room-1", func(w http.ResponseWriter, r *http.Request) {
				if got := r.Header.Get("Authorization"); got != "Bearer orch-token" {
					t.Errorf("participants Authorization = %q, want Bearer orch-token", got)
				}
				_, _ = io.WriteString(w, `{"participants":[{"identity":"123"},{"identity":"456"},{"identity":"789"}]}`)
			})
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
			g := &Gateway{
				client:      testMezonClient(t, server.URL),
				cfg:         config.Config{MeetingTimezone: "UTC", MeetingDetailBaseURL: "https://example.com/room", MezonSystemAPIURL: server.URL},
				summaryOrch: orchestratorclient.New(server.URL, "internal-api-key"), systemHTTP: server.Client(),
				summaryDMLimiter: rate.NewLimiter(100, 1),
				dmChannels: map[string]summaryDMChannel{
					"123": {ChannelID: 123},
					"456": {ChannelID: 456},
					"789": {ChannelID: 789},
				},
			}
			g.client.ClientID = "999"
			event := orchestratorclient.MetadataEvent{}
			event.Room.RoomID = "room-1"
			err := g.handleRoomSummaryDone(context.Background(), &orchestratorclient.BotSession{AccessToken: "orch-token"}, event)
			if (err != nil) != (tc.claimStatus != 0) {
				t.Fatalf("unexpected handler error: %v", err)
			}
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
		})
	}
}

package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

func TestFetchSummaryRecovery(t *testing.T) {
	for _, tc := range []struct {
		name, stage                                     string
		refreshStatus, readStatus                       int
		alwaysReject, missingRefresh                    bool
		wantSummary, wantRoster, wantRefresh, wantLogin int
		wantError                                       bool
	}{
		{name: "summary refresh", stage: "summary", wantSummary: 2, wantRoster: 1, wantRefresh: 1},
		{name: "participant refresh keeps summary", stage: "participants", wantSummary: 1, wantRoster: 2, wantRefresh: 1},
		{name: "refresh 401 falls back to login", stage: "summary", refreshStatus: 401, wantSummary: 2, wantRoster: 1, wantRefresh: 1, wantLogin: 1},
		{name: "missing refresh uses login", stage: "summary", missingRefresh: true, wantSummary: 2, wantRoster: 1, wantLogin: 1},
		{name: "refresh 503 retains data", stage: "participants", refreshStatus: 503, wantSummary: 1, wantRoster: 2, wantRefresh: 2},
		{name: "403 stops immediately", stage: "summary", readStatus: 403, wantSummary: 1, wantError: true},
		{name: "refresh 403 does not login", stage: "summary", refreshStatus: 403, wantSummary: 1, wantRefresh: 1, wantError: true},
		{name: "exhausted after three reads", stage: "summary", alwaysReject: true, wantSummary: 3, wantRefresh: 2, wantError: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			summaries, rosters, refreshes, logins := 0, 0, 0, 0
			refreshToken := "refresh-0"
			mux := http.NewServeMux()
			mux.HandleFunc("POST /api/v2/auth/refresh", func(w http.ResponseWriter, r *http.Request) {
				refreshes++
				var body struct {
					Token string `json:"refresh_token"`
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Token != refreshToken {
					t.Errorf("wrong refresh token: %+v err=%v", body, err)
				}
				if tc.refreshStatus != 0 && refreshes == 1 {
					w.WriteHeader(tc.refreshStatus)
					return
				}
				refreshToken = fmt.Sprintf("refresh-%d", refreshes)
				_ = json.NewEncoder(w).Encode(orchestratorclient.BotSession{AccessToken: "renewed", RefreshToken: refreshToken})
			})
			mux.HandleFunc("POST /api/v2/auth/mezon/bot/login", func(w http.ResponseWriter, r *http.Request) {
				logins++
				_ = json.NewEncoder(w).Encode(orchestratorclient.BotSession{AccessToken: "renewed", RefreshToken: "login-refresh"})
			})
			reject := func(w http.ResponseWriter, r *http.Request, stage string) bool {
				if tc.stage == stage && (tc.alwaysReject || r.Header.Get("Authorization") == "Bearer expired") {
					status := tc.readStatus
					if status == 0 {
						status = 401
					}
					w.WriteHeader(status)
					return true
				}
				return false
			}
			mux.HandleFunc("GET /api/v2/summary/room/id/room-1", func(w http.ResponseWriter, r *http.Request) {
				summaries++
				if reject(w, r, "summary") {
					return
				}
				fmt.Fprint(w, `{"data":{"room_id":"room-1","summary_data":{"summary":"Done"}}}`)
			})
			mux.HandleFunc("GET /api/v2/rooms/participant/room-1", func(w http.ResponseWriter, r *http.Request) {
				rosters++
				if reject(w, r, "participants") {
					return
				}
				fmt.Fprint(w, `{"participants":[]}`)
			})
			server := httptest.NewServer(mux)
			defer server.Close()
			g := &Gateway{summaryOrch: orchestratorclient.New(server.URL, "")}
			session := &orchestratorclient.BotSession{AccessToken: "expired", RefreshToken: "refresh-0"}
			if tc.missingRefresh {
				session.RefreshToken = ""
			}
			summary, _, err := g.fetchSummaryData(context.Background(), session, "room-1", time.Millisecond)
			if (err != nil) != tc.wantError {
				t.Fatalf("err=%v", err)
			}
			if !tc.wantError && (summary == nil || summary.RoomID != "room-1" || session.RefreshToken == "refresh-0") {
				t.Fatal("event data or rotated tokens lost")
			}
			if summaries != tc.wantSummary || rosters != tc.wantRoster || refreshes != tc.wantRefresh || logins != tc.wantLogin {
				t.Fatalf("summary=%d roster=%d refresh=%d login=%d", summaries, rosters, refreshes, logins)
			}
		})
	}
}

func TestFetchSummaryCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(503); cancel() }))
	defer server.Close()
	g := &Gateway{summaryOrch: orchestratorclient.New(server.URL, "")}
	_, _, err := g.fetchSummaryData(ctx, &orchestratorclient.BotSession{AccessToken: "token"}, "room-1", time.Hour)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("err=%v", err)
	}
}

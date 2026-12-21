package orchestratorclient

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"
)

func TestSummaryDMClaimAndResult(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/v2/rooms/room-1/summary-dm/claim", func(w http.ResponseWriter, r *http.Request) {
		if got := r.Header.Get("Authorization"); got != "Bearer internal-key" {
			t.Fatalf("authorization = %q", got)
		}
		var body struct {
			RecipientIDs []string `json:"recipient_ids"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(body.RecipientIDs, []string{"123", "456"}) {
			t.Fatalf("recipient_ids = %v", body.RecipientIDs)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"recipient_ids": []string{"123"}})
	})
	mux.HandleFunc("POST /api/v2/rooms/room-1/summary-dm/result", func(w http.ResponseWriter, r *http.Request) {
		if got := r.Header.Get("Authorization"); got != "Bearer internal-key" {
			t.Fatalf("authorization = %q", got)
		}
		var body SummaryDMResult
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if body.RecipientID != "123" || body.Status != "sent" || body.ChannelID != "10" || body.MessageID != "20" {
			t.Fatalf("unexpected result body: %+v", body)
		}
		_ = json.NewEncoder(w).Encode(map[string]string{"status": "ok"})
	})

	server := httptest.NewServer(mux)
	defer server.Close()
	client := New(server.URL, "internal-key")

	claimed, err := client.ClaimSummaryDMs(context.Background(), "room-1", []string{"123", "456"})
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(claimed, []string{"123"}) {
		t.Fatalf("claimed = %v", claimed)
	}

	err = client.ReportSummaryDMResult(context.Background(), "room-1", SummaryDMResult{
		RecipientID: "123",
		Status:      "sent",
		ChannelID:   "10",
		MessageID:   "20",
	})
	if err != nil {
		t.Fatal(err)
	}
}

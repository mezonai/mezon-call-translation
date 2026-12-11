// Package orchestratorclient is the agents-bot's HTTP client for forwarding
// chat messages and tracking summary DM deliveries with the orchestrator.
package orchestratorclient

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"time"
)

type HTTPError struct {
	Path       string
	StatusCode int
}

func (e *HTTPError) Error() string {
	return fmt.Sprintf("orchestratorclient: %s HTTP %d", e.Path, e.StatusCode)
}

type Client struct {
	baseURL string
	apiKey  string
	http    *http.Client
}

func New(baseURL, apiKey string) *Client {
	return &Client{
		baseURL: strings.TrimRight(baseURL, "/"),
		apiKey:  apiKey,
		http:    &http.Client{Timeout: 5 * time.Second},
	}
}

type MeetingSummary struct {
	Summary     string              `json:"summary"`
	ActionItems map[string][]string `json:"action_items"`
	Detail      []string            `json:"detail"`
}

type RoomSummary struct {
	RoomID          string           `json:"room_id"`
	RoomName        string           `json:"room_name"`
	SummaryData     MeetingSummary   `json:"summary_data"`
	CreatedAt       string           `json:"created_at"`
	FinalizedAt     string           `json:"finalized_at"`
	SpeechDurations []SpeechDuration `json:"speech_durations"`
}

type SpeechDuration struct {
	ParticipantIdentity string  `json:"participant_identity"`
	DurationSeconds     float64 `json:"duration"`
}

type Participant struct {
	Identity string `json:"identity"`
	Name     string `json:"name"`
	State    string `json:"state"`
	JoinedAt int64  `json:"joined_at"`
}

// PushChatExternal forwards a meeting room chat message to orchestrator,
// which broadcasts it to all connected SSE consumers.
// POST /api/v2/agent_push_chat_external
func (c *Client) PushChatExternal(ctx context.Context, roomName, roomID, participantIdentity, message, timeStr string) error {
	payload := map[string]string{
		"room_name":            roomName,
		"room_id":              roomID,
		"participant_identity": participantIdentity,
		"message":              message,
	}
	if timeStr != "" {
		payload["time"] = timeStr
	}

	body, err := json.Marshal(payload)
	if err != nil {
		return fmt.Errorf("orchestratorclient: encode push_chat_external: %w", err)
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/api/v2/agent_push_chat_external", strings.NewReader(string(body)))
	if err != nil {
		return fmt.Errorf("orchestratorclient: build push_chat_external request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")
	if c.apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+c.apiKey)
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("orchestratorclient: push_chat_external: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("orchestratorclient: push_chat_external: HTTP %d", resp.StatusCode)
	}
	return nil
}

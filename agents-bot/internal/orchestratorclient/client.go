// Package orchestratorclient is the agents-bot's HTTP client for forwarding
// chat messages to the orchestrator's SSE broadcast endpoint.
package orchestratorclient

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"
)

var ErrUnauthorized = errors.New("orchestratorclient: unauthorized")
var ErrForbidden = errors.New("orchestratorclient: forbidden")

type HTTPError struct {
	Path       string
	StatusCode int
}

func (e *HTTPError) Error() string {
	return fmt.Sprintf("orchestratorclient: %s HTTP %d", e.Path, e.StatusCode)
}

func (e *HTTPError) Is(target error) bool {
	return (target == ErrUnauthorized && e.StatusCode == http.StatusUnauthorized) ||
		(target == ErrForbidden && e.StatusCode == http.StatusForbidden)
}

// Retryable reports temporary read/recovery failures, not permission failures.
func Retryable(err error) bool {
	if errors.Is(err, context.Canceled) {
		return false
	}
	var status *HTTPError
	if errors.As(err, &status) {
		return status.StatusCode == 401 || status.StatusCode == 408 || status.StatusCode == 429 || status.StatusCode >= 500
	}
	var network net.Error
	return errors.As(err, &network)
}

type Client struct {
	baseURL    string
	apiKey     string
	http       *http.Client
	streamHTTP *http.Client
}

func New(baseURL, apiKey string) *Client {
	return &Client{
		baseURL: strings.TrimRight(baseURL, "/"),
		apiKey:  apiKey,
		http:    &http.Client{Timeout: 5 * time.Second},
		// SSE responses intentionally have no overall request timeout. The
		// stream ends through context cancellation or a server disconnect.
		streamHTTP: &http.Client{},
	}
}

type BotSession struct {
	AccessToken  string `json:"access_token"`
	RefreshToken string `json:"refresh_token"`
	ExpiresIn    int    `json:"expires_in"`
}

type MetadataEvent struct {
	EventID   string `json:"event_id"`
	EventType string `json:"event_type"`
	Room      struct {
		RoomID   string `json:"room_id"`
		RoomName string `json:"room_name"`
	} `json:"room"`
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

type summaryDetailResponse struct {
	Status string      `json:"status"`
	Data   RoomSummary `json:"data"`
}

type Participant struct {
	Identity string `json:"identity"`
	Name     string `json:"name"`
	State    string `json:"state"`
	JoinedAt int64  `json:"joined_at"`
}

type participantListResponse struct {
	Status       string        `json:"status"`
	Participants []Participant `json:"participants"`
}

// AuthenticateBot exchanges the configured Mezon bot credentials for an
// orchestrator JWT. The JWT authorizes metadata SSE and room-summary reads;
// it is distinct from the Mezon session token used by SendSystemMessage.
func (c *Client) AuthenticateBot(ctx context.Context, appID, token string) (*BotSession, error) {
	return c.postSession(ctx, "/api/v2/auth/mezon/bot/login", map[string]any{
		"account": map[string]string{
			"appid": appID,
			"token": token,
		},
	})
}

func (c *Client) RefreshSession(ctx context.Context, refreshToken string) (*BotSession, error) {
	return c.postSession(ctx, "/api/v2/auth/refresh", map[string]string{"refresh_token": refreshToken})
}

func (c *Client) postSession(ctx context.Context, path string, payload any) (*BotSession, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, fmt.Errorf("orchestratorclient: encode %s: %w", path, err)
	}

	req, err := http.NewRequestWithContext(
		ctx,
		http.MethodPost,
		c.baseURL+path,
		strings.NewReader(string(body)),
	)
	if err != nil {
		return nil, fmt.Errorf("orchestratorclient: build %s request: %w", path, err)
	}
	req.Header.Set("Content-Type", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("orchestratorclient: %s: %w", path, err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, &HTTPError{Path: path, StatusCode: resp.StatusCode}
	}

	var session BotSession
	if err := json.NewDecoder(resp.Body).Decode(&session); err != nil {
		return nil, fmt.Errorf("orchestratorclient: decode %s: %w", path, err)
	}
	if session.AccessToken == "" || session.RefreshToken == "" {
		return nil, fmt.Errorf("orchestratorclient: %s returned an incomplete token pair", path)
	}
	return &session, nil
}

// StreamMetadata consumes orchestrator metadata SSE until the connection is
// closed, the handler asks to stop, or ctx is cancelled.
func (c *Client) StreamMetadata(
	ctx context.Context,
	accessToken string,
	handler func(MetadataEvent) error,
) error {
	req, err := http.NewRequestWithContext(
		ctx,
		http.MethodGet,
		c.baseURL+"/api/v2/sse/metadata",
		nil,
	)
	if err != nil {
		return fmt.Errorf("orchestratorclient: build metadata SSE request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+accessToken)
	req.Header.Set("Accept", "text/event-stream")

	resp, err := c.streamHTTP.Do(req)
	if err != nil {
		return fmt.Errorf("orchestratorclient: metadata SSE: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return &HTTPError{Path: req.URL.Path, StatusCode: resp.StatusCode}
	}

	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 64*1024), 1024*1024)
	var data strings.Builder

	dispatch := func() error {
		raw := strings.TrimSpace(data.String())
		data.Reset()
		if raw == "" || raw == "ping" {
			return nil
		}

		var event MetadataEvent
		if err := json.Unmarshal([]byte(raw), &event); err != nil {
			return fmt.Errorf("orchestratorclient: decode metadata SSE event: %w", err)
		}
		// The initial SSE `connected` event has no lifecycle event_type.
		if event.EventType == "" {
			return nil
		}
		return handler(event)
	}

	for scanner.Scan() {
		line := scanner.Text()
		if line == "" {
			if err := dispatch(); err != nil {
				return err
			}
			continue
		}
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		if data.Len() > 0 {
			data.WriteByte('\n')
		}
		data.WriteString(strings.TrimSpace(strings.TrimPrefix(line, "data:")))
	}
	if err := scanner.Err(); err != nil {
		return fmt.Errorf("orchestratorclient: read metadata SSE: %w", err)
	}
	if err := dispatch(); err != nil {
		return err
	}
	return fmt.Errorf("orchestratorclient: metadata SSE closed")
}

func (c *Client) GetRoomSummary(ctx context.Context, accessToken, roomID string) (*RoomSummary, error) {
	var result summaryDetailResponse
	if err := c.getJSON(
		ctx,
		accessToken,
		"/api/v2/summary/room/id/"+url.PathEscape(roomID),
		&result,
	); err != nil {
		return nil, fmt.Errorf("orchestratorclient: get room summary: %w", err)
	}
	if result.Data.RoomID == "" {
		return nil, fmt.Errorf("orchestratorclient: summary not found for room %s", roomID)
	}
	return &result.Data, nil
}

func (c *Client) GetRoomParticipants(ctx context.Context, accessToken, roomID string) ([]Participant, error) {
	var result participantListResponse
	if err := c.getJSON(
		ctx,
		accessToken,
		"/api/v2/rooms/participant/"+url.PathEscape(roomID),
		&result,
	); err != nil {
		return nil, fmt.Errorf("orchestratorclient: get room participants: %w", err)
	}
	return result.Participants, nil
}

func (c *Client) getJSON(ctx context.Context, accessToken, path string, result any) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+path, nil)
	if err != nil {
		return fmt.Errorf("build request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+accessToken)
	req.Header.Set("Accept", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return &HTTPError{Path: path, StatusCode: resp.StatusCode}
	}
	if err := json.NewDecoder(resp.Body).Decode(result); err != nil {
		return fmt.Errorf("decode response: %w", err)
	}
	return nil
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

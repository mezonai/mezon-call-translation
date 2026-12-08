package orchestratorclient

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"
)

type SummaryDMResult struct {
	RecipientID string `json:"recipient_id"`
	Status      string `json:"status"`
	ChannelID   string `json:"channel_id,omitempty"`
	MessageID   string `json:"message_id,omitempty"`
	Error       string `json:"error,omitempty"`
}

func (c *Client) ClaimSummaryDMs(ctx context.Context, accessToken, roomID string, recipients []string) ([]string, error) {
	var result struct {
		RecipientIDs []string `json:"recipient_ids"`
	}
	err := c.postSummaryDM(ctx, accessToken, roomID, "claim", struct {
		RecipientIDs []string `json:"recipient_ids"`
	}{recipients}, &result)
	return result.RecipientIDs, err
}

func (c *Client) ReportSummaryDMResult(ctx context.Context, accessToken, roomID string, result SummaryDMResult) error {
	return c.postSummaryDM(ctx, accessToken, roomID, "result", result, nil)
}

func (c *Client) postSummaryDM(ctx context.Context, accessToken, roomID, action string, payload, result any) error {
	path := "/api/v2/rooms/" + url.PathEscape(roomID) + "/summary-dm/" + action
	body, err := json.Marshal(payload)
	if err != nil {
		return fmt.Errorf("orchestratorclient: encode %s: %w", path, err)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+path, strings.NewReader(string(body)))
	if err != nil {
		return fmt.Errorf("orchestratorclient: build %s: %w", path, err)
	}
	req.Header.Set("Authorization", "Bearer "+accessToken)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("orchestratorclient: %s: %w", path, err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return &HTTPError{Path: path, StatusCode: resp.StatusCode}
	}
	if result != nil {
		if err := json.NewDecoder(resp.Body).Decode(result); err != nil {
			return fmt.Errorf("orchestratorclient: decode %s: %w", path, err)
		}
	}
	return nil
}

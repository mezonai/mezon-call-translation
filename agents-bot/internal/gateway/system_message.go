package gateway

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"strings"

	mezon "github.com/quangledang23/mezon-sdk-go"
	"github.com/quangledang23/mezon-sdk-go/rtapi"
	"google.golang.org/protobuf/proto"
)

type summaryDMChannel struct {
	ClanID    int64
	ChannelID int64
}

// summaryDMChannelFor caches nonzero channel IDs until send failure or restart.
func (g *Gateway) summaryDMChannelFor(ctx context.Context, participantID string) (summaryDMChannel, error) {
	// The mutex guards only the map. Holding it during the Mezon calls below
	// would make every other recipient wait for this one.
	g.dmChannelsMu.Lock()
	cached, ok := g.dmChannels[participantID]
	g.dmChannelsMu.Unlock()
	if ok {
		return cached, nil
	}

	if g.client == nil || g.client.ChannelManager() == nil {
		return summaryDMChannel{}, fmt.Errorf("send summary DM: Mezon channel manager is unavailable")
	}
	// CreateDMChannel makes two Mezon requests: CreateChannelDesc and ChannelJoin.
	if err := g.waitMezonRate(ctx, 2); err != nil {
		return summaryDMChannel{}, fmt.Errorf("send summary DM: create DM channel for %s: %w", participantID, err)
	}
	// Two sends to the same participant may both get here. That is rare and
	// harmless: Mezon returns the existing DM channel to the second one.
	channel, err := g.client.ChannelManager().CreateDMChannel(participantID)
	if err != nil {
		return summaryDMChannel{}, fmt.Errorf("send summary DM: create DM channel for %s: %w", participantID, err)
	}
	if channel == nil || channel.ChannelId == 0 {
		return summaryDMChannel{}, fmt.Errorf("send summary DM: no DM channel returned for %s", participantID)
	}
	resolved := summaryDMChannel{ClanID: channel.ClanId, ChannelID: channel.ChannelId}

	g.dmChannelsMu.Lock()
	defer g.dmChannelsMu.Unlock()
	if g.dmChannels == nil {
		g.dmChannels = make(map[string]summaryDMChannel)
	}
	g.dmChannels[participantID] = resolved
	return resolved, nil
}

// waitMezonRate takes one permit per Mezon request from the limiter shared by
// all summary DMs. Burst 1 spaces permits evenly, including across rooms.
func (g *Gateway) waitMezonRate(ctx context.Context, requests int) error {
	if g.summaryDMLimiter == nil {
		return fmt.Errorf("rate limiter is unavailable")
	}
	for range requests {
		if err := g.summaryDMLimiter.Wait(ctx); err != nil {
			return fmt.Errorf("wait for rate limit: %w", err)
		}
	}
	return nil
}

// sendSummaryDM resolves the participant's Mezon DM channel and sends the
// completed meeting summary as a system message.
func (g *Gateway) sendSummaryDM(
	ctx context.Context,
	participantID string,
	messageContent *MeetingContent,
) (*rtapi.ChannelMessageAck, error) {
	if !mezon.IsValidUserID(participantID) {
		return nil, fmt.Errorf("send summary DM: invalid participant ID %q", participantID)
	}
	content, err := encodeMeetingContent(messageContent)
	if err != nil {
		return nil, err
	}
	if g.client == nil {
		return nil, fmt.Errorf("send summary DM: Mezon client is unavailable")
	}

	// Renew an expiring session before taking rate permits. Otherwise parallel
	// sends would pile up behind the renewal and then go out in one burst.
	if _, err := g.mezonSessionToken(); err != nil {
		return nil, fmt.Errorf("send summary DM: obtain Mezon session: %w", err)
	}

	dmChannel, err := g.summaryDMChannelFor(ctx, participantID)
	if err != nil {
		return nil, err
	}

	ack, err := g.sendSystemMessage(ctx, &rtapi.ChannelMessageSend{
		ClanId:    dmChannel.ClanID,
		ChannelId: dmChannel.ChannelID,
		Content:   string(content),
		Mode:      int32(mezon.StreamModeDM),
		IsPublic:  false,
		Code:      0,
	})
	if err != nil {
		g.dmChannelsMu.Lock()
		// A concurrent send may already have resolved a different channel.
		if g.dmChannels[participantID] == dmChannel {
			delete(g.dmChannels, participantID)
		}
		g.dmChannelsMu.Unlock()
	}
	return ack, err
}

// sendSystemMessage is the Go equivalent of the Mezon team's TypeScript
// fetch(Mezon/SendSystemMessage) helper. This API has no socket api_index, so
// it must be called directly over HTTP with protobuf request/response bodies.
func (g *Gateway) sendSystemMessage(
	ctx context.Context,
	message *rtapi.ChannelMessageSend,
) (*rtapi.ChannelMessageAck, error) {
	if message == nil {
		return nil, fmt.Errorf("send system message: message is nil")
	}
	if g.systemHTTP == nil {
		return nil, fmt.Errorf("send system message: HTTP client is unavailable")
	}

	body, err := proto.Marshal(message)
	if err != nil {
		return nil, fmt.Errorf("send system message: encode request: %w", err)
	}

	if err := g.waitMezonRate(ctx, 1); err != nil {
		return nil, fmt.Errorf("send system message: %w", err)
	}

	// This raw HTTP call bypasses SDK request guards. Obtain a valid session
	// immediately before sending rather than using a cached clan token copy.
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	token, err := g.mezonSessionToken()
	if err != nil {
		return nil, fmt.Errorf("send system message: obtain Mezon session: %w", err)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	// Resolve the node after the rate wait and session renewal, so a send
	// that waited goes to the node the SDK moved to in the meantime.
	baseURL, err := g.systemAPIBaseURL()
	if err != nil {
		return nil, fmt.Errorf("send system message: %w", err)
	}
	endpoint := strings.TrimRight(baseURL, "/") + "/mezon.api.Mezon/SendSystemMessage"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, fmt.Errorf("send system message: build request: %w", err)
	}
	req.Header.Set("Content-Type", "application/proto")
	req.Header.Set("Accept", "application/proto")
	req.Header.Set("Authorization", "Bearer "+token)

	// Once sent, let the request finish even if ctx is cancelled, for example
	// at shutdown: Mezon may already have the message, and recording it as
	// failed would send it again on retry. systemHTTP's timeout still bounds it.
	resp, err := g.systemHTTP.Do(req.WithContext(context.WithoutCancel(ctx)))
	if err != nil {
		return nil, fmt.Errorf("send system message: HTTP request: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()

	responseBody, err := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
	if err != nil {
		return nil, fmt.Errorf("send system message: read response: %w", err)
	}
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		return nil, fmt.Errorf("send system message: HTTP %d", resp.StatusCode)
	}

	ack := &rtapi.ChannelMessageAck{}
	if err := proto.Unmarshal(responseBody, ack); err != nil {
		return nil, fmt.Errorf("send system message: decode acknowledgement: %w", err)
	}
	return ack, nil
}

// systemAPIBaseURL returns the base URL for SendSystemMessage: the configured
// MEZON_SYSTEM_API_URL when set, otherwise the node the SDK REST client talks
// to right now. The SDK moves that node when a reconnect fails over to a
// healthy endpoint, so sends follow it instead of a fixed, possibly refused,
// address.
func (g *Gateway) systemAPIBaseURL() (string, error) {
	var api *mezon.MezonApi
	if g.client != nil {
		api = g.client.Api()
	}
	return systemAPIBase(g.cfg.MezonSystemAPIURL, api)
}

func systemAPIBase(configured string, api *mezon.MezonApi) (string, error) {
	if configured = strings.TrimSpace(configured); configured != "" {
		return configured, nil
	}
	if api == nil {
		return "", fmt.Errorf("mezon client is not logged in")
	}
	if current := api.CurrentBasePath(); current != "" {
		return current, nil
	}
	return "", fmt.Errorf("mezon API base URL is unknown")
}

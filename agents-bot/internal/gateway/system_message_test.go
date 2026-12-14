package gateway

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	mezon "github.com/quangledang23/mezon-sdk-go"
	mezonapi "github.com/quangledang23/mezon-sdk-go/api"
	"github.com/quangledang23/mezon-sdk-go/rtapi"
	"golang.org/x/time/rate"
	"google.golang.org/protobuf/proto"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/config"
)

func TestSendSystemMessageProtobufHTTP(t *testing.T) {
	token := testMezonToken()
	authCalls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v2/apps/authenticate/token" {
			authCalls++
			response, _ := proto.Marshal(&mezonapi.Session{Token: token, UserId: 999})
			_, _ = w.Write(response)
			return
		}
		if r.URL.Path != "/mezon.api.Mezon/SendSystemMessage" {
			t.Fatalf("path = %q", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer "+token {
			t.Fatalf("authorization = %q", got)
		}
		body := &rtapi.ChannelMessageSend{}
		raw, err := io.ReadAll(r.Body)
		if err != nil {
			t.Fatal(err)
		}
		if err := proto.Unmarshal(raw, body); err != nil {
			t.Fatal(err)
		}
		if body.ChannelId != 456 || body.Mode != 4 {
			t.Fatalf("message = %+v", body)
		}
		var content MeetingContent
		if err := json.Unmarshal([]byte(body.Content), &content); err != nil || len(content.Embed) != 1 {
			t.Errorf("missing embed in protobuf content: %s err=%v", body.Content, err)
		} else if len(content.Embed[0].Fields) != 2 {
			t.Errorf("unexpected card: %+v", content.Embed[0])
		}
		if len(content.Components) != 1 || len(content.Components[0].Components) != 1 {
			t.Errorf("missing detail button: %s", body.Content)
		} else {
			button := content.Components[0].Components[0]
			if button.Type != 1 || button.Component.Style != 5 ||
				button.Component.Label != "Xem bản ghi chi tiết" ||
				button.Component.URL != "https://mezon.ai/developers/transcript-calls/room-1" {
				t.Errorf("unexpected detail button: %+v", button)
			}
		}

		response, err := proto.Marshal(&rtapi.ChannelMessageAck{ChannelId: 456, MessageId: 789})
		if err != nil {
			t.Fatal(err)
		}
		w.Header().Set("Content-Type", "application/proto")
		_, _ = w.Write(response)
	}))
	defer server.Close()

	g := &Gateway{
		client:           testMezonClient(t, server.URL),
		cfg:              config.Config{MezonSystemAPIURL: server.URL},
		systemHTTP:       server.Client(),
		summaryDMLimiter: rate.NewLimiter(100, 1),
	}
	encodedContent, err := encodeMeetingContent(exampleMeetingContent())
	if err != nil {
		t.Fatal(err)
	}
	ack, err := g.sendSystemMessage(context.Background(), &rtapi.ChannelMessageSend{
		ClanId:    0,
		ChannelId: 456,
		Content:   string(encodedContent),
		Mode:      4,
	})
	if err != nil {
		t.Fatal(err)
	}
	if ack.GetMessageId() != 789 {
		t.Fatalf("message id = %d", ack.GetMessageId())
	}
	if authCalls != 1 || g.client.SessionToken() != token {
		t.Fatal("SDK session was not obtained before HTTP send")
	}
}

func TestSummaryDMChannelUsesCachedIDs(t *testing.T) {
	want := summaryDMChannel{ClanID: 123, ChannelID: 456}
	g := &Gateway{dmChannels: map[string]summaryDMChannel{"participant": want}}
	// A cache hit must succeed without an SDK client or network access.
	for i := 0; i < 2; i++ {
		got, err := g.summaryDMChannelFor(context.Background(), "participant")
		if err != nil || got != want {
			t.Fatalf("channel=%+v err=%v, want %+v", got, err, want)
		}
	}
}

func TestSendSystemMessageHonorsLimiterDeadline(t *testing.T) {
	limiter := rate.NewLimiter(1, 1)
	if !limiter.Allow() {
		t.Fatal("initial permit unavailable")
	}
	g := &Gateway{
		cfg:              config.Config{MezonSystemAPIURL: "http://example.com"},
		systemHTTP:       &http.Client{},
		summaryDMLimiter: limiter,
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	_, err := g.sendSystemMessage(ctx, &rtapi.ChannelMessageSend{ChannelId: 456})
	if err == nil || !strings.Contains(err.Error(), "wait for rate limit") {
		t.Fatalf("expected limiter to stop send before authentication, got %v", err)
	}
}

func TestSummaryDMChannelCacheMiss(t *testing.T) {
	for _, channelID := range []int64{456, 0} {
		t.Run(fmt.Sprint(channelID), func(t *testing.T) {
			calls := 0
			const participantID = "2063918275640692736"
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/v2/apps/authenticate/token":
					body, _ := proto.Marshal(&mezonapi.Session{Token: testMezonToken(), UserId: 999})
					_, _ = w.Write(body)
				case "/mezon.api.Mezon/CreateChannelDesc":
					calls++
					request := &mezonapi.CreateChannelDescRequest{}
					body, _ := io.ReadAll(r.Body)
					if err := proto.Unmarshal(body, request); err != nil || len(request.UserIds) != 1 || request.UserIds[0] != 2063918275640692736 {
						t.Errorf("unexpected channel request: %+v err=%v", request, err)
					}
					response, _ := proto.Marshal(&mezonapi.ChannelDescription{ClanId: 123, ChannelId: channelID})
					_, _ = w.Write(response)
				default:
					// Keep the SDK socket disconnected so channel creation uses HTTP.
					w.WriteHeader(http.StatusServiceUnavailable)
				}
			}))
			defer server.Close()
			client := testMezonClient(t, server.URL)
			client.Transport = mezon.TransportWebSocket
			// Login initializes the channel manager before attempting the socket.
			if err := client.Login(); err == nil || client.ChannelManager() == nil {
				t.Fatalf("expected initialized manager with disconnected socket, got %v", err)
			}
			g := &Gateway{client: client, summaryDMLimiter: rate.NewLimiter(100, 1)}
			for i := 0; i < 2; i++ {
				got, err := g.summaryDMChannelFor(context.Background(), participantID)
				cached, exists := g.dmChannels[participantID]
				if channelID == 0 {
					if err == nil || exists {
						t.Fatalf("zero ID accepted or cached: err=%v exists=%v", err, exists)
					}
				} else if err != nil || !exists || cached != got || got.ChannelID != channelID || got.ClanID != 123 {
					t.Fatalf("cache miss did not store channel: got=%+v cached=%+v err=%v", got, cached, err)
				}
			}
			wantCalls := 1
			if channelID == 0 {
				wantCalls = 2
			}
			if calls != wantCalls {
				t.Fatalf("create calls=%d, want %d", calls, wantCalls)
			}
		})
	}
}

func TestSummaryDMSendResultUpdatesCache(t *testing.T) {
	for _, status := range []int{http.StatusOK, http.StatusInternalServerError} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/v2/apps/authenticate/token":
					body, _ := proto.Marshal(&mezonapi.Session{Token: testMezonToken(), UserId: 999})
					_, _ = w.Write(body)
				case "/mezon.api.Mezon/SendSystemMessage":
					w.WriteHeader(status)
					if status == http.StatusOK {
						body, _ := proto.Marshal(&rtapi.ChannelMessageAck{ChannelId: 456, MessageId: 789})
						_, _ = w.Write(body)
					}
				default:
					t.Errorf("unexpected request: %s", r.URL.Path)
					w.WriteHeader(http.StatusNotFound)
				}
			}))
			defer server.Close()
			const participantID = "2063918275640692736"
			channel := summaryDMChannel{ChannelID: 456}
			g := &Gateway{
				client:           testMezonClient(t, server.URL),
				cfg:              config.Config{MezonSystemAPIURL: server.URL},
				systemHTTP:       server.Client(),
				summaryDMLimiter: rate.NewLimiter(100, 1),
				dmChannels:       map[string]summaryDMChannel{participantID: channel, "other": {ChannelID: 123}},
			}
			_, err := g.sendSummaryDM(context.Background(), participantID, exampleMeetingContent())
			_, cached := g.dmChannels[participantID]
			if status == http.StatusOK {
				if err != nil || !cached {
					t.Fatalf("successful send lost cache: err=%v cached=%v", err, cached)
				}
			} else if err == nil || cached {
				t.Fatalf("failed send retained cache: err=%v cached=%v", err, cached)
			}
			if _, exists := g.dmChannels["other"]; !exists {
				t.Fatal("unrelated participant removed from cache")
			}
		})
	}
}

func testMezonToken() string {
	payload := fmt.Sprintf(`{"exp":%d}`, time.Now().Add(time.Hour).Unix())
	return "header." + base64.RawURLEncoding.EncodeToString([]byte(payload)) + ".signature"
}

func testMezonClient(t *testing.T, endpoint string) *mezon.MezonClient {
	t.Helper()
	u, err := url.Parse(endpoint)
	if err != nil {
		t.Fatal(err)
	}
	ssl := false
	client, err := mezon.NewMezonClient(mezon.ClientConfig{
		BotID: "999", Token: "bot-secret", Host: u.Hostname(), Port: u.Port(), UseSSL: &ssl,
	})
	if err != nil {
		t.Fatal(err)
	}
	return client
}

func TestSessionRenewalFailurePreventsSend(t *testing.T) {
	sends := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v2/apps/authenticate/token" {
			sends++
		}
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer server.Close()
	g := &Gateway{client: testMezonClient(t, server.URL), cfg: config.Config{MezonSystemAPIURL: server.URL}, systemHTTP: server.Client(), summaryDMLimiter: rate.NewLimiter(100, 1)}
	_, err := g.sendSystemMessage(context.Background(), &rtapi.ChannelMessageSend{ChannelId: 456})
	if err == nil || sends != 0 {
		t.Fatalf("err=%v sends=%d", err, sends)
	}
}

func TestMezonSessionTokenReusesValidSDKSession(t *testing.T) {
	authCalls := 0
	token := testMezonToken()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		authCalls++
		body, _ := proto.Marshal(&mezonapi.Session{Token: token, UserId: 999})
		_, _ = w.Write(body)
	}))
	defer server.Close()
	g := &Gateway{client: testMezonClient(t, server.URL)}
	for i := 0; i < 2; i++ {
		got, err := g.mezonSessionToken()
		if err != nil || got != token {
			t.Fatalf("token helper failed: %v", err)
		}
	}
	if authCalls != 1 {
		t.Fatalf("valid session unnecessarily renewed: %d calls", authCalls)
	}
	if _, err := (&Gateway{}).mezonSessionToken(); err == nil {
		t.Fatal("nil client accepted")
	}
}

// With MEZON_SYSTEM_API_URL unset, the base URL is read from the SDK REST
// client at call time, so it follows a failover onto another node.
func TestSystemAPIBase(t *testing.T) {
	api := mezon.NewMezonApi("bot-secret", "https://sock:7350", 0)

	if got, err := systemAPIBase(" http://127.0.0.1:7350 ", api); err != nil || got != "http://127.0.0.1:7350" {
		t.Fatalf("configured URL: got %q, %v", got, err)
	}
	if got, err := systemAPIBase("", api); err != nil || got != "https://sock:7350" {
		t.Fatalf("SDK node: got %q, %v", got, err)
	}

	// What the SDK does when a reconnect moves to a healthy endpoint.
	api.SetBasePath("https://sock2:7350")
	if got, err := systemAPIBase("", api); err != nil || got != "https://sock2:7350" {
		t.Fatalf("after failover: got %q, %v", got, err)
	}

	if _, err := systemAPIBase("", nil); err == nil {
		t.Fatal("no SDK client and no configured URL accepted")
	}
	if _, err := systemAPIBase("", mezon.NewMezonApi("bot-secret", "", 0)); err == nil {
		t.Fatal("empty SDK base path accepted")
	}
	if _, err := (&Gateway{}).systemAPIBaseURL(); err == nil {
		t.Fatal("gateway without client accepted")
	}
}

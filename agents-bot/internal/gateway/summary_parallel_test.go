package gateway

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/config"
	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
	mezon "github.com/quangledang23/mezon-sdk-go"
	mezonapi "github.com/quangledang23/mezon-sdk-go/api"
	"github.com/quangledang23/mezon-sdk-go/rtapi"
	"golang.org/x/time/rate"
	"google.golang.org/protobuf/proto"
)

func TestSummaryDMsAreSentInParallelUpToRoomLimit(t *testing.T) {
	const recipientCount, maxPerRoom, failingChannel = 25, 10, 7
	var mu sync.Mutex
	var inFlight, peak int
	statuses := map[string]string{}
	limitReached := make(chan struct{})
	overlapCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	mux := http.NewServeMux()
	mux.HandleFunc("POST /v2/apps/authenticate/token", func(w http.ResponseWriter, r *http.Request) {
		body, _ := proto.Marshal(&mezonapi.Session{Token: testMezonToken(), UserId: 999})
		_, _ = w.Write(body)
	})
	mux.HandleFunc("POST /mezon.api.Mezon/SendSystemMessage", func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		message := &rtapi.ChannelMessageSend{}
		if err := proto.Unmarshal(raw, message); err != nil {
			t.Error(err)
		}
		mu.Lock()
		inFlight++
		if inFlight > peak {
			peak = inFlight
			if peak == maxPerRoom {
				close(limitReached)
			}
		}
		mu.Unlock()
		// Hold the first sends until the limit is reached, proving they overlap.
		select {
		case <-limitReached:
		case <-overlapCtx.Done():
			t.Error("sends did not run in parallel")
		}
		time.Sleep(5 * time.Millisecond) // Let any send above the limit show up.
		mu.Lock()
		inFlight--
		mu.Unlock()
		if message.ChannelId == failingChannel {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		body, _ := proto.Marshal(&rtapi.ChannelMessageAck{ChannelId: message.ChannelId, MessageId: 888})
		_, _ = w.Write(body)
	})
	mux.HandleFunc("POST /api/v2/rooms/room-1/summary-dm/result", func(w http.ResponseWriter, r *http.Request) {
		var result orchestratorclient.SummaryDMResult
		if err := json.NewDecoder(r.Body).Decode(&result); err != nil {
			t.Error(err)
		}
		mu.Lock()
		statuses[result.RecipientID] = result.Status
		mu.Unlock()
		_, _ = io.WriteString(w, `{"status":"ok"}`)
	})
	server := httptest.NewServer(mux)
	defer server.Close()

	g := &Gateway{
		client:      testMezonClient(t, server.URL),
		cfg:         config.Config{MezonSystemAPIURL: server.URL, SummaryDMMaxPerRoom: maxPerRoom},
		summaryOrch: orchestratorclient.New(server.URL, "internal-api-key"), systemHTTP: server.Client(),
		summaryDMLimiter: rate.NewLimiter(rate.Inf, 1),
		dmChannels:       map[string]summaryDMChannel{},
	}
	var recipients []string
	want := map[string]string{}
	for i := 1; i <= recipientCount; i++ {
		id := strconv.Itoa(i)
		recipients = append(recipients, id)
		g.dmChannels[id] = summaryDMChannel{ChannelID: int64(i)}
		want[id] = "sent"
	}
	want[strconv.Itoa(failingChannel)] = "failed"

	if failed := g.deliverSummaryDMs(context.Background(), "room-1", recipients, exampleMeetingContent()); failed != 1 {
		t.Errorf("failed = %d, want 1", failed)
	}

	mu.Lock()
	defer mu.Unlock()
	if peak != maxPerRoom {
		t.Errorf("peak parallel sends = %d, want %d", peak, maxPerRoom)
	}
	if !reflect.DeepEqual(statuses, want) {
		t.Errorf("reported statuses = %v, want %v", statuses, want)
	}
}

// dmChannelGateway serves CreateChannelDesc through onCreate and returns a
// gateway whose SDK channel manager is ready.
func dmChannelGateway(t *testing.T, onCreate func(userID int64)) *Gateway {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v2/apps/authenticate/token":
			body, _ := proto.Marshal(&mezonapi.Session{Token: testMezonToken(), UserId: 999})
			_, _ = w.Write(body)
		case "/mezon.api.Mezon/CreateChannelDesc":
			raw, _ := io.ReadAll(r.Body)
			request := &mezonapi.CreateChannelDescRequest{}
			if err := proto.Unmarshal(raw, request); err != nil || len(request.UserIds) != 1 {
				t.Errorf("unexpected channel request: %+v err=%v", request, err)
				return
			}
			onCreate(request.UserIds[0])
			body, _ := proto.Marshal(&mezonapi.ChannelDescription{ChannelId: request.UserIds[0]})
			_, _ = w.Write(body)
		default:
			// Keep the SDK socket disconnected so channel creation uses HTTP.
			w.WriteHeader(http.StatusServiceUnavailable)
		}
	}))
	t.Cleanup(server.Close)
	client := testMezonClient(t, server.URL)
	client.Transport = mezon.TransportWebSocket
	// Login initializes the channel manager before attempting the socket.
	if err := client.Login(); err == nil || client.ChannelManager() == nil {
		t.Fatalf("expected initialized manager with disconnected socket, got %v", err)
	}
	return &Gateway{client: client, summaryDMLimiter: rate.NewLimiter(rate.Inf, 1)}
}

func TestSlowDMChannelCreationDoesNotBlockOtherRecipients(t *testing.T) {
	const slowID, newID, cachedID = int64(2063918275640692736), int64(2063918275640692737), "cached"
	slowStarted, releaseSlow := make(chan struct{}), make(chan struct{})
	g := dmChannelGateway(t, func(userID int64) {
		if userID == slowID {
			close(slowStarted)
			<-releaseSlow
		}
	})
	g.dmChannels = map[string]summaryDMChannel{cachedID: {ChannelID: 1}}

	slowDone := make(chan error, 1)
	go func() {
		_, err := g.summaryDMChannelFor(context.Background(), strconv.FormatInt(slowID, 10))
		slowDone <- err
	}()
	<-slowStarted

	othersDone := make(chan error, 2)
	for _, id := range []string{cachedID, strconv.FormatInt(newID, 10)} {
		go func() {
			_, err := g.summaryDMChannelFor(context.Background(), id)
			othersDone <- err
		}()
	}
	for range 2 {
		select {
		case err := <-othersDone:
			if err != nil {
				t.Error(err)
			}
		case <-time.After(3 * time.Second):
			t.Error("recipient blocked by another recipient's channel creation")
		}
	}
	close(releaseSlow)
	if err := <-slowDone; err != nil {
		t.Error(err)
	}
}

func TestDMChannelCreationTakesTwoRatePermits(t *testing.T) {
	g := dmChannelGateway(t, func(int64) {})
	g.summaryDMLimiter = rate.NewLimiter(rate.Every(time.Hour), 3)
	for range 2 { // The second call is a cache hit and must not take permits.
		if _, err := g.summaryDMChannelFor(context.Background(), "2063918275640692736"); err != nil {
			t.Fatal(err)
		}
	}
	if left := g.summaryDMLimiter.Tokens(); left < 1 || left >= 2 {
		t.Errorf("permits left = %.2f, want 1 of 3", left)
	}
}

func TestStartedSendFinishesWhenContextIsCancelled(t *testing.T) {
	started := make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v2/apps/authenticate/token" {
			body, _ := proto.Marshal(&mezonapi.Session{Token: testMezonToken(), UserId: 999})
			_, _ = w.Write(body)
			return
		}
		close(started)
		<-ctx.Done() // The bot shuts down while Mezon is handling the send.
		body, _ := proto.Marshal(&rtapi.ChannelMessageAck{ChannelId: 456, MessageId: 789})
		_, _ = w.Write(body)
	}))
	defer server.Close()
	g := &Gateway{
		client:           testMezonClient(t, server.URL),
		cfg:              config.Config{MezonSystemAPIURL: server.URL},
		systemHTTP:       &http.Client{Timeout: 5 * time.Second},
		summaryDMLimiter: rate.NewLimiter(rate.Inf, 1),
	}
	go func() {
		<-started
		cancel()
	}()
	ack, err := g.sendSystemMessage(ctx, &rtapi.ChannelMessageSend{ChannelId: 456})
	if err != nil || ack.GetMessageId() != 789 {
		t.Fatalf("send started before shutdown was reported as ack=%v err=%v", ack, err)
	}
}
